"""唯一每次目标的配置迁移、启动参数和轮次快照。"""

from __future__ import annotations

import base64
import json
import sys
import tempfile
import unittest
from contextlib import ExitStack
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

PROJECT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(PROJECT / "src"), str(PROJECT / "tools")]

from resume_assistant import deliver_config as dc, deliver_workflow, web_bridge
from resume_assistant.job_search_analysis import AnalysisStore


class RunGoalConfigTests(unittest.TestCase):
    def setUp(self):
        parent = Path(__file__).resolve().parent
        temporary = tempfile.TemporaryDirectory(prefix="run-goal-", dir=parent)
        self.root = Path(temporary.name).resolve()
        if not self.root.is_relative_to(parent):
            raise RuntimeError("测试目录必须在 tests 内")
        self.addCleanup(temporary.cleanup)

    def test_old_visible_one_replaces_stale_five_and_saves_as_one_field(self):
        path = dc.config_path(self.root)
        path.parent.mkdir(parents=True)
        path.write_text(json.dumps({"batch_limit": 5, "per_run_send_limit": 1}), encoding="utf-8")
        self.assertEqual(dc.load(self.root)["batch_limit"], 1)
        saved = dc.save(self.root, {"batch_limit": 5})
        self.assertEqual(saved["batch_limit"], 5)
        self.assertNotIn("per_run_send_limit", saved)
        self.assertNotIn("daily_apply_limit", saved)
        self.assertEqual(dc.load(self.root)["batch_limit"], 5)

    def test_limits_zero_legacy_and_partial_updates(self):
        self.assertEqual(dc.load(self.root)["batch_limit"], 5)
        self.assertEqual(dc.normalize({"batch_limit": 7, "per_run_send_limit": 0})["batch_limit"], 7)
        self.assertEqual(dc.normalize({"batch_limit": 7, "daily_apply_limit": 20})["batch_limit"], 7)
        self.assertEqual(dc.save(self.root, {"per_run_send_limit": 1})["batch_limit"], 1)
        self.assertEqual(dc.save(self.root, {"city": "北京"})["batch_limit"], 1)
        for value, expected in ((1, 1), (25, 25), (50, 50), (999, 50), (-5, 1), ("", 5)):
            with self.subTest(value=value):
                self.assertEqual(dc.save(self.root, {"batch_limit": value})["batch_limit"], expected)

    def test_start_passes_same_goal_and_total_seventy_without_second_quota(self):
        for target in (1, 5, 25, 50):
            with self.subTest(target=target), ExitStack() as stack:
                dc.save(self.root, {"batch_limit": target})
                stack.enter_context(patch.multiple(web_bridge, ROOT=self.root, _DELIVER_PROC=None,
                                                  DELIVER_STOP_PATH=self.root / "stop.flag"))
                stack.enter_context(patch.object(web_bridge, "log_event"))
                stack.enter_context(patch.object(web_bridge, "_deliver_state", return_value={}))
                process = stack.enter_context(patch.object(web_bridge.subprocess, "Popen", return_value=SimpleNamespace(pid=42)))
                response = web_bridge._launch_deliver({"auto_send_levels": ["PERFECT"]})
                self.assertTrue(response["ok"])
                self.assertEqual(response["eligible_target"], target)
                command = process.call_args.args[0]
                self.assertEqual(command[command.index("--eligible-target") + 1], str(target))
                self.assertEqual(command[command.index("--limit") + 1], "70")

    def test_goal_override_and_selected_progress_are_frozen_for_summary(self):
        prompts = self.root / "prompts"
        (prompts / "knowledge").mkdir(parents=True)
        for name in ("ai_screening_v3.md", "job_screening_rules.md", "knowledge/company_review.md", "knowledge/jd_review.md"):
            (prompts / name).write_text("Fixture rules", encoding="utf-8")
        store = AnalysisStore(self.root)
        analysis_id = store.start("resume.txt", base64.b64encode(b"fixture").decode(), {})["analysis_id"]
        task = store.claim("fixture-worker")
        store.submit(analysis_id, task["lease_token"], {
            "stage": "简历分析", "status": "等待用户确认", "resume_analysis": {"experience": ["按规范检查内容样本"]},
            "directions": [{"direction": "内容评测", "source": "AI 推荐", "basis": "已记录的经历与示例招聘来源中的内容评测职责相符。"}],
            "search_terms": ["内容评测员"], "keywords": [],
            "sources": [{"url": "https://example.test/job"}],
        })
        store.confirm(analysis_id, {"directions": ["内容评测"], "keywords": [], "batch_limit": 5})
        run = deliver_workflow.create_run(self.root, analysis_id, mode="delivery", summary_target=1,
                                           auto_send_levels=["PERFECT"])
        self.assertEqual(run["context"]["config"]["batch_limit"], 1)
        self.assertEqual(run["context"]["summary_target"], 1)
        (self.root / "data" / "deliver_run.json").write_text(json.dumps({
            "run_id": run["run_id"], "done": 7, "unverified": 0,
            "target_mode": "sending", "target_levels": ["PERFECT"],
        }), encoding="utf-8")
        deliver_workflow.finish_run(self.root, run["run_id"], "finished", eligible=6, contacted=1)
        summary = deliver_workflow.get_summary_context(self.root, run["run_id"])
        self.assertEqual(summary["counts"]["target"], 1)
        self.assertEqual(summary["counts"]["target_progress"], 1)
        self.assertEqual(summary["counts"]["judged"], 7)
        self.assertEqual(summary["target_levels"], ["PERFECT"])


if __name__ == "__main__":
    unittest.main()
