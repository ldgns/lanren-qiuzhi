from __future__ import annotations

import base64
import json
import sqlite3
from contextlib import closing
from pathlib import Path

import pytest

from resume_assistant import deliver_workflow, job_tasks
from resume_assistant.job_search_analysis import AnalysisStore


def _core_counts(context: dict) -> dict:
    return {key: context["counts"][key] for key in ("judged", "eligible", "contacted", "target")}


def _confirmed_resume(root: Path) -> tuple[AnalysisStore, str]:
    prompts = root / "prompts"
    prompts.mkdir()
    (prompts / "ai_screening_v3.md").write_text("# V3", encoding="utf-8")
    (prompts / "job_screening_rules.md").write_text("# Rules", encoding="utf-8")
    knowledge = prompts / "knowledge"
    knowledge.mkdir()
    (knowledge / "company_review.md").write_text("# Company review", encoding="utf-8")
    (knowledge / "jd_review.md").write_text("# JD review", encoding="utf-8")
    store = AnalysisStore(root)
    analysis_id = store.start("resume.txt", base64.b64encode(b"fixture").decode(), {})["analysis_id"]
    task = store.claim("analysis-worker")
    store.submit(analysis_id, task["lease_token"], {
        "stage": "简历分析", "status": "等待用户确认", "resume_analysis": {"skills": ["质检"], "experience": ["按验收标准复核样本"]},
        "directions": [{"direction": "质检", "source": "AI 推荐", "basis": "已记录的经历与示例招聘来源中的质检职责相符。"}],
        "search_terms": ["质检"], "keywords": [],
        "sources": [{"url": "https://example.test/reference"}],
    })
    store.confirm(analysis_id, {"directions": ["质检"], "keywords": []})
    return store, analysis_id


def _judge(root: Path, run_id: str, title: str, *, level="COMPREHENSIVE", verdict_fields=None, **job_fields) -> None:
    job_tasks.create(root, {
        "run_id": run_id, "job_id": "job-1", "title": title, "company": "测试公司",
        "job_url": "https://example.test/job-1", "jd_text": "岗位职责", **job_fields,
    })
    task = job_tasks.claim(root, "review-worker", run_id=run_id)
    job_tasks.submit(root, task["task_id"], task["lease_token"], {
        "level": level, "reason": f"{title}的工作与经历有交集", **(verdict_fields or {}),
    })


@pytest.mark.parametrize("send_levels,eligible,contacted,unverified,remaining", [
    ([], 2, 0, 0, 3),
    (["PERFECT"], 4, 1, 1, 3),
    (["PERFECT"], 4, None, 0, None),
    (["PERFECT"], 4, 1, None, None),
    (["PERFECT"], 6, 5, 1, 0),
])
def test_summary_reports_remaining_target_from_its_own_run(tmp_path, send_levels, eligible, contacted,
                                                         unverified, remaining):
    _, analysis_id = _confirmed_resume(tmp_path)
    run_id = deliver_workflow.create_run(tmp_path, analysis_id, mode="delivery", summary_target=5,
                                         auto_send_levels=send_levels)["run_id"]
    (tmp_path / "data" / "deliver_run.json").write_text(json.dumps({
        "run_id": run_id, "unverified": unverified,
    }), encoding="utf-8")
    deliver_workflow.finish_run(tmp_path, run_id, "stopped", eligible=eligible, contacted=contacted)
    counts = deliver_workflow.get_summary_context(tmp_path, run_id)["counts"]
    assert counts["remaining_target"] == remaining


