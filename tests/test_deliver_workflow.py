from __future__ import annotations

import base64
from pathlib import Path
import sys
from types import SimpleNamespace

import pytest

from resume_assistant import deliver_config, deliver_workflow, job_store, web_bridge
from resume_assistant.job_search_analysis import AnalysisStore

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "tools"))
import deliver_run
from mcp_server import make_job_deliver_dispatch


def test_web_run_feeds_confirmed_context_and_writes_each_verdict(tmp_path, monkeypatch):
    prompts = tmp_path / "prompts"
    prompts.mkdir()
    (prompts / "ai_screening_v3.md").write_text("# V3", encoding="utf-8")
    (prompts / "job_screening_rules.md").write_text("# 判断规则", encoding="utf-8")
    knowledge = prompts / "knowledge"
    knowledge.mkdir()
    (knowledge / "company_review.md").write_text("# Company review", encoding="utf-8")
    (knowledge / "jd_review.md").write_text("# JD review", encoding="utf-8")
    store = AnalysisStore(tmp_path)
    encoded = base64.b64encode("原始简历内容".encode()).decode()
    analysis_id = store.start("resume.txt", encoded, {})["analysis_id"]

    state_path = tmp_path / "data" / "deliver_run.json"
    stop_path = tmp_path / "data" / "deliver_stop.flag"
    for module, settings in (
        (web_bridge, {"ROOT": tmp_path, "DELIVER_STATE_PATH": state_path,
                      "DELIVER_STOP_PATH": stop_path, "_DELIVER_PROC": None}),
        (deliver_run, {"ROOT": tmp_path, "STATE_PATH": state_path, "STOP_PATH": stop_path,
                       "PACING_ENABLED": False}),
    ):
        for key, value in settings.items():
            monkeypatch.setattr(module, key, value)
        monkeypatch.setattr(module, "log_event", lambda *args: None)

    payload = {"analysis_id": analysis_id, "eligible_target": 2}
    # 城市不预填，先补一个，否则下面拦住的是「没填城市」而不是「简历没确认」。
    deliver_config.save(tmp_path, {"city": "测试城市", "city_code": "TEST_CITY"})
    assert not web_bridge._start_deliver(payload)["ok"]

    analysis_task = store.claim("test-analysis")
    profile = {"skills": ["Python"], "experience": ["数据质检"]}
    store.submit(analysis_id, analysis_task["lease_token"], {
        "stage": "简历分析", "status": "等待用户确认", "resume_analysis": profile,
        "directions": [{"direction": "数据分析", "source": "AI 推荐", "basis": "已记录的经历与示例招聘来源中的数据分析职责相符。"}],
        "search_terms": ["数据分析"], "keywords": ["Python"],
        "sources": [{"url": "https://example.test/"}],
    })
    saved_config = store.confirm(analysis_id, {"directions": ["数据质检"], "keywords": ["质量评估"], "batch_limit": 2})
    assert saved_config["status"] == "review_pending"
    review_task = store.claim("test-analysis", analysis_id)
    store.submit_direction_review(analysis_id, review_task["lease_token"], [])
    deliver_config.save(tmp_path, {"salary_min_k": 9, "salary_max_k": 14, "directions": ["其它简历的方向"]})

    command = []

    class FakeProcess:
        pid = 1

        def __init__(self, args, **options):
            command.extend(args)

        def poll(self):
            return None

    monkeypatch.setattr(web_bridge.subprocess, "Popen", FakeProcess)
    monkeypatch.setattr(web_bridge, "_watch_deliver_exit", lambda *args: None)
    started = web_bridge._start_deliver(payload)
    assert started.get("ok"), started
    run_id = started["run_id"]
    assert started["status"] == "starting"
    assert command[-2:] == ["--run-id", run_id]
    assert web_bridge._deliver_state()["agent_status"] == "waiting"
    assert "context" not in web_bridge._deliver_state()

    dispatch = make_job_deliver_dispatch(tmp_path)
    context = dispatch("get_delivery_run_context", {}, None)["context"]
    assert context["resume_analysis"] == profile
    assert context["resume_filename"] == "resume.txt"
    assert context["config"]["directions"] == ["数据质检"]
    assert context["config"]["keywords"] == ["质量评估"]
    assert context["config"]["salary_min_k"] == 9
    assert context["v3_prompt"] == "# V3"
    assert context["job_screening_rules"] == "# 判断规则"
    claim_args = {"run_id": run_id, "worker_id": "test-worker"}
    assert dispatch("claim_job_task", claim_args, None)["state"] == "waiting"
    summary_args = {"run_id": run_id}
    assert dispatch("get_delivery_summary_context", summary_args, None)["context"]["summary_status"] == "running"

    cards = [{"job_title": f"质检{i}", "company": "测试公司", "salary": "9-11K",
              "job_url": f"https://example.test/job_detail/j{i}.html"} for i in (1, 2)]
    monkeypatch.setattr(deliver_run.seeker, "list_pages", lambda endpoint: [])
    monkeypatch.setattr(deliver_run.seeker, "pick_geek_page", lambda pages: {"webSocketDebuggerUrl": "ws://fake"})
    monkeypatch.setattr(deliver_run, "go_to_search", lambda ws, config: ("https://example.test", None))
    monkeypatch.setattr(deliver_run.seeker, "evaluate", lambda ws, js: {"jobs": cards, "ok": True})
    monkeypatch.setattr(deliver_run.seeker, "wait_detail", lambda ws, title: {
        "job_title": title, "ready": True, "jd_text": "负责数据质检", "salary": "9-11K",
    })

    def no_contact(*args):
        raise AssertionError("试运行不能打招呼")

    monkeypatch.setattr(deliver_run, "click_chat", no_contact)
    capture_time = "2026-11-08 10:00:00"
    monkeypatch.setattr(deliver_run, "time", SimpleNamespace(
        time=deliver_run.time.time, strftime=lambda *args: capture_time,
    ))
    handled = []

    def respond_to_job(task_id, timeout):
        assert web_bridge._deliver_state()["agent_status"] == "waiting"
        claimed = dispatch("claim_job_task", claim_args, None)
        task = claimed["task"]
        assert claimed["state"] == "ready" and task["task_id"] == task_id
        assert web_bridge._deliver_state()["agent_status"] == "working"
        run_context = deliver_workflow.get_run(tmp_path, claim_args["run_id"])["context"]
        assert task["job"]["decision_version"] == run_context["decision_version"]
        assert task["job"]["scraped_at"] == capture_time
        job_id = task["job"]["job_id"]
        handled.append(job_id)
        lease = {"task_id": task_id, "lease_token": task["lease_token"]}
        previous = job_store.get(tmp_path, job_id)
        with pytest.raises(ValueError, match="分类提交"):
            dispatch("submit_job_verdict", {**lease, "verdict": {
                "level": "COMPREHENSIVE", "reason": "职责相符", "missing": ["底薪、签约方"],
            }}, None)
        assert job_store.get(tmp_path, job_id) == previous
        saved = dispatch("submit_job_verdict", {
            **lease,
            "verdict": {
                "level": "COMPREHENSIVE", "reason": "职责相符",
                "evidence": ["交付复核 → 素材质检经历"],
                "entry_requirements": {"summary": "相关专业优先", "pending_checks": ["是否接受相近专业"]},
                "resume_gaps": ["如做过专项验收，补实际负责环节"],
                "skill_gaps": ["练习争议样例的评分口径"],
                "salary_and_conditions": {
                    "salary_terms": "展示 9-11K", "assessment": "展示区间符合期望，固定底薪口径待确认",
                    "pending_checks": ["固定底薪多少"],
                },
                "employment": {"pending_checks": ["劳动合同与谁签"]},
                "company_review": {"risk": "未发现明确线索", "identity_status": "主体可查"},
                "sources": [{
                    "category": "identity", "access": "opened", "subject": "测试公司",
                    "finding": "核对到同名主体", "url": "https://example.test/registry",
                }],
            },
        }, None)["task"]
        job = job_store.get(tmp_path, job_id)
        assert job["match_level"] == "COMPREHENSIVE"
        assert job["resume_gaps"] == ["如做过专项验收，补实际负责环节"] and job["missing"] == []
        assert job["reason"] == "职责相符" and job["evidence"] == ["交付复核 → 素材质检经历"]
        assert job["entry_requirements"] == {"summary": "相关专业优先", "pending_checks": ["是否接受相近专业"]}
        assert job["salary_and_conditions"]["assessment"] == "展示区间符合期望，固定底薪口径待确认"
        assert job["salary_and_conditions"]["pending_checks"] == ["固定底薪多少"]
        assert job["employment"]["pending_checks"] == ["劳动合同与谁签"]
        assert job["company_review"]["identity_status"] == "主体可查"
        assert job["company_review"]["risk"] == "待核实"
        assert job["resume_analysis_id"] == analysis_id
        assert job["scraped_at"] == capture_time
        assert web_bridge._job_resume_scope(job, store.current_id())["resume_scope"] == "current"
        assert dispatch("claim_job_task", claim_args, None)["state"] == "waiting"
        return saved

    monkeypatch.setattr(deliver_run, "wait_verdict", respond_to_job)
    assert deliver_run.run(limit=10, timeout=30, send=False, eligible_target=2, run_id=run_id) == 0
    assert handled == ["j1", "j2"]
    assert web_bridge._deliver_state()["eligible"] == 2
    assert dispatch("claim_job_task", claim_args, None)["state"] == "finished"
    summary_input = dispatch("get_delivery_summary_context", summary_args, None)["context"]
    assert summary_input["summary_status"] == "awaiting_agent"
    counts = summary_input["counts"]
    # 只核对这四个核心计数；target_progress、unverified 这类新增字段不参与相等比较。
    assert (counts["judged"], counts["eligible"], counts["contacted"], counts["target"]) == (2, 2, 0, 2)
    assert {job["job_id"] for job in summary_input["jobs"]} == {"j1", "j2"}
    report = dispatch("submit_delivery_summary", {**summary_args, "summary": {
        "overview": "两条质检岗位的核心职责均有经历支撑。",
        "strengths": ["有素材质检与交付复核经历。"],
        "skills": [{"skill": "争议样例评估", "action": "按同一评分口径复核十条边界样例。"}],
        "stretch_jobs": [{"job_id": "j1", "reason": "职责对口", "gap": "专项验收证据较少",
                          "next_step": "准备本人负责的验收实例。"}],
    }}, None)["report"]
    assert report["summary_status"] == "ready"
    assert report["summary"]["stretch_jobs"][0]["title"] == "质检1"
    assert deliver_workflow.get_latest_summary(tmp_path) == report

    assert job_store.reserve_contact(tmp_path, "j1")
    job_store.record_contact(tmp_path, "j1", "contacted", confirmed_now=True)
    job_store.update_fields(tmp_path, "j1", {"status": "applied"})
    first_capture = job_store.get(tmp_path, "j1")
    capture_time = "2026-11-08 11:00:00"
    # 变更薪资底线会开启一次独立搜索，覆盖再次遇到同一岗位的路径。
    deliver_config.save(tmp_path, {"salary_min_k": 8})
    fresh_run = deliver_workflow.create_run(tmp_path, analysis_id)
    claim_args = {**claim_args, "run_id": fresh_run["run_id"]}
    assert deliver_run.run(limit=10, timeout=30, send=False, eligible_target=1, run_id=fresh_run["run_id"]) == 0
    assert handled == ["j1", "j2", "j1", "j2"]
    assert web_bridge._deliver_state()["eligible"] == 1
    refreshed = job_store.get(tmp_path, "j1")
    assert refreshed["scraped_at"] == capture_time
    for key in ("contact_status", "contacted_at", "status", "applied_at", "application_confirmed"):
        assert refreshed[key] == first_capture[key]

    deliver_config.save(tmp_path, {"salary_min_k": 10})
    next_run = deliver_workflow.create_run(tmp_path, analysis_id)
    assert next_run["context"]["decision_version"] != context["decision_version"]
    assert job_store.get(tmp_path, "j1")["match_level"] == "COMPREHENSIVE"
    monkeypatch.setattr(web_bridge, "_DELIVER_PROC", None)
    assert web_bridge._stop_deliver()["ok"]
    assert deliver_run.run(limit=10, timeout=30, send=False, run_id=next_run["run_id"]) == 0
    assert dispatch("claim_job_task", {**claim_args, "run_id": next_run["run_id"]}, None)["state"] == "stopped"

    replacement = store.start("resume.txt", encoded, {})
    assert replacement["analysis_id"] != analysis_id and replacement["status"] == "pending"
    old_job = web_bridge._job_resume_scope(job_store.get(tmp_path, "j1"), store.current_id())
    assert old_job["resume_scope"] == "previous" and old_job["resume_filename"] == "resume.txt"
    assert old_job["match_level"] == "COMPREHENSIVE"


