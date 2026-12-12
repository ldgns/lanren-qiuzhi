"""独立判岗任务结束前，判定必须已提交且能从网页岗位接口读回。"""

import base64
import json
import os
import shutil
import sqlite3
import subprocess
import sys
import threading
import urllib.request
from contextlib import closing
from pathlib import Path

import pytest

from resume_assistant import deliver_workflow, job_store, job_tasks, web_bridge
from resume_assistant.job_search_analysis import AnalysisStore

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "tools"))
from mcp_server import make_job_deliver_dispatch


@pytest.fixture
def workflow(tmp_path):
    shutil.copytree(Path(__file__).resolve().parents[1] / "prompts", tmp_path / "prompts")
    store = AnalysisStore(tmp_path)
    analysis_id = store.start("fixture.txt", base64.b64encode(b"fixture resume").decode(), {})["analysis_id"]
    task = store.claim("analysis-worker")
    store.submit(analysis_id, task["lease_token"], {
        "stage": "简历分析", "status": "等待用户确认",
        "resume_analysis": {"experience": ["按标准复核样本并记录差错"]},
        "directions": [{"direction": "内容评测", "source": "AI 推荐", "basis": "复核任务对应示例招聘来源的质检职责"}],
        "search_terms": ["内容评测"], "keywords": [], "sources": [{"url": "https://example.test/jobs"}],
    })
    store.confirm(analysis_id, {"directions": ["内容评测"], "search_terms": ["内容评测"], "keywords": []})
    run_id = deliver_workflow.create_run(tmp_path, analysis_id, mode="delivery", auto_send_levels=[])["run_id"]
    deliver_workflow.mark_running(tmp_path, run_id)
    for name in ("first", "second"):
        job_tasks.create(tmp_path, {
            "run_id": run_id, "job_id": name, "title": "示例岗位", "company": "示例公司",
            "job_url": f"https://example.test/{name}", "jd_text": f"JD-{name}：按规则复核内容。",
            "resume_analysis_id": analysis_id, "verdict_schema_version": job_tasks.CATEGORIZED_VERDICT_VERSION,
        })
    return make_job_deliver_dispatch(tmp_path), run_id


def verdict():
    return {
        "level": "COMPREHENSIVE", "decision": "PASS", "reason": "已有规则复核经验，具体评分口径可适应。",
        "evidence": ["样本复核 → 直接做过 → 按标准记录差错"],
        "entry_requirements": {"summary": "相关经历有依据", "pending_checks": []},
        "salary_and_conditions": {"salary_terms": "", "assessment": "", "pending_checks": []},
        "skill_gaps": ["练习争议样本归因"],
    }


def claim(dispatch, run_id):
    return dispatch("claim_job_task", {
        "run_id": run_id, "worker_id": "parent", "include_job": False,
    }, None)


def test_stdio_discovery_and_isolated_worker_round_trip(workflow, tmp_path):
    _, run_id = workflow
    source = Path(__file__).resolve().parents[1]
    boot = (
        "import sys; from pathlib import Path; "
        "sys.path.insert(0, sys.argv[1]); import mcp_server; "
        "mcp_server.__file__=str(Path(sys.argv[2])/'tools'/'mcp_server.py'); "
        "sys.argv=['mcp_server.py','--job-deliver']; mcp_server.main()"
    )

    def request(name, args):
        messages = [
            {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {}},
            {"jsonrpc": "2.0", "id": 2, "method": "tools/list"},
            {"jsonrpc": "2.0", "id": 3, "method": "tools/call", "params": {"name": name, "arguments": args}},
        ]
        env = {**os.environ, "PYTHONUTF8": "1", "PYTHONIOENCODING": "utf-8"}
        env["PYTHONPATH"] = str(source / "src") + os.pathsep + env.get("PYTHONPATH", "")
        process = subprocess.run(
            [sys.executable, "-B", "-c", boot, str(source / "tools"), str(tmp_path)],
            input="\n".join(json.dumps(message) for message in messages) + "\n",
            capture_output=True, text=True, encoding="utf-8", timeout=15, env=env, check=True,
        )
        replies = {item["id"]: item for item in map(json.loads, process.stdout.splitlines())}
        tools = {item["name"] for item in replies[2]["result"]["tools"]}
        assert {"get_job_task_context", "get_job_task_receipt", "submit_job_verdict"} <= tools
        reply = replies[3]["result"]
        assert not reply["isError"], reply
        return json.loads(reply["content"][0]["text"])

    handle = request("claim_job_task", {
        "run_id": run_id, "worker_id": "parent", "include_job": False,
    })["task"]
    assert "job" not in handle
    lease = {key: handle[key] for key in ("run_id", "task_id", "lease_token")}
    context = request("get_job_task_context", lease)
    assert context["task"]["job"]["job_id"] == "first"
    saved = request("submit_job_verdict", {**lease, "verdict": verdict(), "compact": True})["task"]
    assert saved["frontend_saved"] and "job" not in saved
    assert request("get_job_task_receipt", {"run_id": run_id, "task_id": handle["task_id"]})["task"] == saved
    assert job_store.get(tmp_path, "first")["reason"] == verdict()["reason"]


