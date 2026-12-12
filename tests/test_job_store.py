"""岗位落库的测试。

这张表是「岗位完整信息」页面的唯一数据源，写入规则必须稳：
重复抓同一个岗位不能插两条，局部更新不能把 AI 的判断结果冲掉。
"""

from __future__ import annotations

import json
import sqlite3
import time
from contextlib import closing
from pathlib import Path

import pytest

from resume_assistant import job_store as js


def test_upsert_twice_keeps_one_row(tmp_path: Path):
    js.upsert(tmp_path, {"job_id": "j1", "title": "岗位一"})
    js.upsert(tmp_path, {"job_id": "j1", "salary": "20-30K"})

    jobs = js.list_jobs(tmp_path)

    assert len(jobs) == 1
    # 第二次只传了薪资，标题不能被清空
    assert jobs[0]["title"] == "岗位一"
    assert jobs[0]["salary"] == "20-30K"


def test_json_fields_roundtrip(tmp_path: Path):
    js.upsert(tmp_path, {
        "job_id": "j2",
        "tags": ["AI", "RAG"],
        "dimensions": {"core_duty": "MATCH"},
        "evidence": ["证据一"],
        "company_info": {"industry": "企业服务"},
    })

    job = js.get(tmp_path, "j2")

    assert job["tags"] == ["AI", "RAG"]
    assert job["dimensions"]["core_duty"] == "MATCH"
    assert job["evidence"] == ["证据一"]
    assert job["company_info"]["industry"] == "企业服务"


def test_partial_update_keeps_judgement(tmp_path: Path):
    js.upsert(tmp_path, {
        "job_id": "j3",
        "title": "岗位三",
        "match_level": "PERFECT",
        "reason": "核心职责完全对得上",
        "jd_text": "很长的 JD",
    })

    # 只改状态，判断结果和 JD 都得留着
    js.update_fields(tmp_path, "j3", {"status": "applied"})
    job = js.get(tmp_path, "j3")

    assert job["status"] == "applied"
    assert job["match_level"] == "PERFECT"
    assert job["reason"] == "核心职责完全对得上"
    assert job["jd_text"] == "很长的 JD"


def test_status_is_validated(tmp_path: Path):
    js.upsert(tmp_path, {"job_id": "j4", "title": "岗位四"})

    with pytest.raises(ValueError):
        js.update_fields(tmp_path, "j4", {"status": "随便写的"})


def test_unknown_field_is_ignored(tmp_path: Path):
    js.upsert(tmp_path, {"job_id": "j5", "title": "岗位五"})

    # 页面不该能改 job_id 这类关键字段
    js.update_fields(tmp_path, "j5", {"job_id": "hacked"})

    assert js.get(tmp_path, "j5") is not None
    assert js.get(tmp_path, "hacked") is None


def test_stats_counts_by_status(tmp_path: Path):
    js.upsert(tmp_path, {"job_id": "a", "status": "queued"})
    js.upsert(tmp_path, {"job_id": "b", "status": "queued"})
    js.upsert(tmp_path, {"job_id": "c", "status": "applied"})

    stats = js.stats(tmp_path)

    assert stats["total"] == 3
    assert stats["queued"] == 2
    assert stats["applied"] == 1
    assert stats["formal_applied"] == 0


def test_contact_result_preserves_verdict_and_formal_status(tmp_path: Path):
    js.upsert(tmp_path, {
        "job_id": "j6", "status": "queued", "suggestion": "准备项目案例",
    })

    assert js.reserve_contact(tmp_path, "j6")
    assert not js.reserve_contact(tmp_path, "j6")
    js.record_contact(tmp_path, "j6", "unverified", "请核实平台回执")
    assert js.get(tmp_path, "j6")["suggestion"] == "准备项目案例"

    js.update_fields(tmp_path, "j6", {"status": "applied"})
    js.record_contact(tmp_path, "j6", "contacted", confirmed_now=True)
    row = js.get(tmp_path, "j6")
    assert row["status"] == "applied"
    assert row["contact_status"] == "contacted"
    assert row["contacted_at"]
    assert row["suggestion"] == "准备项目案例"
    stats = js.stats(tmp_path)
    assert stats["contacted"] == 1
    assert stats["formal_applied"] == 1