def test_summary_freezes_jobs_and_ignores_manual_review(tmp_path: Path):
    store, analysis_id = _confirmed_resume(tmp_path)
    run_id = deliver_workflow.create_run(tmp_path, analysis_id, mode="delivery", summary_target=3)["run_id"]
    assert deliver_workflow.get_latest_summary(tmp_path)["summary_status"] == "running"
    assert deliver_workflow.mark_running(tmp_path, run_id)
    _judge(tmp_path, run_id, "本轮岗位")
    job_tasks.create(tmp_path, {"run_id": run_id, "job_id": "waiting-job", "title": "没有判定"})
    deliver_workflow.finish_run(tmp_path, run_id, "stopped", eligible=1, contacted=0)
    report_input = deliver_workflow.get_summary_context(tmp_path)
    assert report_input["run_id"] == run_id
    assert report_input["summary_status"] == "awaiting_agent" and report_input["status"] == "stopped"
    assert _core_counts(report_input) == {"judged": 1, "eligible": 1, "contacted": 0, "target": 3}
    assert report_input["resume_analysis"] == {"skills": ["质检"], "experience": ["按验收标准复核样本"]}
    [frozen] = report_input["jobs"]
    assert frozen["job_id"] == "job-1" and frozen["title"] == "本轮岗位"
    assert "jd_text" not in frozen and frozen["verdict"]["level"] == "COMPREHENSIVE"

    review_id = deliver_workflow.create_run(tmp_path, analysis_id, mode="review")["run_id"]
    assert deliver_workflow.mark_running(tmp_path, review_id)
    _judge(tmp_path, review_id, "复评改名")
    deliver_workflow.finish_run(tmp_path, review_id, "finished")
    assert deliver_workflow.get_summary_context(tmp_path, review_id) is None
    assert deliver_workflow.get_summary_context(tmp_path) == report_input

    suggestion = {"job_id": "job-1", "reason": "职责有交集", "gap": "可补案例", "next_step": "补充真实项目"}
    with pytest.raises(ValueError, match="只能引用本轮"):
        deliver_workflow.submit_summary(tmp_path, run_id, {
            "overview": "本轮部分完成", "stretch_jobs": [{**suggestion, "job_id": "waiting-job"}],
        })
    saved = deliver_workflow.submit_summary(tmp_path, run_id, {
        "overview": "本轮部分完成", "strengths": ["有质检证据"],
        "skills": [{"skill": "错例归因", "action": "整理真实复核案例"}],
        "stretch_jobs": [{**suggestion, "title": "模型随意填写", "job_url": "https://fake.test/"}],
    })
    assert saved["summary_status"] == "ready"
    assert saved["summary"]["stretch_jobs"] == [{
        **suggestion, "title": "本轮岗位", "company": "测试公司", "job_url": "https://example.test/job-1",
    }]
    assert deliver_workflow.submit_summary(tmp_path, run_id, {"overview": "后来的重复提交"}) == saved
    assert deliver_workflow.get_latest_summary(tmp_path) == saved

    store.start("replacement.txt", base64.b64encode(b"different").decode(), {})
    assert deliver_workflow.get_latest_summary(tmp_path) == {"summary_status": "no_current_run", "previous": saved}
    assert deliver_workflow.get_summary_context(tmp_path) is None


