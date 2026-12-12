"""岗位判断队列的测试。

这条链最怕两件事：同一家公司被问两遍，或者拿着上一条的结论去发下一条。
所以入队幂等、租约互斥、回写校验这三条必须钉住。
"""

from __future__ import annotations

import sqlite3
import threading
import time
from contextlib import closing
from pathlib import Path

import pytest

from resume_assistant import job_store
from resume_assistant import job_tasks as jt


def _job(job_id: str = "job-1", **extra) -> dict:
    data = {
        "job_id": job_id,
        "title": "大模型应用工程师",
        "company": "某某科技",
        "salary": "20-30K",
        "jd_text": "负责 RAG 系统落地。",
    }
    data.update(extra)
    return data


def _set_run(root: Path, run_id: str, status: str = "running") -> None:
    path = jt.db_path(root)
    path.parent.mkdir(parents=True, exist_ok=True)
    with closing(sqlite3.connect(path)) as db, db:
        db.execute("CREATE TABLE IF NOT EXISTS deliver_runs (run_id TEXT PRIMARY KEY, status TEXT)")
        db.execute(
            "INSERT INTO deliver_runs VALUES (?, ?) ON CONFLICT(run_id) DO UPDATE SET status=excluded.status",
            (run_id, status),
        )


def test_create_is_idempotent(tmp_path: Path):
    """同一个岗位重复入队只留一条，避免拿同一条反复问。"""
    first = jt.create(tmp_path, _job())
    second = jt.create(tmp_path, _job(title="改了标题"))

    assert first["task_id"] == second["task_id"]
    assert jt.stats(tmp_path)["waiting"] == 1


def test_managed_run_claim_and_submit_stay_in_current_run(tmp_path: Path):
    _set_run(tmp_path, "run-a")
    _set_run(tmp_path, "run-b")
    jt.create(tmp_path, _job(run_id="run-a", decision_version="v1"))
    assert jt.claim(tmp_path, "legacy-agent") is None
    assert jt.claim(tmp_path, "agent-b", run_id="run-b") is None
    first = jt.claim(tmp_path, "agent-a", run_id="run-a")
    assert first["run_id"] == "run-a"
    _set_run(tmp_path, "run-a", "stopped")

    verdict = {"level": "PERFECT", "reason": "职责相符"}
    try:
        jt.submit(tmp_path, first["task_id"], first["lease_token"], verdict)
    except ValueError as exc:
        assert "已经结束" in str(exc)
    else:
        raise AssertionError("停止的轮次不应接受回写")

    jt.create(tmp_path, _job(run_id="run-b", decision_version="v1"))
    second = jt.claim(tmp_path, "agent-b", run_id="run-b")
    assert second["task_id"] == first["task_id"]
    assert second["lease_token"] != first["lease_token"]
    try:
        jt.submit(tmp_path, first["task_id"], first["lease_token"], verdict)
    except ValueError as exc:
        assert "租约" in str(exc)
    else:
        raise AssertionError("上一轮的租约不应写进新一轮")
    assert jt.submit(tmp_path, second["task_id"], second["lease_token"], verdict)["status"] == "judged"


def test_new_managed_run_rejudges_even_when_inputs_match(tmp_path: Path):
    _set_run(tmp_path, "run-a")
    jt.create(tmp_path, _job(run_id="run-a", decision_version="v1", salary_range_k=(20, 30)))
    task = jt.claim(tmp_path, "agent", run_id="run-a")
    verdict = {"level": "PERFECT", "reason": "职责相符"}
    jt.submit(tmp_path, task["task_id"], task["lease_token"], verdict)
    duplicate = jt.create(tmp_path, _job(run_id="run-a", decision_version="v1", salary_range_k=[20, 30]))
    assert duplicate["status"] == "judged"
    _set_run(tmp_path, "run-a", "finished")
    _set_run(tmp_path, "run-b")

    fresh = jt.create(tmp_path, _job(run_id="run-b", decision_version="v1", salary_range_k=[20, 30]))
    assert fresh["run_id"] == "run-b"
    assert fresh["status"] == "waiting"
    assert fresh["verdict"] is None
    task = jt.claim(tmp_path, "agent", run_id="run-b")
    jt.submit(tmp_path, task["task_id"], task["lease_token"], verdict)

    jd_changed = _job(run_id="run-b", decision_version="v1", jd_text="负责客服。", salary_range_k=[20, 30])
    assert jt.create(tmp_path, jd_changed)["status"] == "waiting"
    task = jt.claim(tmp_path, "agent", run_id="run-b")
    jt.submit(tmp_path, task["task_id"], task["lease_token"], verdict)
    _set_run(tmp_path, "run-b", "finished")
    _set_run(tmp_path, "run-c")
    assert jt.create(tmp_path, {**jd_changed, "run_id": "run-c", "decision_version": "v2"})["status"] == "waiting"


