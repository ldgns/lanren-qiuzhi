"""判岗等待不设默认截止，租约只协调占用；全部使用隔离数据与模拟时钟。"""

from __future__ import annotations

import base64
import sqlite3
import sys
import time
from pathlib import Path
from types import SimpleNamespace

import pytest

from resume_assistant import deliver_workflow, job_tasks, web_bridge
from resume_assistant.job_search_analysis import AnalysisStore

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "tools"))
import deliver_run
from mcp_server import make_job_deliver_dispatch, make_job_search_dispatch


def result():
    return {
        "stage": "简历分析", "status": "等待用户确认",
        "resume_analysis": {"experience_evidence": [{"experience": "课程作业", "contribution": "按规则复核样本并记录问题"}]},
        "directions": [{"direction": "内容质检", "source": "AI 推荐", "basis": "复核任务与示例岗位职责相近"}],
        "search_terms": ["内容质检"], "keywords": [], "sources": [{"url": "https://example.test/jobs"}],
    }


@pytest.fixture
def analysis(tmp_path):
    prompts = tmp_path / "prompts"
    (prompts / "knowledge").mkdir(parents=True)
    for name in ("ai_screening_v3.md", "job_screening_rules.md", "knowledge/company_review.md", "knowledge/jd_review.md"):
        (prompts / name).write_text("# Fixture rules", encoding="utf-8")
    store = AnalysisStore(tmp_path)
    analysis_id = store.start("resume.txt", base64.b64encode(b"fictional resume").decode(), {})["analysis_id"]
    return store, analysis_id


@pytest.fixture
def job(analysis, tmp_path):
    store, analysis_id = analysis
    task = store.claim("profile")
    store.submit(analysis_id, task["lease_token"], result())
    store.confirm(analysis_id, {"directions": ["内容质检"], "search_terms": ["内容质检"], "keywords": []})
    run_id = deliver_workflow.create_run(tmp_path, analysis_id, mode="delivery")["run_id"]
    task = job_tasks.create(tmp_path, {"job_id": "fixture-job", "run_id": run_id, "title": "示例岗位", "jd_text": "按规则复核样本"})
    return run_id, task["task_id"]


def expire_job(root, task_id):
    with sqlite3.connect(job_tasks.db_path(root)) as db:
        db.execute("UPDATE job_tasks SET lease_until=0 WHERE task_id=?", (task_id,))


def expire_analysis(store, analysis_id):
    with sqlite3.connect(store.path) as db:
        db.execute("UPDATE resume_analysis SET lease_until=0 WHERE analysis_id=?", (analysis_id,))


@pytest.mark.parametrize("timeout", [None, 0])
def test_default_wait_can_save_after_more_than_five_minutes(job, tmp_path, monkeypatch, timeout):
    run_id, task_id = job
    task = job_tasks.claim(tmp_path, "worker", run_id=run_id)
    clock = [0.0]

    def complete(_):
        clock[0] += 601
        job_tasks.submit(tmp_path, task_id, task["lease_token"], {"level": "COMPREHENSIVE", "reason": "有复核基础"})

    monkeypatch.setattr(deliver_run, "ROOT", tmp_path)
    monkeypatch.setattr(deliver_run, "STOP_PATH", tmp_path / "stop.flag")
    monkeypatch.setattr(deliver_run.time, "monotonic", lambda: clock[0])
    monkeypatch.setattr(deliver_run.time, "sleep", complete)
    saved = deliver_run.wait_verdict(task_id, timeout)
    assert saved["status"] == "judged" and clock[0] > 300
    assert deliver_workflow.get_run(tmp_path, run_id)["status"] == "starting"


def test_shared_wait_also_has_no_default_deadline(job, tmp_path, monkeypatch):
    run_id, task_id = job
    task = job_tasks.claim(tmp_path, "worker", run_id=run_id)
    clock = [0.0]

    def complete(_):
        clock[0] += 3601
        job_tasks.submit(tmp_path, task_id, task["lease_token"], {"level": "COMPREHENSIVE", "reason": "完成核对"})

    monkeypatch.setattr(job_tasks.time, "monotonic", lambda: clock[0])
    monkeypatch.setattr(job_tasks.time, "sleep", complete)
    assert job_tasks.wait_for_verdict(tmp_path, task_id)["status"] == "judged"


def test_unclaimed_job_keeps_waiting_until_user_stops(job, tmp_path, monkeypatch):
    _, task_id = job
    clock = [0.0]
    stop = tmp_path / "stop.flag"
    notices = []

    def advance(_):
        clock[0] += 3600
        if clock[0] >= 7200:
            stop.touch()

    monkeypatch.setattr(deliver_run, "ROOT", tmp_path)
    monkeypatch.setattr(deliver_run, "STOP_PATH", stop)
    monkeypatch.setattr(deliver_run, "log_event", lambda *args: notices.append(args))
    monkeypatch.setattr(deliver_run.time, "monotonic", lambda: clock[0])
    monkeypatch.setattr(deliver_run.time, "sleep", advance)
    with pytest.raises(deliver_run.Stopped):
        deliver_run.wait_verdict(task_id)
    assert job_tasks.get(tmp_path, task_id)["status"] == "waiting"
    assert len(notices) == 1