def test_major_company_entry_gap_is_a_development_reference(tmp_path: Path):
    _, analysis_id = _confirmed_resume(tmp_path)
    run_id = deliver_workflow.create_run(tmp_path, analysis_id, mode="delivery")["run_id"]
    _judge(tmp_path, run_id, "模型评测负责人", job_id="lead", level="UNFIT",
           jd_text="岗位要求独立搭建评测体系", verdict_fields={
               "is_major_company": True, "reason": "方向对口，用户确认尚无独立搭建体系的经历",
               "career_reference": {"direction": "评测体系设计", "profile_basis": "已有质检经历",
                                    "jd_quote": "独立搭建评测体系", "next_step": "先为单一任务设计评测指标"},
           })
    _judge(tmp_path, run_id, "已排除岗位", job_id="excluded", verdict_fields={"decision": "REJECT"})
    _judge(tmp_path, run_id, "可推进的评测岗", job_id="open", level="UNCERTAIN", verdict_fields={"decision": "REVIEW"})
    deliver_workflow.finish_run(tmp_path, run_id, "finished")

    suggestion = {"reason": "评测方向对口", "gap": "需确认项目范围", "next_step": "核实职责"}
    for job_id in ("lead", "excluded"):
        with pytest.raises(ValueError, match="不能列入冲刺岗位"):
            deliver_workflow.submit_summary(tmp_path, run_id, {
                "overview": "本轮评测岗位", "stretch_jobs": [{**suggestion, "job_id": job_id}],
            })

    report = {
        "overview": "已评估三个岗位",
        "job_patterns": ["样本同时包含评测执行岗和体系设计岗。"],
        "career_directions": [{"direction": "评测体系设计", "next_step": "从独立设计一项评测任务开始", "job_ids": ["lead"]}],
        "skills": [{"skill": "设计评测指标", "action": "针对已有任务设计一组可复核的指标", "job_ids": ["lead"]}],
        "stretch_jobs": [{**suggestion, "job_id": "open"}],
    }
    saved = deliver_workflow.submit_summary(tmp_path, run_id, report)
    assert saved["summary"]["job_patterns"] == report["job_patterns"]
    assert [job["job_id"] for job in saved["summary"]["career_directions"][0]["jobs"]] == ["lead"]
    assert saved["summary"]["skills"][0]["jobs"][0]["job_id"] == "lead"
    assert [item["job_id"] for item in saved["summary"]["stretch_jobs"]] == ["open"]
    assert saved["level_counts"]["UNFIT"] == 1

    # 旧版已存总结也以原轮次的判定为准；仍保留有依据的发展建议。
    legacy_report = {**saved["summary"], "stretch_jobs": [
        *saved["summary"]["stretch_jobs"], {**suggestion, "job_id": "lead"},
    ]}
    with closing(sqlite3.connect(job_tasks.db_path(tmp_path))) as db, db:
        db.execute("UPDATE deliver_runs SET summary_report=? WHERE run_id=?", (json.dumps(legacy_report), run_id))
    assert deliver_workflow.get_latest_summary(tmp_path) == saved


def test_summary_marks_unknown_counts_and_empty_failures(tmp_path: Path):
    _, analysis_id = _confirmed_resume(tmp_path)
    legacy_id = deliver_workflow.create_run(tmp_path, analysis_id)["run_id"]
    deliver_workflow.finish_run(tmp_path, legacy_id, "finished")
    assert deliver_workflow.get_summary_context(tmp_path, legacy_id) is None
    assert deliver_workflow.get_latest_summary(tmp_path) is None

    # 老版本队列尚未经过迁移，进程在读取岗位前退出时也应能正常结束轮次。
    with closing(sqlite3.connect(job_tasks.db_path(tmp_path))) as db, db:
        db.execute("CREATE TABLE job_tasks (task_id INTEGER PRIMARY KEY, job_id TEXT)")
    early_id = deliver_workflow.create_run(tmp_path, analysis_id, mode="delivery", summary_target=5)["run_id"]
    deliver_workflow.finish_run(tmp_path, early_id, "failed", "进程没有启动")
    early = deliver_workflow.get_latest_summary(tmp_path)
    assert early["summary_status"] == "empty" and early["error"] == "进程没有启动"
    assert _core_counts(early) == {"judged": 0, "eligible": None, "contacted": None, "target": 5}
    with closing(sqlite3.connect(job_tasks.db_path(tmp_path))) as db, db:
        db.execute("DROP TABLE job_tasks")

    run_id = deliver_workflow.create_run(tmp_path, analysis_id, mode="delivery")["run_id"]
    assert deliver_workflow.mark_running(tmp_path, run_id)
    _judge(tmp_path, run_id, "已完成岗位")
    deliver_workflow.finish_run(tmp_path, run_id, "failed", "进程提前退出")
    result = deliver_workflow.get_summary_context(tmp_path)
    assert result["summary_status"] == "awaiting_agent" and result["status"] == "failed"
    assert _core_counts(result) == {"judged": 1, "eligible": None, "contacted": None, "target": 5}
    assert result["jobs"][0]["title"] == "已完成岗位"


