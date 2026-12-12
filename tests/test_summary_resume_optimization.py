"""简历补写的轮次关联、草稿边界和持久化回归，可用标准库 unittest 运行。"""

from __future__ import annotations

import base64
import json
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from contextlib import closing
from pathlib import Path

from resume_assistant import deliver_workflow, job_tasks
from resume_assistant.job_search_analysis import AnalysisStore


class SummaryResumeOptimizationTests(unittest.TestCase):
    def setUp(self):
        test_dir = Path(__file__).resolve().parent
        temporary = tempfile.TemporaryDirectory(prefix="resume-summary-", dir=test_dir)
        if not Path(temporary.name).resolve().is_relative_to(test_dir):
            raise RuntimeError("测试临时目录必须位于 tests 内。")
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        prompts = self.root / "prompts"
        (prompts / "knowledge").mkdir(parents=True)
        for name in ("ai_screening_v3.md", "job_screening_rules.md",
                     "knowledge/company_review.md", "knowledge/jd_review.md"):
            (prompts / name).write_text("# Fixture rules", encoding="utf-8")
        self.store = AnalysisStore(self.root)
        self.analysis_id = self.store.start("resume.txt", base64.b64encode(b"fixture").decode(), {})["analysis_id"]
        task = self.store.claim("fixture-worker")
        self.profile = {"skills": ["质检"], "experience": ["按规则复核内容并归因错例"]}
        self.store.submit(self.analysis_id, task["lease_token"], {
            "stage": "简历分析", "status": "等待用户确认", "resume_analysis": self.profile,
            "directions": [{"direction": "质检", "source": "AI 推荐", "basis": "已记录的经历与示例招聘来源中的质检职责相符。"}],
            "search_terms": ["质检"], "keywords": [], "sources": [{"url": "https://example.test/source"}],
        })
        self.store.confirm(self.analysis_id, {"directions": ["质检"], "keywords": []})
        self.run_id = deliver_workflow.create_run(self.root, self.analysis_id, mode="delivery")["run_id"]
        self._judge(self.run_id, "job-1", "内容质检")
        self._judge(self.run_id, "job-2", "评测复核")
        self.long_job_id = "j" * 300
        self._judge(self.run_id, self.long_job_id, "长标识岗位")
        job_tasks.create(self.root, {"run_id": self.run_id, "job_id": "waiting-job", "title": "未判岗位"})
        deliver_workflow.finish_run(self.root, self.run_id, "finished", eligible=3, contacted=0)

    def _judge(self, run_id, job_id, title):
        job_tasks.create(self.root, {
            "run_id": run_id, "job_id": job_id, "title": title, "company": "真实岗位公司",
            "job_url": "https://example.test/" + job_id, "jd_text": "按规则复核内容并反馈错例",
        })
        task = job_tasks.claim(self.root, "fixture-worker", run_id=run_id)
        job_tasks.submit(self.root, task["task_id"], task["lease_token"], {
            "level": "COMPREHENSIVE", "reason": "有规则复核经历",
            "evidence": ["内容复核 → 直接做过 → 简历工作经历"],
            "entry_requirements": {"summary": "相关经验", "pending_checks": []},
            "resume_optimization": {"edits": [{"location": "工作经历", "suggestion": "补充真实复核动作"}]},
        })

    def _item(self, **changes):
        return {
            "job_ids": ["job-1", "job-2"], "location": "工作经历·内容质检",
            "basis": "简历明确记载按规则复核内容并归因错例",
            "suggestion": "对应两个岗位的复核与反馈职责，突出实际复核动作",
            "draft": "依据质量规则复核内容，归纳错例并反馈规则疑点。", "pending_checks": [],
            **changes,
        }

    def test_freezes_evidence_and_saves_multiple_real_job_references(self):
        context = deliver_workflow.get_summary_context(self.root, self.run_id)
        self.assertEqual(context["resume_analysis"], self.profile)
        self.assertEqual(context["jobs"][0]["verdict"]["entry_requirements"]["summary"], "相关经验")
        self.assertIn("resume_optimization", context["jobs"][0]["verdict"])
        item = self._item(jobs=[{"job_id": "fake", "company": "模型编造公司"}])
        saved = deliver_workflow.submit_summary(self.root, self.run_id, {
            "overview": "本轮找到可推进的复核岗位", "resume_optimization": [item],
        })
        [actual] = saved["summary"]["resume_optimization"]
        self.assertEqual(actual["job_ids"], ["job-1", "job-2"])
        self.assertEqual([job["title"] for job in actual["jobs"]], ["内容质检", "评测复核"])
        self.assertTrue(all(job["company"] == "真实岗位公司" for job in actual["jobs"]))
        self.assertEqual(actual["draft"], item["draft"])
        self.assertEqual(deliver_workflow.get_latest_summary(self.root), saved)
        self.assertEqual(deliver_workflow.get_summary_context(self.root, self.run_id)["summary"], saved["summary"])

    def test_rejects_external_unjudged_duplicate_and_overlong_references(self):
        other_run = deliver_workflow.create_run(self.root, self.analysis_id, mode="review")["run_id"]
        self._judge(other_run, "external-job", "其他轮次岗位")
        deliver_workflow.finish_run(self.root, other_run, "finished")
        invalid_ids = [[], ["external-job"], ["waiting-job"], ["job-1", "job-1"],
                       ["job-1"] * 6, [self.long_job_id + "x"]]
        for job_ids in invalid_ids:
            with self.subTest(job_ids=job_ids), self.assertRaises(ValueError):
                deliver_workflow.submit_summary(self.root, self.run_id, {
                    "overview": "引用必须属于本轮", "resume_optimization": [self._item(job_ids=job_ids)],
                })
        with self.assertRaises(ValueError):
            deliver_workflow.submit_summary(self.root, self.run_id, {
                "overview": "冲刺岗位也不能截断标识", "stretch_jobs": [{
                    "job_id": self.long_job_id + "x", "reason": "职责对口", "gap": "需练习", "next_step": "补案例",
                }],
            })
        self.assertEqual(deliver_workflow.get_summary_context(self.root, self.run_id)["summary_status"], "awaiting_agent")

    def test_draft_requires_evidence_and_resolved_facts(self):
        cases = [self._item(basis=" "), self._item(pending_checks=["是否实际带教过新人"]),
                 self._item(draft=["错误类型"]), self._item(pending_checks=["待问"] * 6)]
        for item in cases:
            with self.subTest(item=item), self.assertRaises(ValueError):
                deliver_workflow.submit_summary(self.root, self.run_id, {
                    "overview": "不能将待确认事实写成经历", "resume_optimization": [item],
                })
        saved = deliver_workflow.submit_summary(self.root, self.run_id, {
            "overview": "需要补充真实案例", "resume_optimization": [self._item(
                basis="", draft=None, pending_checks=["请补充是否实际参与新人带教及个人责任"],
            )],
        })
        [item] = saved["summary"]["resume_optimization"]
        self.assertEqual(item["draft"], "")
        self.assertEqual(item["pending_checks"], ["请补充是否实际参与新人带教及个人责任"])

    def test_learning_suggestions_link_real_jobs_and_persist(self):
        suggestion = {
            "skill": "检查规则前后是否一致",
            "action": "可选拓展：已有规则复核基础；考虑关联岗位时，练习记录冲突及修正依据，形成一份核验表。",
            "job_ids": ["job-1", "job-2"],
            "jobs": [{"job_id": "fake", "title": "模型自行补全的岗位"}],
        }
        saved = deliver_workflow.submit_summary(self.root, self.run_id, {
            "overview": "按关联岗位给可选补强建议", "skills": [suggestion],
        })
        [actual] = saved["summary"]["skills"]
        self.assertEqual(actual["job_ids"], ["job-1", "job-2"])
        self.assertEqual([job["title"] for job in actual["jobs"]], ["内容质检", "评测复核"])
        self.assertEqual(actual["action"], suggestion["action"])
        self.assertEqual(deliver_workflow.get_summary_context(self.root, self.run_id)["summary"]["skills"], [actual])

    def test_learning_suggestions_reject_unjudged_unknown_duplicate_and_invalid_refs(self):
        for refs in (None, [], "job-1", ["waiting-job"], ["external-job"], ["job-1", "job-1"],
                     ["job-1"] * 6, [self.long_job_id + "x"]):
            with self.subTest(refs=refs), self.assertRaises(ValueError):
                deliver_workflow.submit_summary(self.root, self.run_id, {
                    "overview": "建议必须有关联证据", "skills": [{
                        "skill": "规则核验", "action": "先核对岗位依据再给练习。", "job_ids": refs,
                    }],
                })
        self.assertEqual(deliver_workflow.get_summary_context(self.root, self.run_id)["summary_status"], "awaiting_agent")

    def test_learning_suggestions_without_references_still_save(self):
        legacy = {"skill": "工具使用", "action": "考虑相邻发展方向时练习筛选和汇总样本。"}
        saved = deliver_workflow.submit_summary(self.root, self.run_id, {
            "overview": "旧版学习建议仍可保存", "skills": [legacy],
        })
        self.assertEqual(saved["summary"]["skills"], [legacy])

    def test_career_learning_has_no_fixed_count_and_does_not_require_job_links(self):
        suggestions = [{"skill": name, "action": "职业发展参考：结合已有评测基础练习实际任务，形成可展示的结果。"}
                       for name in ("SQL 查询与汇总", "Python 数据整理", "评测集设计", "错例分析",
                                    "自动化质检", "Agent 工作流", "实验结果分析", "技术文档表达")]
        saved = deliver_workflow.submit_summary(self.root, self.run_id, {
            "overview": "综合近期求职与长期发展给建议，不限条数、不逐项绑定岗位。", "skills": suggestions,
        })
        self.assertEqual(saved["summary"]["skills"], suggestions)
        self.assertEqual(deliver_workflow.get_latest_summary(self.root)["summary"]["skills"], suggestions)

        sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "tools"))
        from mcp_server import job_deliver_tools
        tool = next(tool for tool in job_deliver_tools() if tool["name"] == "submit_delivery_summary")
        fields = tool["inputSchema"]["properties"]["summary"]["properties"]
        self.assertNotIn("maxItems", fields["skills"])
        self.assertNotIn("job_ids", fields["skills"]["items"]["required"])
        self.assertEqual(fields["strengths"]["maxItems"], 5)
        self.assertEqual(fields["resume_optimization"]["maxItems"], 3)

    def test_resume_weaknesses_keep_evidence_impact_and_fix_separate_from_run_issues(self):
        sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "tools"))
        from mcp_server import job_deliver_tools, make_job_deliver_dispatch

        fields = next(tool for tool in job_deliver_tools() if tool["name"] == "submit_delivery_summary")["inputSchema"]["properties"]["summary"]["properties"]
        self.assertNotIn("maxItems", fields["resume_weaknesses"])
        weaknesses = [{"issue": name, "basis": "简历列出了任务，但未说明本人交付和结果。",
                       "impact": "招聘方难以核对目标岗位的职责证据。", "suggestion": "补充一个真实任务、本人动作及验收结果。"}
                      for name in ("定位", "成果", "技术层次", "责任", "作品", "时间线", "指标口径")]
        self.assertEqual(set(weaknesses[0]), set(fields["resume_weaknesses"]["items"]["required"]))
        summary = {"overview": "把简历诊断和修改放在一起", "strengths": ["按规则复核有实际证据"],
                   "resume_weaknesses": weaknesses, "issues": ["样本中的固定工资需向招聘方确认"],
                   "resume_optimization": [self._item()]}
        saved = make_job_deliver_dispatch(self.root)("submit_delivery_summary", {
            "run_id": self.run_id, "summary": summary,
        }, None)["report"]
        for key in ("strengths", "resume_weaknesses", "issues"):
            self.assertEqual(saved["summary"][key], summary[key])
        self.assertEqual(deliver_workflow.get_latest_summary(self.root), saved)
        self.assertEqual(saved["summary"]["resume_optimization"][0]["draft"], self._item()["draft"])

    def test_resume_weaknesses_require_an_explained_problem_and_action(self):
        item = {"issue": "成果口径不明", "basis": "只有准确率，未说明样本。",
                "impact": "难以核实成果。", "suggestion": "补充实际样本和周期。"}
        for value in (None, "成果口径不明", ["成果口径不明"], [{**item, "basis": " "}],
                      [{key: value for key, value in item.items() if key != "suggestion"}]):
            with self.subTest(value=value), self.assertRaises(ValueError):
                deliver_workflow.submit_summary(self.root, self.run_id, {
                    "overview": "校验诊断依据", "resume_weaknesses": value,
                })
        self.assertEqual(deliver_workflow.get_summary_context(self.root, self.run_id)["summary_status"], "awaiting_agent")

    def test_resume_draft_links_only_to_issues_in_the_same_summary(self):
        weakness = {"issue": "成果表达", "basis": "原文仅有任务概述", "impact": "缺少交付证据",
                    "suggestion": "补充实际复核内容"}
        for refs in (None, "成果表达", ["其他总结的问题"], ["成果表达", "成果表达"], [2]):
            with self.subTest(refs=refs), self.assertRaises(ValueError):
                deliver_workflow.submit_summary(self.root, self.run_id, {
                    "overview": "问题与文案就地对应", "resume_weaknesses": [weakness],
                    "resume_optimization": [self._item(related_issues=refs)],
                })
        saved = deliver_workflow.submit_summary(self.root, self.run_id, {
            "overview": "问题与文案就地对应", "resume_weaknesses": [weakness],
            "resume_optimization": [self._item(related_issues=["成果表达"])],
        })
        self.assertEqual(saved["summary"]["resume_optimization"][0]["related_issues"], ["成果表达"])
        self.assertEqual(deliver_workflow.get_latest_summary(self.root), saved)

    def test_frontend_groups_resume_diagnosis_and_drafts_without_duplicating_run_issues(self):
        node = shutil.which("node")
        if node is None:
            self.skipTest("未安装 Node.js，跳过前端运行测试")
        script = r"""
const fs = require('fs'); const vm = require('vm');
const source = fs.readFileSync(process.argv[1], 'utf8');
const scope = {summaryBody: null, URL, escapeText: text => String(text).replace(/[&<>\"']/g, value => ({'&':'&amp;', '<':'&lt;', '>':'&gt;', '\"':'&quot;', "'":'&#39;'}[value]))};
vm.runInNewContext(source.slice(source.indexOf('    function summaryText('), source.indexOf('    function previousSummarySection(')), scope);
const summaries = JSON.parse(fs.readFileSync(0, 'utf8'));
process.stdout.write(JSON.stringify(summaries.map(summary => scope.summaryAnalysis(summary))));
"""
        current = {"overview": "实际评估结果", "strengths": ["复核有依据"],
                   "resume_weaknesses": [{"issue": "成果表达", "basis": "<img src=x onerror=alert(1)>",
                                          "impact": "证据难核实", "suggestion": "补充真实验收结果"}],
                   "resume_optimization": [self._item()], "issues": ["固定工资待核实"]}
        legacy = {"overview": "旧版总结", "strengths": ["旧优势"], "issues": ["旧记录中混合的卡点"]}
        linked = {**current,
                  "resume_weaknesses": current["resume_weaknesses"] + [{"issue": "责任范围", "basis": "分工未说明",
                                                                        "impact": "本人责任不清", "suggestion": "保留真实分工"}],
                  "resume_optimization": [self._item(related_issues=["成果表达", "责任范围"]),
                                          self._item(location="技能栏", draft="已会但遗漏的工具用途") ]}
        pending = {**linked, "resume_optimization": [self._item(related_issues=["成果表达"],
                                                               draft="待确认时不能直接复制", pending_checks=["确认个人责任"])]}
        result = subprocess.run([node, "-e", script, str(Path(__file__).resolve().parents[1] / "web/dist/console.js")],
                                input=json.dumps([current, legacy, {"overview": "空建议"}, linked, pending]),
                                encoding="utf-8", capture_output=True, check=True, timeout=10)
        html, old_html, empty_html, linked_html, pending_html = json.loads(result.stdout)
        group, remainder = html.split('<section><h3>本轮卡点</h3>', 1)
        for text in ("简历诊断与修改建议", "简历优势", "简历劣势与改进", "成果表达", "证据难核实",
                     "补充真实验收结果", "简历补写建议", self._item()["draft"], "data-summary-copy"):
            self.assertIn(text, group)
        self.assertNotIn("固定工资待核实", group)
        self.assertIn("固定工资待核实", remainder)
        self.assertEqual(html.count(self._item()["draft"]), 1)
        self.assertNotIn('<img src=x', html)
        self.assertIn('&lt;img src=x', html)
        self.assertIn("旧优势", old_html)
        self.assertIn("旧记录中混合的卡点", old_html)
        self.assertNotIn("简历劣势与改进", old_html)
        self.assertNotIn("简历诊断与修改建议", empty_html)
        self.assertLess(linked_html.index(self._item()["draft"]), linked_html.index('<h5>责任范围</h5>'))
        self.assertEqual(linked_html.count(self._item()["draft"]), 1)
        self.assertIn("已会但遗漏的工具用途", linked_html)
        self.assertNotIn('<dt>依据</dt>', linked_html)
        self.assertNotIn('<dt>影响</dt>', linked_html)
        self.assertIn("确认个人责任", pending_html)
        self.assertNotIn("待确认时不能直接复制", pending_html)

    def test_old_summaries_and_optional_field_remain_compatible(self):
        with self.assertRaises(ValueError):
            deliver_workflow.submit_summary(self.root, self.run_id, {
                "overview": "最多三项", "resume_optimization": [self._item()] * 4,
            })
        saved = deliver_workflow.submit_summary(self.root, self.run_id, {"overview": "只提交旧版字段"})
        self.assertEqual(saved["summary"]["resume_optimization"], [])
        # 已落库的旧版总结不要求迁移，也不应因缺少新字段而无法读取。
        legacy = {"overview": "旧版总结", "strengths": ["复核经验"]}
        with closing(sqlite3.connect(job_tasks.db_path(self.root))) as db, db:
            db.execute("UPDATE deliver_runs SET summary_report=? WHERE run_id=?",
                       (json.dumps(legacy), self.run_id))
        self.assertEqual(deliver_workflow.get_latest_summary(self.root)["summary"], legacy)


if __name__ == "__main__":
    unittest.main()
