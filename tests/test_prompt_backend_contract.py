"""工具公开的字段经实际 MCP 分发、落库、网页渲染和总结读回保持一致。"""

from __future__ import annotations

import base64
import json
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

from resume_assistant import deliver_workflow, job_store, job_tasks
from resume_assistant.job_search_analysis import AnalysisStore

PROJECT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(PROJECT / "tools"))
from mcp_server import job_deliver_tools, make_job_deliver_dispatch, make_job_search_dispatch


@pytest.fixture
def workflow(tmp_path):
    shutil.copytree(PROJECT / "prompts", tmp_path / "prompts")
    store = AnalysisStore(tmp_path)
    analysis_id = store.start("fixture.txt", base64.b64encode(b"fictional resume").decode(), {})["analysis_id"]
    analysis = make_job_search_dispatch(store)
    task = analysis("claim_job_search_analysis", {"worker_id": "profile-test"}, None)["task"]
    analysis("submit_job_search_analysis", {
        "analysis_id": analysis_id, "lease_token": task["lease_token"], "result": {
            "stage": "简历分析", "status": "等待用户确认",
            "resume_analysis": {"experience_evidence": [{
                "experience": "课程项目", "contribution": "按既定规则复核文本样本并记录差错。",
            }]},
            "directions": [{"direction": "文本评测", "source": "AI 推荐", "basis": "复核经历对应示例岗位的文本核对任务。"}],
            "search_terms": ["文本评测"], "keywords": [], "sources": [{"url": "https://example.test/jobs"}],
        },
    }, None)
    store.confirm(analysis_id, {"directions": ["文本评测"], "search_terms": ["文本评测"], "keywords": []})
    run_id = deliver_workflow.create_run(tmp_path, analysis_id, mode="delivery", auto_send_levels=[])["run_id"]
    deliver_workflow.mark_running(tmp_path, run_id)
    for job_id in ("reference", "ordinary"):
        job_tasks.create(tmp_path, {
            "run_id": run_id, "job_id": job_id, "title": "示例文本评测岗", "company": "示例公司",
            "job_url": f"https://example.test/{job_id}",
            "jd_text": "按既定规则复核文本样本。独立设计评测标准并验收。",
            "resume_analysis_id": analysis_id, "verdict_schema_version": job_tasks.CATEGORIZED_VERDICT_VERSION,
        })
    return make_job_deliver_dispatch(tmp_path), run_id


def full_verdict():
    return {
        "fit_level": "待确定", "decision": "REVIEW", "reason": "复核任务有依据，独立设计标准的责任尚待确认。",
        "evidence": ["按规则复核 → 直接做过 → 课程项目复核文本并记录差错。"],
        "entry_requirements": {"summary": "无其他明确入场条件", "pending_checks": []},
        "salary_and_conditions": {"salary_terms": "薪资面议", "assessment": "当前未设最低薪资", "pending_checks": []},
        "work_hours": None, "is_major_company": False, "first_contact_requires_review": False,
        "employment": {
            "recruitment_channel": "企业自行招聘", "relationship": "企业直签",
            "contract_employer": "示例公司", "client_company": None, "is_major_client": None,
            "basis": "模拟岗位说明给出的签约安排", "pending_checks": [],
        },
        "application_rules": {
            "status": "未公开推荐限制", "rules": ["通过招聘原页申请"], "trigger": None,
            "scope": "本岗位", "source": "模拟岗位说明", "next_eligible_date": None,
        },
        "company_review": {"identity_status": "待核实", "reputation_status": "未记录核查", "risk": "待核实"},
        "resume_gaps": ["可补课程项目中的复核任务"], "skill_gaps": ["设计可验证的评测标准"],
        "review_reasons": ["确认是否需要入职即独立设计评测标准"], "suggestion": "先核对设计责任与培训范围。",
        "sources": [{"category": "job_listing", "access": "opened", "subject": "示例文本评测岗",
                     "finding": "复核与独立设计分别列出", "url": "https://example.test/reference", "date": None}],
        "career_reference": {
            "direction": "评测标准设计", "profile_basis": "已有按规则复核和差错记录基础",
            "jd_quote": "独立设计评测标准并验收", "next_step": "用一组样本设计评分标准并验证一致性。",
        },
        "resume_optimization": {
            "priority_reason": "已有复核任务可具体呈现",
            "edits": [{"location": "课程项目", "suggestion": "说明本人复核内容与产出", "draft": "按既定规则复核文本样本并记录差错。"}],
            "apply_timing": "先确认标准设计是否属于入职必需交付。",
        },
    }