def test_recovers_legacy_delivery_without_confusing_empty_run_or_review(tmp_path: Path):
    _, analysis_id = _confirmed_resume(tmp_path)
    judged_id = deliver_workflow.create_run(tmp_path, analysis_id)["run_id"]
    _judge(tmp_path, judged_id, "保留的岗位", scraped_at="2026-11-10 17:53:00")
    deliver_workflow.finish_run(tmp_path, judged_id, "stopped")

    review_id = deliver_workflow.create_run(tmp_path, analysis_id)["run_id"]
    _judge(tmp_path, review_id, "旧版单岗复评", job_id="reviewed-job",
           scraped_at="2026-11-10 17:56:00", jd_source="live_verified")
    deliver_workflow.finish_run(tmp_path, review_id, "finished")
    assert deliver_workflow.get_summary_context(tmp_path, review_id) is None

    empty_id = deliver_workflow.create_run(tmp_path, analysis_id)["run_id"]
    deliver_workflow.finish_run(tmp_path, empty_id, "stopped")
    (tmp_path / "data" / "deliver_run.json").write_text(json.dumps({
        "mode": "delivery", "run_id": empty_id, "running": False,
        "done": 0, "eligible": 0, "sent": 0, "eligible_target": 5,
    }), encoding="utf-8")

    report = deliver_workflow.get_latest_summary(tmp_path)
    assert report["run_id"] == empty_id and report["summary_status"] == "empty"
    assert _core_counts(report) == {"judged": 0, "eligible": 0, "contacted": 0, "target": 5}
    previous = report["previous"]
    assert previous["run_id"] == judged_id and previous["summary_status"] == "awaiting_agent"
    assert _core_counts(previous) == {"judged": 1, "eligible": None, "contacted": None, "target": 5}
    assert previous["recovered"] and previous["level_counts"]["COMPREHENSIVE"] == 1

    new_run = deliver_workflow.create_run(tmp_path, analysis_id, mode="delivery")["run_id"]
    _judge(tmp_path, new_run, "新一轮的同一岗位")
    saved = deliver_workflow.submit_summary(tmp_path, judged_id, {"overview": "按保留的岗位统计"})
    assert saved["summary_status"] == "ready"
    assert deliver_workflow.get_summary_context(tmp_path, judged_id)["jobs"][0]["title"] == "保留的岗位"

def test_development_notes_survive_run_and_require_evidence_from_this_job(tmp_path):
    _, analysis_id = _confirmed_resume(tmp_path)
    run = deliver_workflow.create_run(tmp_path, analysis_id, mode="delivery")
    run_id = run["run_id"]
    assert deliver_workflow.mark_running(tmp_path, run_id)
    note = {"direction": "质量分析", "profile_basis": "有质检经验",
            "jd_quote": "核对抽样误差", "next_step": "复查一批样本并写出误差分析"}
    with pytest.raises(ValueError, match="career_reference"):
        _judge(tmp_path, run_id, "示例岗", salary="20-30K", salary_scope="development_only")
    with pytest.raises(ValueError, match="原文|引文"):
        _judge(tmp_path, run_id, "示例岗", verdict_fields={"career_reference": note})
    _judge(tmp_path, run_id, "示例岗", level="UNFIT", salary="20-30K", salary_accept_k=[8, 14],
           jd_text="工作包括核对抽样误差。", verdict_fields={"career_reference": note})
    deliver_workflow.finish_run(tmp_path, run_id, "finished", eligible=0, contacted=0)
    context = deliver_workflow.get_summary_context(tmp_path, run_id)
    assert context["high_reference_job_ids"] == ["job-1"]
    assert context["direction_research"]["sources"][0]["url"] == "https://example.test/reference"
    assert context["jobs"][0]["verdict"]["career_reference"] == note
    assert not context["jobs"][0]["verdict"].get("reference_only")
    for key in ("career_directions", "stretch_jobs"):
        item = {"job_ids": ["other"], "direction": "其他", "next_step": "学习"} if key == "career_directions" else {"job_id": "job-1"}
        with pytest.raises(ValueError):
            deliver_workflow.submit_summary(tmp_path, run_id, {"overview": "测试", key: [item]})
    saved = deliver_workflow.submit_summary(tmp_path, run_id, {"overview": "本轮参考", "career_directions": [
        {"direction": "质量分析", "next_step": "练习抽样复核", "job_ids": ["job-1"]}]})
    assert saved["summary"]["career_directions"][0]["jobs"][0]["salary"] == "20-30K"
    assert saved["summary"]["stretch_jobs"] == []


