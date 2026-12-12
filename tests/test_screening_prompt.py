"""实际发布的 V3 在各 MCP 任务入口装配，并在轮次间保持独立。"""

import base64
import json
import shutil
import sqlite3
from contextlib import closing
from pathlib import Path

import pytest

from resume_assistant import deliver_workflow
from resume_assistant.job_search_analysis import AnalysisStore
from resume_assistant.screening_prompt import stage_prompt


def test_phase_rules_follow_tasks_and_remain_frozen(tmp_path):
    shipped = Path(__file__).resolve().parents[1] / "prompts"
    prompts = tmp_path / "prompts"
    shutil.copytree(shipped, prompts)
    resume_store = AnalysisStore(tmp_path)
    analysis_id = resume_store.start("sample.txt", base64.b64encode(b"fixture").decode(), {})["analysis_id"]
    task = resume_store.claim("test-agent")
    assert "## 提交简历分析" in task["prompt"]
    assert "## 提交岗位判定" not in task["prompt"]
    assert "## 提交本轮总结" not in task["prompt"]
    resume_store.submit(analysis_id, task["lease_token"], {
        "stage": "简历分析", "status": "等待用户确认", "resume_analysis": {"skills": ["质检"], "experience": ["按验收标准复核样本"]},
        "directions": [{"direction": "质检", "source": "AI 推荐", "basis": "已记录的经历与示例招聘来源中的质检职责相符。"}],
        "search_terms": ["质检"], "keywords": ["质检"],
        "sources": [{"url": "https://example.test/fixture"}],
    })
    review = resume_store.confirm(analysis_id, {"directions": ["质检"], "keywords": ["质检", "SQL"]})
    assert review["status"] == "review_pending"
    review_task = resume_store.claim("review-agent", analysis_id)
    assert review_task["prompt"] == task["prompt"]
    resume_store.submit_direction_review(analysis_id, review_task["lease_token"], [])

    run_id = deliver_workflow.create_run(tmp_path, analysis_id, mode="delivery")["run_id"]
    ctx = deliver_workflow.get_run(tmp_path, run_id)["context"]
    assert "## 提交岗位判定" in ctx["v3_prompt"]
    assert "## 提交本轮总结" not in ctx["v3_prompt"]
    assert "## 提交简历分析" not in ctx["v3_prompt"]
    assert "| J12 |" in ctx["job_screening_rules"]
    old_summary = (prompts / "knowledge" / "round_summary.md").read_text(encoding="utf-8").strip()
    (prompts / "knowledge" / "round_summary.md").write_text("新版收尾规则", encoding="utf-8")
    deliver_workflow.finish_run(tmp_path, run_id, "finished")
    summary = deliver_workflow.get_summary_context(tmp_path, run_id)["summary_prompt"]
    assert old_summary in summary and "新版收尾规则" not in summary
    assert "## 提交岗位判定" not in summary

    # 升级前的数据库只有轮次自带的完整 V3。
    with closing(sqlite3.connect(tmp_path / "data" / "resume_assistant.sqlite3")) as db, db:
        db.execute("ALTER TABLE deliver_runs DROP COLUMN summary_prompt")
        db.execute("UPDATE deliver_runs SET context=json_set(context, '$.v3_prompt', '旧版完整规则')")
    assert deliver_workflow.get_summary_context(tmp_path, run_id)["summary_prompt"] == "旧版完整规则"