def test_old_jobs_have_no_inferred_resume_source(tmp_path: Path):
    path = js.db_path(tmp_path)
    path.parent.mkdir()
    with closing(sqlite3.connect(path)) as con, con:
        con.executescript(js._SCHEMA)
        con.execute("INSERT INTO job_applications (job_id, created_at, updated_at) VALUES ('legacy', '', '')")

    [row] = js.list_jobs(tmp_path)
    assert row["job_id"] == "legacy"
    assert row["resume_analysis_id"] == ""
    assert row["resume_filename"] == ""


def test_scrape_time_migration_requires_a_matching_snapshot(tmp_path: Path):
    path = js.db_path(tmp_path)
    path.parent.mkdir()
    queued_at = 1700000000
    explicit_capture = "2025-10-07 14:10:00"
    with closing(sqlite3.connect(path)) as con, con:
        con.executescript(js._SCHEMA)
        con.execute("CREATE TABLE job_tasks (job_id TEXT, status TEXT, snapshot TEXT, created_at REAL)")
        for job_id in ("matching", "explicit", "changed", "missing", "invalid"):
            con.execute(
                "INSERT INTO job_applications (job_id, jd_text, created_at, updated_at) VALUES (?, ?, ?, ?)",
                (job_id, "岗位正文", "2026-10-08 15:32:00", "2026-10-09 11:22:00"),
            )
        for job_id, snapshot in (
            ("matching", {"jd_text": "岗位正文"}),
            ("explicit", {"jd_text": "岗位正文", "scraped_at": explicit_capture}),
            ("changed", {"jd_text": "另一份正文"}),
            ("invalid", None),
        ):
            con.execute("INSERT INTO job_tasks VALUES (?, 'judged', ?, ?)",
                        (job_id, json.dumps(snapshot) if snapshot else "{", queued_at))

    records = {row["job_id"]: row for row in js.list_jobs(tmp_path)}
    assert records["matching"]["scraped_at"] == time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(queued_at))
    assert records["explicit"]["scraped_at"] == explicit_capture
    assert records["matching"]["updated_at"] == "2026-10-09 11:22:00"
    assert all(records[key]["scraped_at"] == "" for key in ("changed", "missing", "invalid"))


def test_scrape_time_is_recovered_after_column_already_exists(tmp_path: Path):
    capture_time = "2026-11-10 17:49:45"
    for job_id in ("detail", "list", "changed", "no_capture"):
        js.upsert(tmp_path, {"job_id": job_id, "jd_text": "岗位正文"})
    js.upsert(tmp_path, {
        "job_id": "newer", "jd_text": "岗位正文", "scraped_at": "2026-11-10 19:00:00",
    })
    with closing(sqlite3.connect(js.db_path(tmp_path))) as con, con:
        con.execute("CREATE TABLE job_tasks (job_id TEXT, status TEXT, snapshot TEXT, created_at REAL)")
        matching = {"jd_text": "岗位正文", "scraped_at": capture_time}
        for job_id, snapshot in (
            ("detail", matching),
            ("list", matching),
            ("newer", matching),
            ("changed", {**matching, "jd_text": "不同岗位正文"}),
            ("no_capture", {"jd_text": "岗位正文"}),
        ):
            con.execute("INSERT INTO job_tasks VALUES (?, 'judged', ?, ?)",
                        (job_id, json.dumps(snapshot), 1794304185))

    assert js.get(tmp_path, "detail")["scraped_at"] == capture_time
    records = {row["job_id"]: row["scraped_at"] for row in js.list_jobs(tmp_path)}
    assert records == {
        "detail": capture_time, "list": capture_time, "newer": "2026-11-10 19:00:00",
        "changed": "", "no_capture": "",
    }
    with closing(sqlite3.connect(js.db_path(tmp_path))) as con:
        assert dict(con.execute("SELECT job_id, scraped_at FROM job_applications")) == records