def test_summary_lists_interrupted_segments_without_merging_round_counts_or_job_links(tmp_path):
    _, analysis_id = _confirmed_resume(tmp_path)
    previous_ids = []
    for index in range(2):
        run_id = deliver_workflow.create_run(tmp_path, analysis_id, mode="delivery")["run_id"]
        _judge(tmp_path, run_id, f"前段岗位{index}", job_id=f"old-{index}")
        deliver_workflow.finish_run(tmp_path, run_id, "failed", "等待判定超时", eligible=1, contacted=0)
        previous_ids.append(run_id)

    current = deliver_workflow.create_run(tmp_path, analysis_id, mode="delivery")["run_id"]
    _judge(tmp_path, current, "本段岗位")
    deliver_workflow.finish_run(tmp_path, current, "finished", eligible=1, contacted=0)
    result = deliver_workflow.get_summary_context(tmp_path, current, include_resume_text=True)
    assert [run["run_id"] for run in result["interrupted_runs"]] == previous_ids
    assert all(run["coverage_check"]["available_job_records"] == 1 for run in result["interrupted_runs"])
    assert result["counts"]["judged"] == 1 and len(result["jobs"]) == 1
    assert result["resume_text"] == "fixture" and result["resume_text_status"] == "available"
    assert "resume_text" not in deliver_workflow.get_summary_context(tmp_path, current)
    assert deliver_workflow.get_summary_context(tmp_path, previous_ids[0])["jobs"][0]["title"] == "前段岗位0"
    with pytest.raises(ValueError, match="本轮"):
        deliver_workflow.submit_summary(tmp_path, current, {
            "overview": "前段只作回顾，不冒充本轮岗位", "skills": [
                {"skill": "质量分析", "action": "整理质量记录", "job_ids": ["old-0"]},
            ],
        })

    next_run = deliver_workflow.create_run(tmp_path, analysis_id, mode="delivery")["run_id"]
    assert deliver_workflow.get_summary_context(tmp_path, next_run)["interrupted_runs"] == []


@pytest.mark.parametrize("changed", ["analysis_id", "resume_analysis", "keywords", "search_terms", "city", "auto_send_levels"])
def test_interrupted_summary_does_not_cross_changed_resume_or_conditions(tmp_path, changed):
    _, analysis_id = _confirmed_resume(tmp_path)
    previous = deliver_workflow.create_run(tmp_path, analysis_id, mode="delivery")["run_id"]
    _judge(tmp_path, previous, "旧范围岗位")
    deliver_workflow.finish_run(tmp_path, previous, "failed", "中断")
    current = deliver_workflow.create_run(tmp_path, analysis_id, mode="delivery")["run_id"]
    with closing(sqlite3.connect(tmp_path / "data" / "resume_assistant.sqlite3")) as db, db:
        context = json.loads(db.execute("SELECT context FROM deliver_runs WHERE run_id=?", (current,)).fetchone()[0])
        if changed == "analysis_id":
            context[changed] = "another-resume"
        elif changed == "resume_analysis":
            context[changed] = {"experience": ["另一类工作"]}
        else:
            context["config"][changed] = "另一城市" if changed == "city" else ["不同条件"]
        db.execute("UPDATE deliver_runs SET context=? WHERE run_id=?", (json.dumps(context), current))
    assert deliver_workflow.get_summary_context(tmp_path, current)["interrupted_runs"] == []


def test_summary_reports_missing_records_and_unfinished_tasks(tmp_path):
    _, analysis_id = _confirmed_resume(tmp_path)
    run_id = deliver_workflow.create_run(tmp_path, analysis_id, mode="delivery")["run_id"]
    _judge(tmp_path, run_id, "已保存岗位")
    job_tasks.create(tmp_path, {"run_id": run_id, "job_id": "unfinished", "title": "未完成岗位"})
    deliver_workflow.finish_run(tmp_path, run_id, "failed", "中断")
    with closing(sqlite3.connect(tmp_path / "data" / "resume_assistant.sqlite3")) as db, db:
        db.execute("UPDATE deliver_runs SET summary_input=json_set(summary_input, '$.judged', 3) WHERE run_id=?", (run_id,))
    check = deliver_workflow.get_summary_context(tmp_path, run_id)["coverage_check"]
    assert check["reported_judged"] == 3 and check["available_job_records"] == 1
    assert check["missing_judged_records"] == 2 and check["count_matches_records"] is False
    assert check["unfinished_tasks"] == 1