def test_changed_work_schedule_preference_requeues_judged_job(tmp_path: Path):
    jt.create(tmp_path, _job())
    first = jt.claim(tmp_path, "agent-a")
    jt.submit(tmp_path, first["task_id"], first["lease_token"], {
        "level": "PERFECT",
        "reason": "核心职责相符",
    })
    assert jt.create(tmp_path, _job(work_schedule_preference=""))["status"] == "judged"
    assert job_store.reserve_contact(tmp_path, "job-1")
    job_store.record_contact(tmp_path, "job-1", "contacted", confirmed_now=True)
    job_store.update_fields(tmp_path, "job-1", {"status": "applied"})

    updated_job = _job(work_schedule_preference="倾向双休")
    queued = jt.create(tmp_path, updated_job)
    assert queued["task_id"] == first["task_id"]
    assert queued["status"] == "waiting"
    assert queued["verdict"] is None
    second = jt.claim(tmp_path, "agent-b")
    assert second["job"]["work_schedule_preference"] == "倾向双休"
    jt.submit(tmp_path, second["task_id"], second["lease_token"], {
        "level": "COMPREHENSIVE",
        "reason": "核心职责相符，JD 的月出勤安排与双休偏好有偏差",
    })

    assert jt.create(tmp_path, updated_job)["status"] == "judged"
    [row] = job_store.list_jobs(tmp_path)
    assert row["match_level"] == "COMPREHENSIVE"
    assert row["contact_status"] == "contacted"
    assert row["status"] == "applied"
    assert jt.create(tmp_path, _job(work_schedule_preference=""))["status"] == "waiting"


def test_claim_is_exclusive(tmp_path: Path):
    jt.create(tmp_path, _job())

    first = jt.claim(tmp_path, "agent-a")
    second = jt.claim(tmp_path, "agent-b")

    assert first is not None and first["status"] == "judging"
    assert second is None


def test_submit_requires_the_lease_token(tmp_path: Path):
    jt.create(tmp_path, _job())
    task = jt.claim(tmp_path, "agent-a")

    verdict = {"level": "PERFECT", "reason": "方向完全一致"}
    try:
        jt.submit(tmp_path, task["task_id"], "wrong-token", verdict)
    except ValueError as exc:
        assert "租约" in str(exc)
    else:
        raise AssertionError("错误的租约不该被接受")

    saved = jt.submit(tmp_path, task["task_id"], task["lease_token"], verdict)
    assert saved["status"] == "judged"
    assert saved["verdict"]["level"] == "PERFECT"


def test_submit_rejects_unknown_level(tmp_path: Path):
    jt.create(tmp_path, _job())
    task = jt.claim(tmp_path, "agent-a")

    try:
        jt.submit(tmp_path, task["task_id"], task["lease_token"], {"level": "GOOD", "reason": "x"})
    except ValueError as exc:
        assert "level" in str(exc)
    else:
        raise AssertionError("未知档位应当被拒绝")


def test_unfit_major_company_skips_instead_of_requesting_review(tmp_path: Path):
    jt.create(tmp_path, _job())
    task = jt.claim(tmp_path, "agent-a")
    result = jt.submit(tmp_path, task["task_id"], task["lease_token"], {
        "fit_level": "不符合", "reason": "毕业届别不符", "is_major_company": True,
        "decision": "REVIEW", "review_reasons": ["大厂正式申请待确认"],
        "first_contact_requires_review": True,
    })
    assert result["verdict"]["decision"] == "REJECT"
    job = job_store.get(tmp_path, task["job_id"])
    assert (job["match_level"], job["status"], job["decision"]) == ("UNFIT", "skipped", "REJECT")
    assert not job["review_reasons"]
    assert job["first_contact_requires_review"] is False
    assert job["reason"] == "毕业届别不符"


def test_formal_decision_uses_verified_facts_without_granting_permission():
    base = {"level": "PERFECT", "reason": "职责有直接证据", "first_contact_requires_review": False}
    for flags, submitted, expected in [
        ({"is_major_company": True}, "PASS", "REVIEW"),
        ({"employment": {"is_major_client": True}}, "PASS", "REVIEW"),
        ({"employment": {"is_major_client": "是"}}, "PASS", "REVIEW"),
        ({"is_major_company": True}, "REJECT", "REJECT"),
        ({"level": "UNCERTAIN"}, "PASS", "REVIEW"),
        ({"is_major_company": None, "employment": {"is_major_client": False}}, "PASS", "PASS"),
        ({}, None, None),
    ]:
        raw = {**base, **flags}
        if submitted is not None:
            raw["decision"] = submitted
        normalized = jt.normalize_verdict(raw)
        assert normalized.get("decision") == expected
        assert normalized["first_contact_requires_review"] is False