def test_explicit_deadline_is_opt_in_and_does_not_create_a_verdict(job, tmp_path, monkeypatch):
    _, task_id = job
    clock = [0.0]
    monkeypatch.setattr(deliver_run, "ROOT", tmp_path)
    monkeypatch.setattr(deliver_run, "STOP_PATH", tmp_path / "stop.flag")
    monkeypatch.setattr(deliver_run.time, "monotonic", lambda: clock[0])
    monkeypatch.setattr(deliver_run.time, "sleep", lambda _: clock.__setitem__(0, clock[0] + 301))
    with pytest.raises(TimeoutError):
        deliver_run.wait_verdict(task_id, 300)
    assert job_tasks.get(tmp_path, task_id)["verdict"] is None


def test_job_renewal_and_late_submit_keep_current_owner(job, tmp_path):
    run_id, task_id = job
    task = job_tasks.claim(tmp_path, "worker", run_id=run_id)
    expire_job(tmp_path, task_id)
    args = {"run_id": run_id, "task_id": task_id, "lease_token": task["lease_token"]}
    renewed = make_job_deliver_dispatch(tmp_path)("renew_job_task", args, None)["lease"]
    assert renewed["lease_until"] > time.time() and renewed["lease_seconds"] == 1200
    assert job_tasks.claim(tmp_path, "other", run_id=run_id) is None
    expire_job(tmp_path, task_id)
    assert job_tasks.submit(tmp_path, task_id, task["lease_token"], {"level": "COMPREHENSIVE", "reason": "完整核对"})["status"] == "judged"


def test_job_takeover_or_stopped_run_rejects_old_renewal_and_submit(job, tmp_path):
    run_id, task_id = job
    old = job_tasks.claim(tmp_path, "first", run_id=run_id)
    expire_job(tmp_path, task_id)
    new = job_tasks.claim(tmp_path, "replacement", run_id=run_id)
    with pytest.raises(ValueError, match="租约不匹配"):
        job_tasks.renew(tmp_path, task_id, old["lease_token"], run_id)
    with pytest.raises(ValueError, match="租约不匹配"):
        job_tasks.submit(tmp_path, task_id, old["lease_token"], {"level": "UNFIT"})
    with pytest.raises(ValueError, match="不属于"):
        job_tasks.renew(tmp_path, task_id, new["lease_token"], "wrong-run")
    deliver_workflow.finish_run(tmp_path, run_id, "stopped")
    with pytest.raises(ValueError, match="已经结束"):
        job_tasks.renew(tmp_path, task_id, new["lease_token"], run_id)
    with pytest.raises(ValueError, match="已经结束"):
        job_tasks.submit(tmp_path, task_id, new["lease_token"], {"level": "UNFIT"})


def test_unclaimed_resume_survives_days_without_reupload(analysis, monkeypatch):
    store, analysis_id = analysis
    later = time.time() + 30 * 86400
    monkeypatch.setattr(time, "time", lambda: later)
    assert store.get(analysis_id)["status"] == "pending"
    assert store.claim("worker", analysis_id)["analysis_id"] == analysis_id


def test_resume_renewal_and_late_submit_use_existing_upload(analysis, tmp_path):
    store, analysis_id = analysis
    task = store.claim("worker", analysis_id)
    expire_analysis(store, analysis_id)
    dispatch = make_job_search_dispatch(store)
    lease = dispatch("renew_job_search_analysis", {"analysis_id": analysis_id, "lease_token": task["lease_token"]}, None)["lease"]
    assert lease["lease_until"] > time.time() and lease["lease_seconds"] == 1800
    assert store.claim("other", analysis_id) is None
    expire_analysis(store, analysis_id)
    assert store.submit(analysis_id, task["lease_token"], result())["status"] == "ready"


def test_resume_takeover_and_replacement_reject_previous_owner(analysis):
    store, analysis_id = analysis
    old = store.claim("first", analysis_id)
    expire_analysis(store, analysis_id)
    new = store.claim("second", analysis_id)
    with pytest.raises(ValueError, match="替换"):
        store.renew(analysis_id, old["lease_token"])
    with pytest.raises(ValueError, match="替换"):
        store.submit(analysis_id, old["lease_token"], result())
    store.start("new.txt", base64.b64encode(b"another fictional resume").decode(), {})
    with pytest.raises(KeyError):
        store.renew(analysis_id, new["lease_token"])


@pytest.mark.parametrize("body", [{}, {"timeout": 0}, {"timeout": None}])
def test_web_launch_has_no_default_verdict_deadline(tmp_path, monkeypatch, body):
    commands = []
    monkeypatch.setattr(web_bridge, "ROOT", tmp_path)
    monkeypatch.setattr(web_bridge, "DELIVER_STOP_PATH", tmp_path / "stop.flag")
    monkeypatch.setattr(web_bridge, "_DELIVER_PROC", None)
    monkeypatch.setattr(web_bridge, "_deliver_state", lambda: {"running": False})
    monkeypatch.setattr(web_bridge, "log_event", lambda *_: None)
    monkeypatch.setattr(web_bridge.subprocess, "Popen", lambda command, **kwargs: commands.append(command) or SimpleNamespace(pid=123))
    assert web_bridge._launch_deliver(body)["ok"]
    assert float(commands[0][commands[0].index("--timeout") + 1]) == 0


def test_cli_default_has_no_deadline(monkeypatch):
    calls = []
    monkeypatch.setattr(sys, "argv", ["deliver_run.py"])
    monkeypatch.setattr(deliver_run, "run", lambda *args, **kwargs: calls.append(args) or 0)
    assert deliver_run.main() == 0 and calls[0][1] == 0


@pytest.mark.parametrize("value", [-1, float("nan"), float("inf"), "invalid"])
def test_invalid_deadline_does_not_silently_change_waiting_policy(value):
    with pytest.raises(ValueError):
        job_tasks.normalize_wait_timeout(value)