def test_summary_original_resume_is_unavailable_after_replacement(tmp_path):
    store, analysis_id = _confirmed_resume(tmp_path)
    run_id = deliver_workflow.create_run(tmp_path, analysis_id, mode="delivery")["run_id"]
    _judge(tmp_path, run_id, "原简历岗位")
    deliver_workflow.finish_run(tmp_path, run_id, "finished")
    store.start("replacement.txt", base64.b64encode(b"replacement").decode(), {})
    context = deliver_workflow.get_summary_context(tmp_path, run_id, include_resume_text=True)
    assert context["resume_text"] is None and context["resume_text_status"] == "unavailable"
    assert context["analysis_id"] == analysis_id


def test_resume_diagnosis_can_cover_more_than_five_real_issues(tmp_path):
    _, analysis_id = _confirmed_resume(tmp_path)
    run_id = deliver_workflow.create_run(tmp_path, analysis_id, mode="delivery")["run_id"]
    _judge(tmp_path, run_id, "示例岗位")
    deliver_workflow.finish_run(tmp_path, run_id, "finished")
    issues = ["求职定位", "成果说明", "能力深度", "责任范围", "作品证据", "时间线", "表述一致性"]
    saved = deliver_workflow.submit_summary(tmp_path, run_id, {"overview": "按实际问题诊断", "issues": issues})
    assert saved["summary"]["issues"] == issues


def test_summary_mcp_exposes_resume_and_coverage_without_issue_count_cap(tmp_path):
    import sys

    sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "tools"))
    from mcp_server import job_deliver_tools, make_job_deliver_dispatch

    _, analysis_id = _confirmed_resume(tmp_path)
    run_id = deliver_workflow.create_run(tmp_path, analysis_id, mode="delivery")["run_id"]
    _judge(tmp_path, run_id, "接口测试岗位")
    deliver_workflow.finish_run(tmp_path, run_id, "finished")
    tools = {tool["name"]: tool for tool in job_deliver_tools()}
    assert "include_resume_text" in tools["get_delivery_summary_context"]["inputSchema"]["properties"]
    assert "maxItems" not in tools["submit_delivery_summary"]["inputSchema"]["properties"]["summary"]["properties"]["issues"]
    dispatch = make_job_deliver_dispatch(tmp_path)
    result = dispatch("get_delivery_summary_context", {"run_id": run_id, "include_resume_text": True}, None)["context"]
    assert result["resume_text"] == "fixture"
    assert result["coverage_check"]["available_job_records"] == 1
    with pytest.raises(ValueError, match="布尔"):
        dispatch("get_delivery_summary_context", {"run_id": run_id, "include_resume_text": "true"}, None)


def test_summary_only_run_deduplicates_frozen_jobs_and_preserves_original_reports(tmp_path):
    _, analysis_id = _confirmed_resume(tmp_path)
    first = deliver_workflow.create_run(tmp_path, analysis_id, mode="delivery")["run_id"]
    _judge(tmp_path, first, "旧共享岗位", job_id="shared")
    _judge(tmp_path, first, "前段独有岗位", job_id="old-only")
    deliver_workflow.finish_run(tmp_path, first, "failed", "等待超时", eligible=2, contacted=0)
    original = deliver_workflow.submit_summary(tmp_path, first, {"overview": "前段原总结"})
    second = deliver_workflow.create_run(tmp_path, analysis_id, mode="delivery")["run_id"]
    _judge(tmp_path, second, "更新后的共享岗位", job_id="shared")
    _judge(tmp_path, second, "后段独有岗位", job_id="new-only")
    deliver_workflow.finish_run(tmp_path, second, "finished", eligible=2, contacted=0)
    path = tmp_path / "data" / "resume_assistant.sqlite3"
    with closing(sqlite3.connect(path)) as db:
        task_count = db.execute("SELECT count(*) FROM job_tasks").fetchone()[0]

    snapshot = deliver_workflow.create_summary_run(tmp_path, [second, first])
    context = deliver_workflow.get_summary_context(tmp_path, snapshot["run_id"])
    assert snapshot["mode"] == "summary" and context["summary_only"] is True
    assert context["summary_source_run_ids"] == [first, second]
    assert context["counts"]["judged"] == 3
    assert {job["job_id"]: job["title"] for job in context["jobs"]} == {
        "shared": "更新后的共享岗位", "old-only": "前段独有岗位", "new-only": "后段独有岗位",
    }
    saved = deliver_workflow.submit_summary(tmp_path, snapshot["run_id"], {
        "overview": "完整回顾", "skills": [{"skill": "归因分析", "action": "整理问题类型", "job_ids": ["old-only"]}],
    })
    assert deliver_workflow.get_latest_summary(tmp_path) == saved
    assert deliver_workflow.get_summary_context(tmp_path, first)["summary"] == original["summary"]
    with closing(sqlite3.connect(path)) as db:
        assert db.execute("SELECT count(*) FROM job_tasks").fetchone()[0] == task_count