def test_new_verdict_rejects_ambiguous_major_client_flag():
    with pytest.raises(ValueError, match="is_major_client"):
        jt.normalize_verdict({
            "level": "PERFECT", "reason": "有直接证据", "evidence": [],
            "entry_requirements": {"summary": "", "pending_checks": []},
            "salary_and_conditions": {"salary_terms": "", "assessment": "", "pending_checks": []},
            "decision": "PASS", "employment": {"is_major_client": "疑似大厂"},
        }, categorized=True)


def test_submit_publishes_verdict_before_contact(tmp_path: Path):
    jt.create(tmp_path, _job())
    task = jt.claim(tmp_path, "agent-a")

    jt.submit(tmp_path, task["task_id"], task["lease_token"], {
        "fit_level": "完美符合",
        "reason": "做过同类项目",
        "decision": "REVIEW",
        "review_reasons": ["核对正式投递规则"],
        "employment": {"relationship": "直签", "pending_checks": ["签约方名称"]},
        "resume_gaps": [" 补写项目交付证据 "],
        "missing": ["历史待确认项"],
        "salary_and_conditions": {"salary_terms": " 20-30K 含绩效 ", "pending_checks": [" 无责底薪 "]},
        "company_review": {"identity_status": "待核实", "reputation_status": "未记录核查", "risk": "待核实"},
        "skill_gaps": ["数据可视化"],
        "sources": [{"url": "https://example.com", "finding": "招聘说明"}],
        "contact_status": "contacted",
        "delivery_status": "已投递",
    })

    [row] = job_store.list_jobs(tmp_path)
    assert row["match_level"] == "PERFECT"
    assert row["decision"] == "REVIEW"
    assert row["review_reasons"] == ["核对正式投递规则"]
    assert row["employment"] == {"relationship": "直签", "pending_checks": ["签约方名称"]}
    assert row["resume_gaps"] == ["补写项目交付证据"]
    assert row["missing"] == ["历史待确认项"]
    assert row["salary_and_conditions"] == {"salary_terms": "20-30K 含绩效", "pending_checks": ["无责底薪"]}
    assert row["company_review"]["reputation_status"] == "未记录核查"
    assert row["skill_gaps"] == ["数据可视化"]
    assert row["sources"][0]["finding"] == "招聘说明"
    assert row["contact_status"] == ""
    assert row["status"] == "queued"


def test_normalize_legacy_salary_and_sources():
    sources = [{"url": "https://example.test", "finding": "旧来源"}]
    result = jt.normalize_verdict({
        "level": "PERFECT", "reason": "职责相符", "salary_and_conditions": " 20-30K ",
        "sources": sources, "company_review": {"risk": "已有明确线索", "legacy_flag": "保留"},
    })
    assert result["salary_and_conditions"] == {"salary_terms": "20-30K", "pending_checks": []}
    assert result["sources"] == sources
    assert "resume_gaps" not in result
    assert result["company_review"] == {"risk": "已有明确线索", "legacy_flag": "保留"}


def test_company_review_claims_require_qualified_sources():
    common = {"url": "https://example.test", "subject": "示例企业", "finding": "招聘信息"}
    source_items = [
        {**common, "category": "job_listing", "access": "opened"},
        {**common, "category": "identity", "access": "search_result"},
        {**common, "category": "identity", "access": "opened", "url": "https://not a host"},
        {**common, "category": "reputation", "access": "opened", "finding": "  "},
        {**common, "category": "reputation", "access": "blocked", "url": "https://example.test/reviews"},
        {**common, "category": "recruitment_risk", "access": "opened"},
    ]
    verdict = {"level": "PERFECT", "reason": "职责相符", "decision": "PASS", "match_score": 95,
               "first_contact_requires_review": False}
    result = jt.normalize_verdict({**verdict, "sources": source_items, "company_review": {
        "identity_status": "主体可查", "reputation_status": "找到相关评价", "risk": "未发现明确线索",
        "pending_checks": ["核实公司地址"],
    }})
    assert {key: result[key] for key in verdict} == verdict
    assert result["sources"] == source_items
    review = result["company_review"]
    assert review["identity_status"] == "待核实"
    assert review["reputation_status"] == "无法核查"
    assert review["risk"] == "待核实"
    assert review["pending_checks"][0] == "核实公司地址"
    assert len(review["pending_checks"]) == 4