def test_save_is_committed_and_visible_on_web_before_worker_can_finish(workflow, tmp_path, monkeypatch):
    dispatch, run_id = workflow
    handle = claim(dispatch, run_id)["task"]
    assert "job" not in handle and "verdict" not in handle
    args = {key: handle[key] for key in ("task_id", "run_id", "lease_token")}
    assigned = dispatch("get_job_task_context", args, None)
    assert assigned["task"]["job"]["jd_text"].startswith("JD-first")
    assert "JD-second" not in json.dumps(assigned)
    assert assigned["context"]["resume_analysis"]["experience"]
    assert claim(dispatch, run_id)["state"] == "waiting"

    monkeypatch.setattr(web_bridge, "ROOT", tmp_path)
    monkeypatch.setattr(web_bridge, "_RUN_STATE", web_bridge._RUN_STATE)
    server = web_bridge.make_server(0)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    client = urllib.request.build_opener(urllib.request.ProxyHandler({}))

    def frontend_jobs():
        with client.open(f"http://127.0.0.1:{server.server_port}/api/jobs", timeout=5) as response:
            return json.load(response)["jobs"]

    original_receipt = job_tasks.receipt

    def receipt_after_frontend_read(root, task_id, scope=None):
        # 通过另一个 HTTP 请求连接，证明事务在成功回执之前已提交。
        [job] = frontend_jobs()
        assert job["job_id"] == "first" and job["match_level"] == "COMPREHENSIVE"
        assert job["reason"] == verdict()["reason"]
        assert job["evidence"] == verdict()["evidence"]
        assert job["skill_gaps"] == verdict()["skill_gaps"]
        return original_receipt(root, task_id, scope)

    try:
        assert frontend_jobs() == []
        with pytest.raises(ValueError):
            dispatch("submit_job_verdict", {**args, "verdict": {"level": "PERFECT"}, "compact": True}, None)
        assert not dispatch("get_job_task_receipt", args, None)["task"]["frontend_saved"]
        assert claim(dispatch, run_id)["state"] == "waiting"
        monkeypatch.setattr(job_tasks, "receipt", receipt_after_frontend_read)
        saved = dispatch("submit_job_verdict", {**args, "verdict": verdict(), "compact": True}, None)["task"]
        assert saved["frontend_saved"] and saved["status"] == "judged"
        assert "job" not in saved and "verdict" not in saved and "lease_token" not in saved
        assert dispatch("get_job_task_receipt", args, None)["task"] == saved

        second = claim(dispatch, run_id)["task"]
        context = dispatch("get_job_task_context", {key: second[key] for key in args}, None)
        assert second["task_id"] != handle["task_id"]
        assert context["task"]["job"]["jd_text"].startswith("JD-second")
        assert "JD-first" not in json.dumps(context)
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)


def test_failed_transaction_keeps_task_and_blocks_next_claim(workflow, tmp_path, monkeypatch):
    dispatch, run_id = workflow
    args = claim(dispatch, run_id)["task"]

    def fail_save(*_args, **_kwargs):
        raise sqlite3.OperationalError("fixture write failed")

    with monkeypatch.context() as scoped:
        scoped.setattr(job_store, "upsert_verdict", fail_save)
        with pytest.raises(ValueError, match="数据库暂不可用"):
            dispatch("submit_job_verdict", {**args, "verdict": verdict(), "compact": True}, None)
    receipt = dispatch("get_job_task_receipt", args, None)["task"]
    assert receipt["status"] == "judging" and not receipt["frontend_saved"]
    assert job_store.get(tmp_path, "first") is None
    assert claim(dispatch, run_id)["state"] == "waiting"
    assert dispatch("submit_job_verdict", {**args, "verdict": verdict(), "compact": True}, None)["task"]["frontend_saved"]


def test_lost_submit_receipt_can_be_recovered_without_resubmitting(workflow, monkeypatch):
    dispatch, run_id = workflow
    args = claim(dispatch, run_id)["task"]

    def lost_reply(*_args):
        raise sqlite3.OperationalError("lost reply")

    with monkeypatch.context() as scoped:
        scoped.setattr(job_tasks, "receipt", lost_reply)
        with pytest.raises(ValueError, match="数据库暂不可用"):
            dispatch("submit_job_verdict", {**args, "verdict": verdict(), "compact": True}, None)
    saved = dispatch("get_job_task_receipt", args, None)["task"]
    assert saved["frontend_saved"] and saved["status"] == "judged"
    assert claim(dispatch, run_id)["task"]["job_id"] == "second"


def test_isolated_context_rejects_wrong_run_expired_lease_and_stopped_run(workflow, tmp_path):
    dispatch, run_id = workflow
    args = claim(dispatch, run_id)["task"]
    with pytest.raises(ValueError, match="不属于"):
        dispatch("get_job_task_context", {**args, "run_id": "other"}, None)
    with pytest.raises(ValueError, match="不属于"):
        dispatch("get_job_task_receipt", {**args, "run_id": "other"}, None)
    with closing(sqlite3.connect(job_tasks.db_path(tmp_path))) as db, db:
        db.execute("UPDATE job_tasks SET lease_until=0 WHERE task_id=?", (args["task_id"],))
    with pytest.raises(ValueError, match="过期"):
        dispatch("get_job_task_context", args, None)
    replacement = claim(dispatch, run_id)["task"]
    assert replacement["lease_token"] != args["lease_token"]
    with pytest.raises(ValueError, match="租约"):
        dispatch("submit_job_verdict", {**args, "verdict": verdict(), "compact": True}, None)
    deliver_workflow.finish_run(tmp_path, run_id, "stopped")
    with pytest.raises(ValueError, match="已经结束"):
        dispatch("get_job_task_context", replacement, None)