def test_summary_only_run_rejects_duplicates_and_different_conditions(tmp_path):
    _, analysis_id = _confirmed_resume(tmp_path)
    first = deliver_workflow.create_run(tmp_path, analysis_id, mode="delivery")["run_id"]
    _judge(tmp_path, first, "旧岗位")
    deliver_workflow.finish_run(tmp_path, first, "finished")
    with pytest.raises(ValueError, match="不重复"):
        deliver_workflow.create_summary_run(tmp_path, [first, first])
    second = deliver_workflow.create_run(tmp_path, analysis_id, mode="delivery")["run_id"]
    _judge(tmp_path, second, "新岗位")
    deliver_workflow.finish_run(tmp_path, second, "finished")
    with closing(sqlite3.connect(tmp_path / "data" / "resume_assistant.sqlite3")) as db, db:
        db.execute("UPDATE deliver_runs SET context=json_set(context, '$.config.city', '另一城市') WHERE run_id=?", (second,))
    with pytest.raises(ValueError, match="不同简历"):
        deliver_workflow.create_summary_run(tmp_path, [first, second])


def test_summary_only_mcp_merges_and_saves_without_changing_source_runs(tmp_path):
    from mcp_server import handle, job_deliver_tools, make_job_deliver_dispatch

    _, analysis_id = _confirmed_resume(tmp_path)
    first = deliver_workflow.create_run(tmp_path, analysis_id, mode="delivery")["run_id"]
    _judge(tmp_path, first, "前段独有岗位", job_id="old-only")
    _judge(tmp_path, first, "旧共享岗位", job_id="shared")
    deliver_workflow.finish_run(tmp_path, first, "failed", "连接中断", eligible=2, contacted=0)
    original = deliver_workflow.submit_summary(tmp_path, first, {"overview": "原前段总结"})
    second = deliver_workflow.create_run(tmp_path, analysis_id, mode="delivery")["run_id"]
    _judge(tmp_path, second, "后段独有岗位", job_id="new-only")
    _judge(tmp_path, second, "更新共享岗位", job_id="shared")
    deliver_workflow.finish_run(tmp_path, second, "finished", eligible=2, contacted=0)
    before = {run_id: deliver_workflow.get_summary_context(tmp_path, run_id) for run_id in (first, second)}
    path = tmp_path / "data" / "resume_assistant.sqlite3"
    with closing(sqlite3.connect(path)) as db:
        tasks_before = db.execute("SELECT count(*) FROM job_tasks").fetchone()[0]

    tools = job_deliver_tools()
    dispatch = make_job_deliver_dispatch(tmp_path)
    listed = handle({"jsonrpc": "2.0", "id": 1, "method": "tools/list"}, "",
                    tools=tools, dispatch=dispatch)["result"]["tools"]
    tool = next(item for item in listed if item["name"] == "create_delivery_summary_run")
    assert tool["inputSchema"]["required"] == ["source_run_ids"]
    assert tool["annotations"]["readOnlyHint"] is False
    assert tool["annotations"]["openWorldHint"] is False

    def call(name, arguments):
        result = handle({"jsonrpc": "2.0", "id": 2, "method": "tools/call",
                         "params": {"name": name, "arguments": arguments}}, "",
                        tools=tools, dispatch=dispatch)["result"]
        assert result["isError"] is False, result
        return json.loads(result["content"][0]["text"])

    assert call("get_delivery_summary_context", {"run_id": second})["context"]["interrupted_runs"][0]["run_id"] == first
    merged = call("create_delivery_summary_run", {"source_run_ids": [second, first]})["run"]
    new_id = merged["run_id"]
    assert new_id not in {first, second}
    context = call("get_delivery_summary_context", {"run_id": new_id, "include_resume_text": True})["context"]
    assert context["summary_only"] is True and context["summary_source_run_ids"] == [first, second]
    assert context["resume_text"] == "fixture"
    assert context["counts"]["judged"] == 3 and context["coverage_check"]["count_matches_records"] is True
    assert {job["job_id"]: job["title"] for job in context["jobs"]} == {
        "old-only": "前段独有岗位", "new-only": "后段独有岗位", "shared": "更新共享岗位",
    }
    saved = call("submit_delivery_summary", {"run_id": new_id, "summary": {
        "overview": "覆盖中断前后全部已保存记录",
        "skills": [{"skill": "错例归因", "action": "整理复核案例", "job_ids": ["old-only"]}],
    }})["report"]
    assert saved["summary_status"] == "ready" and deliver_workflow.get_latest_summary(tmp_path) == saved
    assert deliver_workflow.get_summary_context(tmp_path, first)["summary"] == original["summary"]
    for run_id in (first, second):
        assert deliver_workflow.get_summary_context(tmp_path, run_id) == before[run_id]
    with closing(sqlite3.connect(path)) as db:
        assert db.execute("SELECT count(*) FROM job_tasks").fetchone()[0] == tasks_before
        assert db.execute("SELECT count(*) FROM deliver_runs WHERE status IN ('starting','running')").fetchone()[0] == 0