def test_manual_review_uses_only_live_jd_and_keeps_action_history(tmp_path, monkeypatch):
    prompts = tmp_path / "prompts"
    prompts.mkdir()
    (prompts / "ai_screening_v3.md").write_text("# V3", encoding="utf-8")
    (prompts / "job_screening_rules.md").write_text("# 最新规则", encoding="utf-8")
    knowledge = prompts / "knowledge"
    knowledge.mkdir()
    (knowledge / "company_review.md").write_text("# Company review", encoding="utf-8")
    (knowledge / "jd_review.md").write_text("# JD review", encoding="utf-8")
    store = AnalysisStore(tmp_path)
    analysis_id = store.start("current.txt", base64.b64encode(b"resume").decode(), {})["analysis_id"]
    state_path, stop_path = (tmp_path / "data" / name for name in ("deliver_run.json", "deliver_stop.flag"))
    for module, settings in (
        (web_bridge, {"ROOT": tmp_path, "DELIVER_STATE_PATH": state_path, "DELIVER_STOP_PATH": stop_path,
                      "_DELIVER_PROC": None, "_watch_deliver_exit": lambda *args: None}),
        (deliver_run, {"ROOT": tmp_path, "STATE_PATH": state_path, "STOP_PATH": stop_path}),
    ):
        for key, value in settings.items():
            monkeypatch.setattr(module, key, value)
        monkeypatch.setattr(module, "log_event", lambda *args: None)

    def no_browser(*args):
        raise AssertionError("复评不应操作本机招聘浏览器")

    monkeypatch.setattr(deliver_run.seeker, "list_pages", no_browser)
    monkeypatch.setattr(deliver_run, "click_chat", no_browser)
    command = []

    def spawn(args, **options):
        command[:] = args
        return SimpleNamespace(pid=1, poll=lambda: None)

    monkeypatch.setattr(web_bridge.subprocess, "Popen", spawn)
    original_url = "https://example.test/job_detail/review.html"
    before = job_store.upsert(tmp_path, {
        "job_id": "review", "job_url": original_url, "jd_text": "旧 JD 不可作为输入", "title": "旧标题",
        "company": "旧公司", "salary": "旧薪资", "resume_analysis_id": "old-analysis", "match_level": "UNFIT",
        "status": "applied", "application_confirmed": 1, "applied_at": "2025-11-01 14:00:00",
        "contact_status": "contacted", "contacted_at": "2025-11-01 12:00:00", "scraped_at": "2025-11-01 11:00:00",
    })
    payload = {"job_id": "review", "analysis_id": analysis_id, "send": True}
    assert not web_bridge._start_job_review(payload)["ok"]
    analysis = store.claim("analysis-worker")
    profile = {"experience": ["质量评估"]}
    store.submit(analysis_id, analysis["lease_token"], {
        "stage": "简历分析", "status": "等待用户确认", "resume_analysis": profile,
        "directions": [], "search_terms": [], "keywords": [], "sources": [{"url": "https://example.test/reference"}],
    })
    store.confirm(analysis_id, {"directions": [], "keywords": []})
    assert not web_bridge._start_job_review({**payload, "analysis_id": "old-analysis"})["ok"]

    dispatch = make_job_deliver_dispatch(tmp_path)
    real_wait = deliver_run.wait_verdict
    submit_live = False

    def respond(task_id, timeout):
        claim = dispatch("claim_job_task", {"run_id": run_id, "worker_id": "review-worker"}, None)
        task = claim["task"]
        assert task["task_id"] == task_id
        assert task["job"]["job_url"] == original_url and task["job"]["jd_source"] == "live_required"
        assert not {"jd_text", "title", "company", "salary", "scraped_at"} & task["job"].keys()
        assert task["job"]["resume_analysis_id"] == analysis_id
        args = {"task_id": task_id, "lease_token": task["lease_token"]}
        verdict = {
            "level": "PERFECT", "reason": "当前 JD 职责相符", "evidence": [],
            "entry_requirements": {"summary": "", "pending_checks": []},
            "salary_and_conditions": {"salary_terms": "", "assessment": "", "pending_checks": []},
        }
        if submit_live:
            result = dispatch("submit_job_verdict", {**args, "verdict": {
                **verdict, "live_job": {"jd_text": "当前公开 JD", "title": "当前标题", "company": "当前公司"},
                "sources": [{"url": original_url, "category": "job_listing", "access": "opened",
                             "subject": "当前公司", "finding": "打开原始岗位详情并读取正文"}],
            }}, None)
            return result["task"]
        try:
            dispatch("submit_job_verdict", {**args, "verdict": verdict}, None)
        except ValueError as exc:
            assert "当前 JD" in str(exc)
        else:
            raise AssertionError("缺少当前 JD 时不应接受复评结论")
        dispatch("fail_job_task", {**args, "error": "原页面已关闭，需要当前 JD"}, None)
        return real_wait(task_id, timeout)

    monkeypatch.setattr(deliver_run, "wait_verdict", respond)
    started = web_bridge._start_job_review(payload)
    run_id = started["run_id"]
    assert started["mode"] == "review" and started["review_job_id"] == "review"
    assert command[-2:] == ["--review-job-id", "review"] and "--send" not in command
    assert not web_bridge._start_job_review(payload)["ok"]
    assert dispatch("get_delivery_run_context", {"run_id": run_id}, None)["context"]["resume_analysis"] == profile
    assert deliver_run.run(limit=1, timeout=30, send=True, run_id=run_id, review_job_id="review") == 1
    assert web_bridge._deliver_state()["status"] == "failed"
    assert "需要当前 JD" in web_bridge._deliver_state()["error"]
    assert job_store.get(tmp_path, "review") == before

    monkeypatch.setattr(web_bridge, "_DELIVER_PROC", None)
    submit_live = True
    run_id = web_bridge._start_job_review(payload)["run_id"]
    assert deliver_run.run(limit=1, timeout=30, send=True, run_id=run_id, review_job_id="review") == 0
    state = web_bridge._deliver_state()
    assert (state["mode"], state["status"], state["done"], state["sent"]) == ("review", "finished", 1, 0)
    reviewed = job_store.get(tmp_path, "review")
    assert reviewed["jd_text"] == "当前公开 JD" and reviewed["resume_analysis_id"] == analysis_id
    assert reviewed["scraped_at"] > before["scraped_at"] and reviewed["job_url"] == original_url
    assert reviewed["salary"] == ""
    for key in ("contact_status", "contacted_at", "status", "applied_at", "application_confirmed"):
        assert reviewed[key] == before[key]


def test_start_deliver_refuses_without_city(tmp_path, monkeypatch):
    """城市不再预填：没填就不许开跑，否则会拿着别人的城市搜一圈。"""
    monkeypatch.setattr(web_bridge, "ROOT", tmp_path)
    monkeypatch.setattr(web_bridge, "_DELIVER_PROC", None)
    deliver_config.save(tmp_path, {"city": ""})

    result = web_bridge._start_deliver({"analysis_id": "x"})

    assert result["ok"] is False
    assert "城市" in result["error"]
