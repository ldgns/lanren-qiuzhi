"""发送类型的配置、轮次、启动与双平台执行回归；全程只用隔离数据和假页面。"""

from __future__ import annotations

import base64
import json
import sys
import tempfile
import unittest
from contextlib import ExitStack
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

PROJECT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(PROJECT / "src"))
sys.path.insert(0, str(PROJECT / "tools"))

from resume_assistant import deliver_config as dc, deliver_workflow, job_store, web_bridge
from resume_assistant.job_search_analysis import AnalysisStore
import deliver_run


class AutoSendLevelsTests(unittest.TestCase):
    def setUp(self):
        test_dir = Path(__file__).resolve().parent
        temporary = tempfile.TemporaryDirectory(prefix="send-levels-", dir=test_dir)
        self.root = Path(temporary.name).resolve()
        if not self.root.is_relative_to(test_dir):
            raise RuntimeError("临时测试目录必须位于 tests 内。")
        self.addCleanup(temporary.cleanup)

    def test_saved_options_are_authoritative_and_invalid_files_fail_closed(self):
        self.assertIsNone(dc.load(self.root)["auto_send_levels"])
        saved = dc.save(self.root, {"auto_send_levels": ["COMPREHENSIVE", "PERFECT", "PERFECT"]})
        self.assertEqual(saved["auto_send_levels"], ["PERFECT", "COMPREHENSIVE"])
        self.assertEqual(dc.save(self.root, {"city": "北京"})["auto_send_levels"], saved["auto_send_levels"])
        dc.save(self.root, {"auto_send_levels": []})
        self.assertEqual(dc.load(self.root)["auto_send_levels"], [])
        for invalid in ("PERFECT", ["NONE"], ["UNCERTAIN"], ["UNFIT"], [True]):
            with self.subTest(invalid=invalid), self.assertRaises(ValueError):
                dc.save(self.root, {"auto_send_levels": invalid})
        self.assertEqual(dc.load(self.root)["auto_send_levels"], [])
        dc.config_path(self.root).write_text(json.dumps({"city": "北京", "auto_send_levels": ["UNFIT"]}), encoding="utf-8")
        repaired = dc.load(self.root)
        self.assertEqual(repaired["city"], "北京")
        self.assertEqual(dc.send_levels_for_run(repaired, send=True), [])

    def test_new_selection_and_legacy_send_switch_precedence(self):
        self.assertEqual(dc.send_levels_for_run({}, send=True), ["PERFECT"])
        self.assertEqual(dc.send_levels_for_run({}, send=False), [])
        self.assertEqual(dc.send_levels_for_run({"auto_send_levels": []}, send=True), [])
        self.assertEqual(dc.send_levels_for_run({"auto_send_levels": ["COMPREHENSIVE"]}, send=False), [])
        self.assertEqual(dc.send_levels_for_run({"auto_send_levels": ["PERFECT"]}, send=True, selected=[]), [])
        self.assertEqual(dc.send_levels_for_run({}, send=False, selected=["COMPREHENSIVE"]), ["COMPREHENSIVE"])
        for selected in ([], ["PERFECT"], ["COMPREHENSIVE"], ["PERFECT", "COMPREHENSIVE"]):
            for level in ("PERFECT", "COMPREHENSIVE", "UNCERTAIN", "UNFIT"):
                with self.subTest(selected=selected, level=level):
                    verdict = {"level": level, "first_contact_requires_review": False}
                    expected = level in selected and level in dc.AUTO_SEND_LEVELS
                    self.assertEqual(deliver_run._should_auto_send(
                        verdict, selected, allow_send=True, sent=0, unverified=0, send_limit=2), expected)
                    verdict["first_contact_requires_review"] = True
                    self.assertFalse(deliver_run._should_auto_send(
                        verdict, selected, allow_send=True, sent=0, unverified=0, send_limit=2))
        for sent, unverified, allow in ((2, 0, True), (1, 1, True), (0, 0, False)):
            self.assertFalse(deliver_run._should_auto_send(
                {"level": "PERFECT"}, ["PERFECT"], allow_send=allow,
                sent=sent, unverified=unverified, send_limit=2))

    def test_start_request_freezes_and_passes_exact_selection_to_child(self):
        cases = [
            ({"send": True, "auto_send_levels": []}, [], None),
            ({"send": False, "auto_send_levels": ["COMPREHENSIVE"]}, ["COMPREHENSIVE"], None),
            ({"auto_send_levels": ["PERFECT", "COMPREHENSIVE"]}, ["PERFECT", "COMPREHENSIVE"], None),
            ({"send": True}, ["PERFECT"], None),
            ({"send": True}, [], []),
            ({"send": False}, [], ["PERFECT", "COMPREHENSIVE"]),
        ]
        for body, expected, saved in cases:
            with self.subTest(body=body, saved=saved), ExitStack() as stack:
                dc.save(self.root, {"auto_send_levels": saved})
                stack.enter_context(patch.multiple(web_bridge, ROOT=self.root,
                    _DELIVER_PROC=None, DELIVER_STOP_PATH=self.root / "stop.flag"))
                stack.enter_context(patch.object(web_bridge, "log_event"))
                stack.enter_context(patch.object(web_bridge, "_deliver_state", return_value={}))
                stack.enter_context(patch.object(web_bridge.threading, "Thread"))
                process = stack.enter_context(patch.object(web_bridge.subprocess, "Popen",
                    return_value=SimpleNamespace(pid=42)))
                create = stack.enter_context(patch.object(deliver_workflow, "create_run",
                    return_value={"run_id": "fixture-run"}))
                result = web_bridge._launch_deliver({"analysis_id": "fixture-profile", **body})
                self.assertTrue(result["ok"])
                self.assertEqual(result["auto_send_levels"], expected)
                self.assertEqual(create.call_args.kwargs["auto_send_levels"], expected)
                command = process.call_args.args[0]
                self.assertEqual(json.loads(command[command.index("--auto-send-levels") + 1]), expected)
                self.assertEqual("--send" in command, bool(expected))
        with patch.multiple(web_bridge, ROOT=self.root, _DELIVER_PROC=None), \
                patch.object(web_bridge.subprocess, "Popen") as process:
            for invalid in (None, ["NONE", "PERFECT"], ["UNCERTAIN"], "PERFECT"):
                result = web_bridge._launch_deliver({"auto_send_levels": invalid})
                self.assertFalse(result["ok"])
            process.assert_not_called()

    def test_history_reassessment_never_sends_saved_or_requested_levels(self):
        with ExitStack() as stack:
            stack.enter_context(patch.multiple(web_bridge, ROOT=self.root,
                _DELIVER_PROC=None, DELIVER_STOP_PATH=self.root / "stop.flag"))
            stack.enter_context(patch.object(web_bridge, "log_event"))
            stack.enter_context(patch.object(web_bridge.threading, "Thread"))
            process = stack.enter_context(patch.object(web_bridge.subprocess, "Popen",
                return_value=SimpleNamespace(pid=42)))
            create = stack.enter_context(patch.object(deliver_workflow, "create_run",
                return_value={"run_id": "fixture-review"}))
            result = web_bridge._launch_deliver({
                "analysis_id": "fixture-profile", "send": True,
                "auto_send_levels": ["PERFECT", "COMPREHENSIVE"],
            }, review_job_id="fixture-job")
            self.assertTrue(result["ok"])
            self.assertEqual(result["auto_send_levels"], [])
            self.assertFalse(result["send"])
            self.assertEqual(create.call_args.kwargs["auto_send_levels"], [])
            command = process.call_args.args[0]
            self.assertNotIn("--send", command)
            self.assertEqual(command[-2:], ["--review-job-id", "fixture-job"])

    def test_run_override_is_frozen_without_changing_global_config_or_match_version(self):
        prompts = self.root / "prompts"
        (prompts / "knowledge").mkdir(parents=True)
        for name in ("ai_screening_v3.md", "job_screening_rules.md", "knowledge/company_review.md", "knowledge/jd_review.md"):
            (prompts / name).write_text("Fixture rules", encoding="utf-8")
        store = AnalysisStore(self.root)
        analysis = store.start("fixture.txt", base64.b64encode(b"fixture resume").decode(), {})
        task = store.claim("fixture-worker")
        store.submit(analysis["analysis_id"], task["lease_token"], {
            "stage": "简历分析", "status": "等待用户确认", "resume_analysis": {"skills": ["质检"], "experience": ["按验收标准复核样本"]},
            "directions": [{"direction": "质检", "source": "AI 推荐", "basis": "已记录的经历与示例招聘来源中的质检职责相符。"}],
            "search_terms": ["质检"], "keywords": [], "sources": [{"url": "https://example.test/source"}],
        })
        store.confirm(analysis["analysis_id"], {"directions": ["质检"], "keywords": []})
        dc.save(self.root, {"auto_send_levels": ["PERFECT"]})
        versions = []
        for selected in (["COMPREHENSIVE"], [], None):
            run = deliver_workflow.create_run(self.root, analysis["analysis_id"], auto_send_levels=selected)
            actual = ["PERFECT"] if selected is None else selected
            self.assertEqual(run["context"]["config"]["auto_send_levels"], actual)
            self.assertEqual(deliver_workflow.get_run(self.root, run["run_id"])["context"]["config"]["auto_send_levels"], actual)
            self.assertEqual(dc.load(self.root)["auto_send_levels"], ["PERFECT"])
            versions.append(run["context"]["decision_version"])
            deliver_workflow.finish_run(self.root, run["run_id"], "finished")
        self.assertEqual(len(set(versions)), 1)

    def test_boss_and_zhilian_loops_obey_selected_levels_and_first_contact_gate(self):
        # 真正调用两条运行循环，只有页面读取、Agent 回写和平台发送接口被替换为假数据。
        for platform in ("boss", "zhilian"):
            for selected, level, review, decision, expected_boss, expected_zhilian in (
                ([], "PERFECT", False, "PASS", False, False),
                (["PERFECT"], "COMPREHENSIVE", False, "PASS", False, False),
                (["COMPREHENSIVE"], "COMPREHENSIVE", False, "PASS", True, True),
                (["COMPREHENSIVE"], "PERFECT", False, "PASS", False, False),
                (["PERFECT", "COMPREHENSIVE"], "PERFECT", False, "PASS", True, True),
                (["PERFECT", "COMPREHENSIVE"], "UNCERTAIN", False, "REVIEW", False, False),
                (["PERFECT", "COMPREHENSIVE"], "UNFIT", False, "REJECT", False, False),
                (["PERFECT", "COMPREHENSIVE"], "COMPREHENSIVE", True, "PASS", False, False),
                (["PERFECT"], "PERFECT", False, "REVIEW", True, False),
                (["PERFECT"], "PERFECT", False, "REJECT", True, False),
                (["PERFECT"], "PERFECT", False, None, True, False),
                (["PERFECT"], "PERFECT", False, "", True, False),
            ):
                expected = expected_boss if platform == "boss" else expected_zhilian
                with self.subTest(platform=platform, selected=selected, level=level,
                                  review=review, decision=decision), ExitStack() as stack:
                    dc.save(self.root, {
                        "platform": platform, "city": "测试城市", "city_code": "TEST_CITY",
                        "directions": ["质检"], "keywords": ["质检"],
                        "per_run_send_limit": 0, "auto_send_levels": None,
                    })
                    stack.enter_context(patch.multiple(deliver_run, ROOT=self.root,
                        STATE_PATH=self.root / "state.json", STOP_PATH=self.root / "stop.flag", PACING_ENABLED=False))
                    stack.enter_context(patch.object(deliver_run, "log_event"))
                    stack.enter_context(patch.dict(deliver_run.zhaopin.CITY_CODES, {"测试城市": "TEST_CITY"}))
                    page = {"webSocketDebuggerUrl": "ws://fixture", "url": "https://www.zhaopin.com/jobs/"}
                    stack.enter_context(patch.object(deliver_run.seeker, "list_pages", return_value=[page]))
                    stack.enter_context(patch.object(deliver_run.seeker, "pick_geek_page", return_value=page))
                    stack.enter_context(patch.object(deliver_run, "go_to_search", return_value=("https://example.test/search", 0)))
                    card = {"job_title": "质检", "title": "质检", "company": "测试公司", "salary": "9-11K",
                            "job_url": "https://example.test/job_detail/fixture.html", "job_id": "fixture",
                            "jd_text": "按规则复核内容"}
                    stack.enter_context(patch.object(deliver_run.seeker, "evaluate", return_value={"ok": True, "jobs": [card]}))
                    stack.enter_context(patch.object(deliver_run.seeker, "wait_detail",
                        return_value={**card, "ready": True}))
                    stack.enter_context(patch.object(deliver_run.zhaopin, "navigate", return_value={"ok": True, "jobs": [card]}))
                    stack.enter_context(patch.object(deliver_run.job_tasks, "create", return_value={"status": "waiting", "task_id": 1}))
                    verdict = {"level": level, "first_contact_requires_review": review}
                    if decision is not None:
                        verdict["decision"] = decision
                    stack.enter_context(patch.object(deliver_run, "wait_verdict", return_value={"verdict": verdict}))
                    stack.enter_context(patch.object(job_store, "get", return_value={"status": "queued", "contact_status": "pending"}))
                    reserve = stack.enter_context(patch.object(job_store, "reserve_contact", return_value=True))
                    stack.enter_context(patch.object(job_store, "record_contact"))
                    stack.enter_context(patch.object(job_store, "update_fields"))
                    chat = stack.enter_context(patch.object(deliver_run, "click_chat", return_value={"ok": True, "confirmed": True}))
                    apply = stack.enter_context(patch.object(deliver_run.zhaopin, "apply_job", return_value={"ok": True, "applied": True}))
                    self.assertEqual(deliver_run.run(1, 30, True, auto_send_levels=selected), 0)
                    actual_send = chat if platform == "boss" else apply
                    other_send = apply if platform == "boss" else chat
                    self.assertEqual(actual_send.call_count, int(expected))
                    self.assertEqual(reserve.call_count, int(expected))
                    other_send.assert_not_called()
                    state = json.loads((self.root / "state.json").read_text(encoding="utf-8"))
                    self.assertEqual(state["auto_send_levels"], selected)
                    self.assertEqual(state["sent"], int(expected))


if __name__ == "__main__":
    unittest.main()