@pytest.mark.parametrize("source_ids", [None, "run-id", {}, [{}], [False], [""], ["  "], ["x" * 101], []])
def test_summary_only_mcp_rejects_malformed_run_ids(tmp_path, source_ids):
    from mcp_server import handle, job_deliver_tools, make_job_deliver_dispatch

    result = handle({"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {
        "name": "create_delivery_summary_run", "arguments": {"source_run_ids": source_ids},
    }}, "", tools=job_deliver_tools(), dispatch=make_job_deliver_dispatch(tmp_path))["result"]
    assert result["isError"] is True
    assert not (tmp_path / "data").exists()


@pytest.mark.parametrize("blocked", ["duplicate", "running", "conditions", "replaced"])
def test_summary_only_mcp_rejects_invalid_scope_without_adding_snapshot(tmp_path, blocked):
    from mcp_server import make_job_deliver_dispatch

    store, analysis_id = _confirmed_resume(tmp_path)
    first = deliver_workflow.create_run(tmp_path, analysis_id, mode="delivery")["run_id"]
    _judge(tmp_path, first, "前段岗位")
    deliver_workflow.finish_run(tmp_path, first, "failed", "中断")
    second = deliver_workflow.create_run(tmp_path, analysis_id, mode="delivery")["run_id"]
    _judge(tmp_path, second, "后段岗位")
    if blocked != "running":
        deliver_workflow.finish_run(tmp_path, second, "finished")
    source_ids = [first, second]
    path = tmp_path / "data" / "resume_assistant.sqlite3"
    if blocked == "duplicate":
        source_ids = [first, f" {first} "]
    elif blocked == "conditions":
        with closing(sqlite3.connect(path)) as db, db:
            db.execute("UPDATE deliver_runs SET context=json_set(context, '$.config.city', '另一城市') WHERE run_id=?", (second,))
    elif blocked == "replaced":
        store.start("replacement.txt", base64.b64encode(b"replacement").decode(), {})
    with pytest.raises(ValueError):
        make_job_deliver_dispatch(tmp_path)("create_delivery_summary_run", {"source_run_ids": source_ids}, None)
    with closing(sqlite3.connect(path)) as db:
        assert db.execute("SELECT count(*) FROM deliver_runs WHERE mode='summary'").fetchone()[0] == 0