@pytest.mark.parametrize("compact", [False, True])
def test_published_schema_fields_survive_save_receipt_and_readback(workflow, tmp_path, compact):
    dispatch, run_id = workflow
    task = dispatch("claim_job_task", {"worker_id": "judge", "run_id": run_id}, None)["task"]
    verdict = full_verdict()
    schema = next(tool for tool in job_deliver_tools() if tool["name"] == "submit_job_verdict")["inputSchema"]
    fields = schema["properties"]["verdict"]["properties"]
    for key in ("employment", "application_rules", "resume_optimization"):
        assert verdict[key].keys() <= fields[key]["properties"].keys()
    edit_fields = fields["resume_optimization"]["properties"]["edits"]["items"]["properties"]
    assert verdict["resume_optimization"]["edits"][0].keys() <= edit_fields.keys()
    reply = dispatch("submit_job_verdict", {
        "task_id": task["task_id"], "lease_token": task["lease_token"], "verdict": verdict, "compact": compact,
    }, None)
    assert reply["task"]["status"] == "judged"
    if compact:
        assert reply["task"]["frontend_saved"]
    else:
        assert reply["task"]["verdict"]["level"] == "UNCERTAIN"
    assert dispatch("get_job_task_receipt", {"task_id": task["task_id"], "run_id": run_id}, None)["task"]["frontend_saved"]
    saved = job_store.get(tmp_path, task["job_id"])
    assert saved["match_level"] == "UNCERTAIN" and saved["decision"] == "REVIEW"
    for key, value in verdict.items():
        if key != "fit_level":
            assert saved[key] == value, key


def test_optional_sections_remain_optional(workflow, tmp_path):
    dispatch, run_id = workflow
    task = dispatch("claim_job_task", {"worker_id": "minimal", "run_id": run_id}, None)["task"]
    verdict = {key: value for key, value in full_verdict().items() if key in {
        "fit_level", "reason", "evidence", "entry_requirements", "salary_and_conditions",
    }}
    result = dispatch("submit_job_verdict", {
        "task_id": task["task_id"], "lease_token": task["lease_token"], "verdict": verdict,
    }, None)
    assert result["task"]["status"] == "judged"
    saved = job_store.get(tmp_path, task["job_id"])
    assert all(key not in saved for key in ("employment", "application_rules", "company_review", "resume_optimization"))


def test_summary_references_use_high_reference_ids_and_keep_array_shape(workflow, tmp_path):
    dispatch, run_id = workflow
    for index in range(2):
        task = dispatch("claim_job_task", {"worker_id": "summary-test", "run_id": run_id}, None)["task"]
        verdict = full_verdict()
        if index:
            verdict.pop("career_reference")
        dispatch("submit_job_verdict", {"task_id": task["task_id"], "lease_token": task["lease_token"], "verdict": verdict}, None)
    deliver_workflow.finish_run(tmp_path, run_id, "stopped", eligible=0, contacted=0)
    context = dispatch("get_delivery_summary_context", {"run_id": run_id}, None)["context"]
    assert context["summary_status"] == "awaiting_agent"
    assert context["high_reference_job_ids"] == ["reference"]
    direction = {"direction": "评测标准设计", "next_step": "完成一套可复核的评分标准", "job_ids": ["ordinary"]}
    with pytest.raises(ValueError, match="未标为高参考"):
        dispatch("submit_delivery_summary", {"run_id": run_id, "summary": {
            "overview": "本轮有评测标准设计的成长需求", "career_directions": [direction],
        }}, None)
    edit = {"job_ids": ["reference"], "location": "课程项目", "basis": "原画像记录本人复核任务", "suggestion": "补写实际复核内容",
            "draft": "按既定规则复核文本样本并记录差错。", "pending_checks": []}
    reply = dispatch("submit_delivery_summary", {"run_id": run_id, "summary": {
        "overview": "复核有基础，独立设计任务需补证据", "career_directions": [{**direction, "job_ids": ["reference"]}],
        "resume_optimization": [edit],
    }}, None)["report"]
    assert reply["summary_status"] == "ready"
    assert reply["summary"]["career_directions"][0]["jobs"][0]["job_id"] == "reference"
    assert isinstance(reply["summary"]["resume_optimization"], list)
    assert reply["summary"]["resume_optimization"][0]["draft"] == edit["draft"]
    assert deliver_workflow.get_latest_summary(tmp_path) == reply


def test_frontend_keeps_confirmed_labels_and_hides_empty_fields():
    node = shutil.which("node")
    if node is None:
        pytest.skip("未安装 Node.js，跳过实际前端渲染检查")
    job = {**full_verdict(), "job_id": "reference", "match_level": "UNCERTAIN"}
    script = """
const fs = require('fs'); const vm = require('vm');
const sandbox = {window: {}, URL};
vm.runInNewContext(fs.readFileSync(process.argv[1], 'utf8'), sandbox);
const job = JSON.parse(fs.readFileSync(0, 'utf8'));
process.stdout.write(sandbox.window.renderJobDetailSections(job, false));
"""
    result = subprocess.run([node, "-e", script, str(PROJECT / "web" / "dist" / "job-details.js")],
                            input=json.dumps(job), encoding="utf-8", capture_output=True, check=True, timeout=10)
    html = result.stdout
    for label in ("判定理由", "判定证据", "入场条件", "人工确认事项", "正式申请建议", "招聘渠道", "合同签约方",
                  "用工关系", "判断依据", "核实状态", "申请规则", "适用范围", "优先调整原因", "修改位置", "改写示例"):
        assert label in html, label
    for value in ("岗位胜任理由", "<dt>contract_employer</dt>", "<dt>recruitment_channel</dt>", "<dt>edits</dt>",
                  "<dt>下次可申请日期</dt>", "<dt>触发动作</dt>"):
        assert value not in html, value