def test_risk_requires_same_opened_subject_and_review_status_distinguishes_search_from_open():
    common = {"url": "https://example.test", "subject": "测试企业 Ａ", "finding": "检索记录"}
    identity = {**common, "category": "identity", "access": "opened"}
    risk = {**common, "category": "recruitment_risk", "access": "opened", "subject": "另一家企业",
            "url": "https://example.test/risk"}
    reputation = {**common, "category": "reputation", "access": "search_result"}
    review = {"identity_status": "主体可查", "reputation_status": "已检索未找到相关评价", "risk": "未发现明确线索"}
    verdict = {"level": "PERFECT", "reason": "职责相符", "company_review": review}

    different = jt.normalize_verdict({**verdict, "sources": [identity, risk, reputation]})["company_review"]
    assert different["identity_status"] == "主体可查"
    assert different["reputation_status"] == "已检索未找到相关评价"
    assert different["risk"] == "待核实"
    assert len(different["pending_checks"]) == 1

    risk = {**risk, "subject": "测试企业a"}
    repeated = jt.normalize_verdict({**verdict, "sources": [
        identity, {**identity, "url": "https://example.test/second-identity"},
        {**risk, "url": "https://EXAMPLE.test/#risk"}, reputation,
    ]})["company_review"]
    assert repeated["risk"] == "待核实"

    listing = jt.normalize_verdict({**verdict, "sources": [
        identity, risk, {**reputation, "url": risk["url"]}, {**risk, "category": "job_listing"},
    ]})["company_review"]
    assert listing["risk"] == "待核实"
    assert listing["reputation_status"] == "未记录核查"

    same = jt.normalize_verdict({**verdict, "sources": [identity, risk, reputation]})["company_review"]
    assert same == review

    found = {**review, "reputation_status": "找到相关评价", "public_feedback": ["反馈摘要"]}
    opened = jt.normalize_verdict({**verdict, "company_review": found, "sources": [
        identity, risk, {**reputation, "access": "opened"},
    ]})["company_review"]
    assert opened == found


def test_submit_excludes_known_job_url_from_company_identity(tmp_path: Path):
    job_url = "https://jobs.example.test/job-1"
    jt.create(tmp_path, _job(job_url=job_url))
    task = jt.claim(tmp_path, "agent-a")
    common = {"subject": "某某科技", "finding": "已查阅", "access": "opened"}
    saved = jt.submit(tmp_path, task["task_id"], task["lease_token"], {
        "level": "PERFECT", "reason": "职责相符",
        "company_review": {"identity_status": "主体可查", "risk": "未发现明确线索"},
        "sources": [
            {**common, "category": "identity", "url": job_url + "#identity"},
            {**common, "category": "recruitment_risk", "url": "https://example.test/risk"},
        ],
    })
    review = saved["verdict"]["company_review"]
    assert review["identity_status"] == "待核实" and review["risk"] == "待核实"
    assert job_store.get(tmp_path, "job-1")["company_review"] == review


def test_expired_lease_goes_back_to_queue(tmp_path: Path):
    """Agent 领了却没回，租约到期后别人还能接，不至于卡死整条流程。"""
    jt.create(tmp_path, _job())
    jt.claim(tmp_path, "agent-a", lease_seconds=30)

    # 直接把租约改到过去，模拟超时（不真等 30 秒）
    with closing(sqlite3.connect(jt.db_path(tmp_path))) as db, db:
        db.execute("UPDATE job_tasks SET lease_until=?", (time.time() - 1,))

    again = jt.claim(tmp_path, "agent-b")
    assert again is not None
    assert again["worker_id"] == "agent-b"
    assert "租约到期" in again["error"]


def test_wait_for_verdict_returns_after_submit(tmp_path: Path):
    jt.create(tmp_path, _job())
    task = jt.claim(tmp_path, "agent-a")

    def worker():
        time.sleep(0.2)
        jt.submit(
            tmp_path,
            task["task_id"],
            task["lease_token"],
            {"level": "COMPREHENSIVE", "reason": "方向相关但偏工程"},
        )

    thread = threading.Thread(target=worker)
    thread.start()
    got = jt.wait_for_verdict(tmp_path, task["task_id"], timeout=5, poll=0.1)
    thread.join()

    assert got["verdict"]["level"] == "COMPREHENSIVE"


def test_wait_for_verdict_times_out(tmp_path: Path):
    """超时必须抛出去：拿不到判定还继续，就是拿错档位去发消息。"""
    jt.create(tmp_path, _job())
    task = jt.claim(tmp_path, "agent-a")

    try:
        jt.wait_for_verdict(tmp_path, task["task_id"], timeout=0.3, poll=0.1)
    except TimeoutError:
        return
    raise AssertionError("应当超时")


def test_fail_marks_task_and_reason(tmp_path: Path):
    jt.create(tmp_path, _job())
    task = jt.claim(tmp_path, "agent-a")

    saved = jt.fail(tmp_path, task["task_id"], task["lease_token"], "JD 是空的")

    assert saved["status"] == "failed"
    assert saved["error"] == "JD 是空的"
