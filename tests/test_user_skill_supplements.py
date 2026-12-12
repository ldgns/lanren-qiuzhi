"""用户补充关键词的来源、确认快照与收尾建议上下文回归。"""

from __future__ import annotations

import base64
import sqlite3
import tempfile
import unittest
from contextlib import closing
from pathlib import Path
from unittest.mock import patch

from resume_assistant import deliver_workflow
from resume_assistant.job_search_analysis import AnalysisStore


class UserSkillSupplementsTests(unittest.TestCase):
    def setUp(self):
        test_dir = Path(__file__).resolve().parent
        temporary = tempfile.TemporaryDirectory(prefix="user-skills-", dir=test_dir)
        self.root = Path(temporary.name).resolve()
        if not self.root.is_relative_to(test_dir):
            raise RuntimeError("测试临时目录必须位于 tests 内。")
        self.addCleanup(temporary.cleanup)
        prompts = self.root / "prompts"
        (prompts / "knowledge").mkdir(parents=True)
        for name in ("ai_screening_v3.md", "job_screening_rules.md",
                     "knowledge/company_review.md", "knowledge/jd_review.md"):
            (prompts / name).write_text("Fixture rules", encoding="utf-8")
        self.store = AnalysisStore(self.root)
        self.analysis_id = self.store.start(
            "resume.txt", base64.b64encode(b"fixture resume").decode(), {},
        )["analysis_id"]
        task = self.store.claim("fixture-worker")
        self.profile = {"skills": ["Python"], "experience": ["按规则复核内容"]}
        self.store.submit(self.analysis_id, task["lease_token"], {
            "stage": "简历分析", "status": "等待用户确认", "resume_analysis": self.profile,
            "directions": [{"direction": "大模型评测", "source": "AI 推荐", "basis": "已记录的经历与示例招聘来源中的大模型评测职责相符。"}],
            "search_terms": ["模型评测"], "keywords": ["Python", "Rubric"],
            "sources": [{"url": "https://example.test/jobs"}],
        })

    def confirm(self, keywords):
        saved = self.store.confirm(self.analysis_id, {
            "directions": ["大模型评测", "标注质检"], "keywords": keywords, "combined_query": "",
        })
        if saved["status"] == "review_pending":
            task = self.store.claim("fixture-worker", self.analysis_id)
            saved = self.store.submit_direction_review(self.analysis_id, task["lease_token"], [])
        return saved

    def queue_review(self):
        draft = {"directions": ["标注质检"], "search_terms": ["训练数据质检"],
                 "keywords": ["Python", "SQL"], "city": "成都"}
        pending = self.store.confirm(self.analysis_id, draft)
        self.assertEqual(pending["status"], "review_pending")
        self.assertEqual(self.store.confirm(self.analysis_id, draft)["review_id"], pending["review_id"])
        self.assertIsNone(self.store.claim("different-resume", "wrong-id"))
        task = self.store.claim("reviewer", self.analysis_id)
        self.assertEqual(task["task_kind"], "direction_review")
        self.assertEqual(task["added_skills"], ["SQL"])
        self.assertEqual(task["resume_analysis"], self.profile)
        self.assertNotIn("resume_text", task)
        self.assertIsNone(self.store.claim("second-reviewer"))
        return draft, task["lease_token"]

    def test_proposals_require_second_save_and_only_selected_terms_are_used(self):
        draft, token = self.queue_review()
        suggestions = [
            {"direction": "数据质量分析", "search_terms": ["数据质量分析师"], "reason": "质量复核经验结合 SQL"},
            {"direction": "质量运营", "search_terms": ["质量运营专员"], "reason": "复核流程可迁移"},
        ]
        ready = self.store.submit_direction_review(self.analysis_id, token, suggestions)
        self.assertEqual(ready["status"], "review_ready")
        with self.assertRaises(ValueError):
            deliver_workflow.create_run(self.root, self.analysis_id, mode="delivery")
        with self.assertRaises(ValueError):
            self.store.confirm(self.analysis_id, draft)
        saved = self.store.confirm(self.analysis_id, {
            **draft, "review_id": ready["review_id"], "selected_directions": ["数据质量分析"],
        })
        self.assertEqual(saved["status"], "confirmed")
        context = deliver_workflow.create_run(self.root, self.analysis_id, mode="delivery")["context"]
        self.assertEqual(context["config"]["search_terms"], ["训练数据质检", "数据质量分析师"])
        self.assertEqual(context["config"]["directions"], ["标注质检", "数据质量分析"])
        self.assertEqual(context["user_added_keywords"], ["SQL"])
        research = context["direction_research"]
        self.assertEqual(research["basis"], [suggestions[0]])
        self.assertEqual(research["sources"], [{"url": "https://example.test/jobs"}])

    def test_existing_or_removed_suggestions_auto_confirm_and_cannot_restore_terms(self):
        draft, token = self.queue_review()
        saved = self.store.submit_direction_review(self.analysis_id, token, [
            {"direction": "大模型评测", "search_terms": ["新评测词"], "reason": "删除的方向"},
            {"direction": "其他方向", "search_terms": ["模型评测", "训练数据质检"], "reason": "旧搜索范围"},
        ])
        self.assertEqual(saved["status"], "confirmed")
        self.assertEqual(saved["config"]["search_terms"], draft["search_terms"])
        self.assertEqual(saved["config"]["keywords"], draft["keywords"])
        self.assertIsNone(self.store.claim("reviewer"))

    def test_new_skill_direction_requires_replacing_a_term_when_five_are_already_selected(self):
        draft, token = self.queue_review()
        old_terms = [f"已选词{i}" for i in range(5)]
        ready = self.store.submit_direction_review(self.analysis_id, token, [{
            "direction": "数据质量分析", "search_terms": ["数据质量分析师"], "reason": "已有质量复核结合新增SQL",
        }])
        selected = {**draft, "search_terms": old_terms, "review_id": ready["review_id"],
                    "selected_directions": ["数据质量分析"]}
        with self.assertRaisesRegex(ValueError, "最多保留 5 个方向和 5 个搜索词"):
            self.store.confirm(self.analysis_id, selected)
        self.assertEqual(self.store.get(self.analysis_id)["status"], "review_ready")
        saved = self.store.confirm(self.analysis_id, {**selected, "search_terms": old_terms[:4]})
        self.assertEqual(saved["status"], "confirmed")
        self.assertEqual(saved["config"]["search_terms"], old_terms[:4] + ["数据质量分析师"])
        self.assertIn("SQL", saved["config"]["keywords"])

    def test_failed_review_retries_without_losing_original_profile(self):
        draft, token = self.queue_review()
        failed = self.store.fail(self.analysis_id, token, "网络暂时不可用")
        self.assertEqual(failed["status"], "review_failed")
        self.assertEqual(failed["result"]["resume_analysis"], self.profile)
        retry = self.store.confirm(self.analysis_id, {**draft, "review_id": failed["review_id"]})
        self.assertEqual(retry["status"], "review_pending")
        fresh = self.store.claim("retry")
        with self.assertRaises(ValueError):
            self.store.submit_direction_review(self.analysis_id, token, [])
        self.assertEqual(self.store.submit_direction_review(self.analysis_id, fresh["lease_token"], [])["status"],
                         "confirmed")

    def test_declined_direction_stays_excluded_on_later_skill_edits(self):
        draft, token = self.queue_review()
        offer = {"direction": "数据质量分析", "search_terms": ["数据质量分析师"], "reason": "复核结合 SQL"}
        ready = self.store.submit_direction_review(self.analysis_id, token, [offer])
        saved = self.store.confirm(self.analysis_id, {
            **draft, "review_id": ready["review_id"], "selected_directions": [],
        })
        self.assertEqual(saved["config"]["directions"], draft["directions"])
        pending = self.store.confirm(self.analysis_id, {
            **draft, "review_id": saved["review_id"], "keywords": ["Python", "SQL", "统计分析"],
        })
        self.assertEqual(pending["direction_review"]["added"], ["统计分析"])
        fresh = self.store.claim("reviewer")
        self.assertIn(offer["direction"], fresh["excluded"]["directions"])
        self.assertEqual(self.store.submit_direction_review(self.analysis_id, fresh["lease_token"], [offer])["status"],
                         "confirmed")

    def test_expired_lease_and_replaced_resume_discard_old_review(self):
        _, token = self.queue_review()
        with closing(sqlite3.connect(self.store.path)) as db, db:
            db.execute("UPDATE resume_analysis SET lease_until=0")
        self.assertEqual(self.store.get(self.analysis_id)["status"], "review_pending")
        fresh = self.store.claim("replacement", self.analysis_id)
        with self.assertRaises(ValueError):
            self.store.submit_direction_review(self.analysis_id, token, [])
        new_resume = self.store.start("another.txt", base64.b64encode(b"different resume").decode(), {})
        self.assertIsNone(self.store.claim("old-worker", self.analysis_id))
        with self.assertRaises(KeyError):
            self.store.submit_direction_review(self.analysis_id, fresh["lease_token"], [])
        self.assertIsNone(self.store.get(new_resume["analysis_id"])["direction_review"])

    def test_long_direction_review_can_renew_and_finish_without_reupload(self):
        draft, token = self.queue_review()
        with closing(sqlite3.connect(self.store.path)) as db, db:
            db.execute("UPDATE resume_analysis SET lease_until=0 WHERE analysis_id=?", (self.analysis_id,))
        renewed = self.store.renew(self.analysis_id, token)
        self.assertEqual(renewed["status"], "review_processing")
        self.assertEqual(renewed["lease_seconds"], 1800)
        with closing(sqlite3.connect(self.store.path)) as db, db:
            db.execute("UPDATE resume_analysis SET lease_until=0 WHERE analysis_id=?", (self.analysis_id,))
        saved = self.store.submit_direction_review(self.analysis_id, token, [])
        self.assertEqual(saved["status"], "confirmed")
        self.assertEqual(saved["config"]["search_terms"], draft["search_terms"])

    def test_legacy_launch_cannot_skip_review_even_without_analysis_id(self):
        from resume_assistant import web_bridge

        self.queue_review()
        with (patch.object(web_bridge, "ROOT", self.root),
              patch.object(web_bridge, "_deliver_state", return_value={"running": False}),
              patch.object(web_bridge.subprocess, "Popen") as start):
            self.assertFalse(web_bridge._launch_deliver({})["ok"])
            start.assert_not_called()

    def test_database_from_before_skill_review_preserves_confirmed_config(self):
        saved = self.confirm(["Python"])
        with closing(sqlite3.connect(self.store.path)) as db, db:
            db.execute("ALTER TABLE resume_analysis DROP COLUMN direction_review")
        migrated = AnalysisStore(self.root)
        self.assertEqual(migrated.get(self.analysis_id)["config"], saved["config"])
        draft, token = self.queue_review()
        self.assertEqual(migrated.submit_direction_review(self.analysis_id, token, [])["config"]["keywords"],
                         draft["keywords"])

    def test_added_keywords_keep_user_source_without_rewriting_resume(self):
        self.confirm(["python", "Rubric", "SQL", "意图识别"])
        profile = self.store.get_confirmed_profile(self.analysis_id)
        self.assertEqual(profile["user_added_keywords"], ["SQL", "意图识别"])
        self.assertEqual(profile["resume_analysis"], self.profile)
        self.assertEqual(self.store.get(self.analysis_id)["result"]["keywords"], ["Python", "Rubric"])

    def test_reconfirmed_skills_reach_next_run_and_summary_without_mutating_active_run(self):
        self.confirm(["Python", "SQL"])
        first = deliver_workflow.create_run(self.root, self.analysis_id, mode="delivery")
        first_context = first["context"]
        self.assertEqual(first_context["user_added_keywords"], ["SQL"])
        self.assertEqual(first_context["config"]["keywords"], ["Python", "SQL"])

        self.confirm(["Python", "意图识别"])
        frozen = deliver_workflow.get_run(self.root, first["run_id"])["context"]
        self.assertEqual(frozen["user_added_keywords"], ["SQL"])
        self.assertEqual(frozen["config"]["keywords"], ["Python", "SQL"])
        deliver_workflow.finish_run(self.root, first["run_id"], "finished")
        summary = deliver_workflow.get_summary_context(self.root, first["run_id"])
        self.assertEqual(summary["user_added_keywords"], ["SQL"])
        self.assertEqual(summary["keywords"], ["Python", "SQL"])
        self.assertEqual(summary["resume_analysis"], self.profile)

        second = deliver_workflow.create_run(self.root, self.analysis_id, mode="delivery")
        self.assertEqual(second["context"]["user_added_keywords"], ["意图识别"])
        self.assertEqual(second["context"]["config"]["keywords"], ["Python", "意图识别"])
        self.assertNotEqual(second["context"]["decision_version"], first_context["decision_version"])

    def test_removed_suggestions_and_case_changes_are_not_new_skills(self):
        self.confirm(["PYTHON"])
        self.assertEqual(self.store.get_confirmed_profile(self.analysis_id)["user_added_keywords"], [])
        self.confirm([])
        self.assertEqual(self.store.get_confirmed_profile(self.analysis_id)["user_added_keywords"], [])


if __name__ == "__main__":
    unittest.main()