def test_direction_evidence_is_required_for_new_submissions_and_optional_in_old_records(tmp_path):
    shutil.copytree(Path(__file__).resolve().parents[1] / "prompts", tmp_path / "prompts")
    store = AnalysisStore(tmp_path)
    analysis_id = store.start("sample.txt", base64.b64encode(b"fixture").decode(), {})["analysis_id"]
    token = store.claim("fixture-agent")["lease_token"]
    direction = {"direction": "内容评测", "source": "两者重合",
                 "basis": "有内容复核经历，对应示例招聘页的错误分类职责。"}
    result = {"stage": "简历分析", "status": "等待用户确认", "resume_analysis": {"experience": ["内容复核"]},
              "search_terms": ["内容评测"], "keywords": [], "sources": [{"url": "https://example.test/jobs"}]}
    for invalid in ("内容评测", {"direction": "内容评测"}, {**direction, "basis": "  "}, {**direction, "source": ""}):
        with pytest.raises(ValueError, match="依据"):
            store.submit(analysis_id, token, {**result, "directions": [invalid]})

    store.submit(analysis_id, token, {**result, "directions": [direction]})
    store.confirm(analysis_id, {"directions": ["内容评测"], "search_terms": ["内容评测"], "keywords": []})
    research = store.get_confirmed_profile(analysis_id, include_research=True)["direction_research"]
    assert research["basis"] == [direction] and research["sources"] == result["sources"]

    with closing(sqlite3.connect(store.path)) as db, db:
        db.execute("UPDATE resume_analysis SET result=json_set(result, '$.direction_details', json(?)) WHERE analysis_id=?",
                   (json.dumps(["内容评测"]), analysis_id))
    previous = store.get_confirmed_profile(analysis_id, include_research=True)["direction_research"]
    assert previous["directions"] == ["内容评测"] and previous["basis"] == []


@pytest.mark.parametrize("profile", [
    {"experience_evidence": [{"experience": "课程练习", "contribution": "核对数据表中的重复记录。"}]},
    {"evidence_limits": "材料仅列 SQL，未说明是否用它完成过查询任务。"},
    {"experience": ["在校期间整理问卷并复核录入差错。"]},
])
def test_resume_profile_validation_retries_same_claim_and_keeps_evidence(tmp_path, profile):
    shutil.copytree(Path(__file__).resolve().parents[1] / "prompts", tmp_path / "prompts")
    store = AnalysisStore(tmp_path)
    analysis_id = store.start("sample.txt", base64.b64encode(b"fixture").decode(), {})["analysis_id"]
    token = store.claim("test-agent")["lease_token"]
    result = {
        "stage": "简历分析", "status": "等待用户确认", "keywords": ["SQL"],
        "directions": [{"direction": "数据质检", "source": "AI 推荐", "basis": "测试岗位涉及数据核查。"}],
        "search_terms": ["数据质检"], "sources": [{"url": "https://example.test/job"}],
    }
    for invalid in ({}, {"skills": ["SQL"]}, {"evidence_limits": "待补充"},
                    {"experience": ["  ", "sql"]},
                    {"experience_evidence": [{"experience": "课程练习"}]},
                    {"experience_evidence": [{"contribution": "复核录入差错"}]}):
        with pytest.raises(ValueError, match="experience_evidence"):
            store.submit(analysis_id, token, {**result, "resume_analysis": invalid})
        assert store.get(analysis_id)["status"] == "processing"
    saved = store.submit(analysis_id, token, {**result, "resume_analysis": profile})
    assert saved["status"] == "ready"
    store.confirm(analysis_id, {"directions": ["数据质检"], "search_terms": ["数据质检"], "keywords": ["SQL"]})
    assert store.get_confirmed_profile(analysis_id)["resume_analysis"] == profile


def test_no_suggested_direction_allows_empty_profile(tmp_path):
    shutil.copytree(Path(__file__).resolve().parents[1] / "prompts", tmp_path / "prompts")
    store = AnalysisStore(tmp_path)
    analysis_id = store.start("sample.txt", base64.b64encode(b"fixture").decode(), {})["analysis_id"]
    token = store.claim("test-agent")["lease_token"]
    saved = store.submit(analysis_id, token, {
        "stage": "简历分析", "status": "等待用户确认", "keywords": [],
        "directions": [], "search_terms": [], "resume_analysis": {},
        "sources": [{"url": "https://example.test/job"}],
    })
    assert saved["status"] == "ready"


def test_standalone_prompt_and_missing_reference(tmp_path):
    assert stage_prompt(tmp_path, "自定义单文件", "resume_directions") == "自定义单文件"
    with pytest.raises(ValueError, match="knowledge/resume_directions.md"):
        stage_prompt(tmp_path, "{stage_reference}", "resume_directions")