def test_resume_source_tracks_verdict_and_survives_partial_writes(tmp_path: Path):
    def judge(**snapshot):
        with closing(js._connect(js.db_path(tmp_path))) as con, con:
            js.upsert_verdict(con, {"job_id": "j7", **snapshot}, {
                "level": "PERFECT", "reason": "核心职责符合", "resume_analysis_id": "model-supplied",
            })
        return js.get(tmp_path, "j7")

    first = judge(resume_analysis_id="previous", resume_filename="原简历.pdf")
    assert first["resume_analysis_id"] == "previous"
    assert first["resume_filename"] == "原简历.pdf"
    assert js.reserve_contact(tmp_path, "j7")
    js.record_contact(tmp_path, "j7", "contacted", confirmed_now=True)
    js.update_fields(tmp_path, "j7", {"status": "applied", "resume_analysis_id": "manual"})

    legacy = judge(resume_analysis_id="", resume_filename="不应采信.pdf")
    assert legacy["resume_analysis_id"] == "previous"
    assert legacy["resume_filename"] == "原简历.pdf"
    assert judge(resume_analysis_id="previous")["resume_filename"] == "原简历.pdf"
    assert judge(resume_analysis_id="current")["resume_filename"] == ""

    current = judge(resume_analysis_id="current", resume_filename="现简历.pdf")
    assert current["resume_analysis_id"] == "current"
    assert current["resume_filename"] == "现简历.pdf"
    assert current["contact_status"] == "contacted"
    assert current["status"] == "applied"
    assert current["application_confirmed"] == 1


def test_fresh_verdict_replaces_auto_status_but_keeps_manual_skip(tmp_path: Path):
    def judge(job_id, analysis_id, level):
        with closing(js._connect(js.db_path(tmp_path))) as con, con:
            js.upsert_verdict(con, {"job_id": job_id, "resume_analysis_id": analysis_id}, {"level": level})

    for job_id in ("auto", "manual"):
        judge(job_id, "previous", "UNFIT")
    js.update_fields(tmp_path, "manual", {"status": "skipped"})

    for job_id in ("auto", "manual"):
        judge(job_id, "current", "PERFECT")
        assert js.get(tmp_path, job_id)["match_level"] == "PERFECT"

    assert js.get(tmp_path, "auto")["status"] == "queued"
    assert js.get(tmp_path, "manual")["status"] == "skipped"
    judge("auto", "current", "UNFIT")
    assert js.get(tmp_path, "auto")["status"] == "skipped"


def test_current_resume_stats_and_list_order_ignore_old_assessments(tmp_path: Path):
    js.upsert(tmp_path, {"job_id": "old", "resume_analysis_id": "previous", "status": "queued"})
    js.upsert(tmp_path, {"job_id": "current", "resume_analysis_id": "current", "status": "skipped"})

    assert js.list_jobs(tmp_path, limit=1, current_resume_id="current")[0]["job_id"] == "current"
    assert js.stats(tmp_path)["total"] == 2
    current = js.stats(tmp_path, resume_analysis_id="current")
    assert (current["total"], current["queued"], current["skipped"]) == (1, 0, 1)
    assert js.stats(tmp_path, resume_analysis_id="")["total"] == 0


def test_applied_today_counts_only_today_and_only_applied(tmp_path: Path):
    """今日正式投递统计只计今天的已投递状态，不作为每次运行的额度。"""
    js.upsert(tmp_path, {"job_id": "today", "status": "applied"})
    js.update_fields(tmp_path, "today", {"status": "applied"})

    js.upsert(tmp_path, {"job_id": "yesterday", "status": "applied"})
    with closing(js._connect(js.db_path(tmp_path))) as con, con:
        con.execute(
            "UPDATE job_applications SET status = 'applied', applied_at = '2020-01-01 09:00:00' "
            "WHERE job_id = 'yesterday'"
        )

    js.upsert(tmp_path, {"job_id": "queued", "status": "queued"})

    assert js.applied_today(tmp_path) == 1
    assert js.applied_today(tmp_path, day="2020-01-01") == 1
