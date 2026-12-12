"""多方向搜索运行回归；页面、判岗、发送和数据库全部由隔离替身提供。"""

from __future__ import annotations

import json
import sys
import tempfile
import unittest
from contextlib import ExitStack
from pathlib import Path
from unittest.mock import patch
from urllib.parse import parse_qs, urlsplit

PROJECT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(PROJECT / "src"))
sys.path.insert(0, str(PROJECT / "tools"))

import deliver_run
from resume_assistant import deliver_config


def card(key: str, salary: str = "9-11K") -> dict:
    return {
        "job_id": key, "job_title": key, "title": key, "company": "示例公司",
        "salary": salary, "salary_raw": salary, "job_url": f"https://example.test/job_detail/{key}.html",
        "jd_text": "按规则评测及复核内容", "ready": True,
    }


class FakePages:
    def __init__(self, platform: str, pages: dict[tuple[str, int], list[dict]]):
        self.platform = platform
        self.pages = pages
        self.visits = []
        self.keyword = ""
        self.page_no = 1
        self.visible = []

    def navigate(self, ws_url, url):
        params = parse_qs(urlsplit(url).query)
        self.keyword = params.get("query", params.get("kw", [""]))[0]
        self.page_no = int(params.get("page", ["1"])[0])
        self.visits.append((self.keyword, self.page_no))
        self.visible = list(self.pages.get((self.keyword, self.page_no), []))
        if self.platform == "zhilian":
            return {"ok": True, "jobs": self.visible}
        return len(self.visible)

    def evaluate(self, ws_url, script):
        if script == deliver_run.seeker._LIST_JS:
            return {"jobs": list(self.visible)}
        return {"ok": True}

    def scroll_more(self, ws_url):
        self.page_no += 1
        self.visible.extend(self.pages.get((self.keyword, self.page_no), []))
        return len(self.visible)

    def show_chat(self, *args):
        self.visible = []
        return ""


class DirectionSearchTests(unittest.TestCase):
    def new_fixture_root(self):
        parent = Path(__file__).resolve().parent
        temporary = tempfile.TemporaryDirectory(prefix="direction-search-", dir=parent)
        self.root = Path(temporary.name).resolve()
        if not self.root.is_relative_to(parent):
            raise RuntimeError("临时测试目录必须位于 tests 内")
        self.addCleanup(temporary.cleanup)

    def run_fixture(self, platform, pages, *, target=20, limit=50, sending=False,
                    levels=None, context=True, followup=False, navigate=None, per_run_limit=0,
                    selected=None, reviews=None, decisions=None, responses=None, batch_target=2,
                    resume_at=None):
        self.new_fixture_root()
        fixture = FakePages(platform, pages)
        selected = (["PERFECT"] if sending else []) if selected is None else selected
        config = deliver_config.normalize({
            "platform": platform, "city": "测试城市", "city_code": "TEST_CITY",
            "directions": ["内容评测", "数据质检", "客服训练"],
            "keywords": ["Rubric", "Python"], "combined_query": "不应继续使用的旧词",
            "salary_min_k": 9, "salary_max_k": 14, "per_run_send_limit": per_run_limit,
            "batch_limit": batch_target, "auto_send_levels": selected,
            "followup_enabled": followup, "followup_message": "示例话术",
        })
        if followup:
            # 已冻结的旧轮次仍可能含旧开关，运行端也必须忽略它。
            config.update(followup_enabled=True, followup_message="示例话术")
        run_context = {
            "config": config, "analysis_id": "fixture-analysis", "decision_version": "fixture-version",
            "user_added_keywords": ["Python"],
        } if context else None
        if resume_at is not None:
            progress = deliver_run.deliver_search_progress.SearchProgress.open(
                self.root, config, deliver_run.search_queries(config), run_context, selected,
            )
            progress.advance(resume_at)
            progress.mark_processed("read-before", "PERFECT")
        submitted = []
        levels = levels or {}
        reviews = reviews or {}
        decisions = decisions or {}
        responses = responses or {}
        sent_jobs = []

        def create(root, job):
            submitted.append(dict(job))
            return {"status": "judged", "job": job,
                    "verdict": {"level": levels.get(job["job_id"], "PERFECT"),
                                "decision": decisions.get(job["job_id"], "PASS"),
                                "first_contact_requires_review": reviews.get(job["job_id"], False)}}

        def send_result(*args, keep_greet_dialog=False):
            if platform == "boss":
                self.assertFalse(keep_greet_dialog)
            job_id = submitted[-1]["job_id"]
            sent_jobs.append(job_id)
            default = {"ok": True, "confirmed": True} if platform == "boss" else {"ok": True, "applied": True}
            return responses.get(job_id, default)

        with ExitStack() as stack:
            stack.enter_context(patch.multiple(deliver_run, ROOT=self.root,
                STATE_PATH=self.root / "state.json", STOP_PATH=self.root / "stop.flag",
                PACING_ENABLED=False))
            stack.enter_context(patch.object(deliver_run.deliver_config, "load", return_value=config))
            stack.enter_context(patch.dict(deliver_run.zhaopin.CITY_CODES, {"测试城市": "TEST_CITY"}))
            logs = stack.enter_context(patch.object(deliver_run, "log_event"))
            page = {"webSocketDebuggerUrl": "ws://fixture", "url": "https://www.zhaopin.com/jobs/"}
            stack.enter_context(patch.object(deliver_run.seeker, "list_pages", return_value=[page]))
            stack.enter_context(patch.object(deliver_run.seeker, "pick_geek_page", return_value=page))
            stack.enter_context(patch.object(deliver_run.seeker, "navigate", side_effect=fixture.navigate))
            stack.enter_context(patch.object(deliver_run.seeker, "evaluate", side_effect=fixture.evaluate))
            stack.enter_context(patch.object(deliver_run.seeker, "scroll_more", side_effect=fixture.scroll_more))
            stack.enter_context(patch.object(deliver_run.seeker, "wait_detail",
                                            side_effect=lambda ws, title: next(job for job in fixture.visible if job["title"] == title)))
            stack.enter_context(patch.object(deliver_run.zhaopin, "navigate",
                                            side_effect=navigate or fixture.navigate))
            stack.enter_context(patch.object(deliver_run.job_tasks, "create", side_effect=create))
            stack.enter_context(patch.object(deliver_run.job_store, "persist_missing_verdict"))
            stack.enter_context(patch.object(deliver_run.job_store, "get",
                                            return_value={"status": "queued", "contact_status": "pending"}))
            stack.enter_context(patch.object(deliver_run.job_store, "reserve_contact", return_value=True))
            stack.enter_context(patch.object(deliver_run.job_store, "record_contact"))
            stack.enter_context(patch.object(deliver_run.job_store, "update_fields"))
            contact = stack.enter_context(patch.object(deliver_run, "click_chat", side_effect=send_result))
            apply = stack.enter_context(patch.object(deliver_run.zhaopin, "apply_job", side_effect=send_result))
            followup_send = stack.enter_context(patch.object(
                deliver_run, "followup_after_greet", side_effect=fixture.show_chat,
            ))
            finish = stack.enter_context(patch.object(deliver_run.deliver_workflow, "finish_run"))
            method = deliver_run._run if platform == "boss" else deliver_run._run_zhaopin
            result = method(limit, 30, sending, target, "fixture-run" if context else None, run_context)
            state = json.loads((self.root / "state.json").read_text(encoding="utf-8"))
            return {
                "result": result, "state": state, "visits": fixture.visits, "jobs": submitted,
                "send_count": contact.call_count + apply.call_count, "finish_count": finish.call_count,
                "sent_jobs": sent_jobs,
                "followups": [call.args[1:] for call in followup_send.call_args_list],
                "config": config, "logs": [call.args[1] for call in logs.call_args_list],
            }

    def test_directions_override_stale_combined_word_and_are_deduplicated(self):
        config = {"directions": [" 内容评测 ", "数据质检", "内容评测", ""], "combined_query": "旧词"}
        self.assertEqual(deliver_run.search_queries(config), ["内容评测", "数据质检"])
        self.assertEqual(parse_qs(urlsplit(deliver_run.search_url(config)).query)["query"], ["内容评测"])
        self.assertEqual(deliver_run.search_queries({"combined_query": " 旧词 "}), ["旧词"])
        self.assertEqual(deliver_run.search_queries({}), [])

    def test_execution_rejects_excess_confirmed_terms_without_silently_trimming(self):
        words = [f"岗位词{i}" for i in range(6)]
        for key in ("search_terms", "directions"):
            with self.subTest(key=key), self.assertRaisesRegex(ValueError, "最多保留 5 个方向和 5 个搜索词"):
                deliver_run.search_queries({key: words})
        self.assertEqual(deliver_run.search_queries({"search_terms": words[:5]}), words[:5])

    def test_resumed_search_uses_saved_keyword_and_resets_run_counts(self):
        pages = {("内容评测", 1): [card("wrong-keyword")],
                 ("数据质检", 1): [card("read-before"), card("fresh")]}
        for platform in ("boss", "zhilian"):
            for sending in (False, True):
                with self.subTest(platform=platform, sending=sending):
                    result = self.run_fixture(platform, pages, resume_at=1, sending=sending, target=1)
                    self.assertEqual(result["visits"], [("数据质检", 1)])
                    self.assertEqual([job["job_id"] for job in result["jobs"]], ["fresh"])
                    self.assertEqual(result["state"]["search_direction_index"], 2)
                    self.assertEqual(result["state"]["done"], 1)
                    self.assertEqual(result["state"]["eligible"], 1)
                    self.assertEqual(result["state"]["sent"], 1 if sending else 0)
                    self.assertEqual(result["state"]["target_progress"], 1)

    def test_empty_and_repeated_lists_advance_and_jobs_are_unique_across_directions(self):
        pages = {
            ("数据质检", 1): [card("shared")], ("数据质检", 2): [card("shared")],
            ("客服训练", 1): [card("shared"), card("next")],
        }
        for platform in ("boss", "zhilian"):
            with self.subTest(platform=platform):
                result = self.run_fixture(platform, pages)
                self.assertEqual(result["result"], 0)
                self.assertEqual([job["job_id"] for job in result["jobs"]], ["shared", "next"])
                self.assertEqual([query for query, page in result["visits"] if page == 1],
                                 ["内容评测", "数据质检", "客服训练"])
                self.assertEqual(result["state"]["done"], 2)
                self.assertEqual(result["state"]["eligible"], 2)
                self.assertEqual(result["state"]["search_direction_count"], 3)
                self.assertEqual(result["state"]["search_query"], "客服训练")
                self.assertEqual(result["finish_count"], 1)
                self.assertEqual(result["send_count"], 0)
                for job in result["jobs"]:
                    self.assertEqual(job["directions"], result["config"]["directions"])
                    self.assertEqual(job["keywords"], ["Rubric", "Python"])
                    self.assertEqual(job["user_added_keywords"], ["Python"])

    def test_send_budget_and_duplicate_prevention_are_shared_across_directions(self):
        pages = {("内容评测", 1): [card("one")],
                 ("数据质检", 1): [card("one"), card("two")],
                 ("客服训练", 1): [card("three")]}
        for platform in ("boss", "zhilian"):
            with self.subTest(platform=platform):
                result = self.run_fixture(platform, pages, sending=True, target=None)
                self.assertEqual(result["result"], 0)
                self.assertEqual(result["send_count"], 2)
                self.assertEqual(result["state"]["sent"], 2)
                self.assertEqual(result["state"]["done"], 2)
                self.assertNotIn(("客服训练", 1), result["visits"])

    def test_unified_target_resets_on_next_run_without_retired_extra_limit(self):
        for platform in ("boss", "zhilian"):
            for attempt in (1, 2):
                with self.subTest(platform=platform, attempt=attempt), patch.object(
                    deliver_run.job_store, "applied_today", side_effect=AssertionError("不得读取日累计"),
                ) as history:
                    pages = {(direction, 1): [card(f"{attempt}-{i}")]
                             for i, direction in enumerate(("内容评测", "数据质检", "客服训练"))}
                    result = self.run_fixture(platform, pages, sending=True, target=3, per_run_limit=1)
                    self.assertEqual(result["state"]["done"], 3)
                    self.assertEqual(result["state"]["eligible"], 3)
                    self.assertEqual(result["send_count"], 3)
                    self.assertEqual(result["state"]["sent"], 3)
                    self.assertEqual(result["state"]["eligible_target"], 3)
                    self.assertEqual(result["state"]["target_progress"], 3)
                    history.assert_not_called()

    def test_selected_types_alone_determine_which_sends_fill_the_target(self):
        jobs = [card(f"{level}{i}") for i in range(1, 8) for level in ("c", "p")]
        levels = {job["job_id"]: "COMPREHENSIVE" if job["job_id"].startswith("c") else "PERFECT"
                  for job in jobs}
        for platform in ("boss", "zhilian"):
            for target in (1, 5):
                for selected in (["PERFECT"], ["COMPREHENSIVE"], ["PERFECT", "COMPREHENSIVE"]):
                    with self.subTest(platform=platform, target=target, selected=selected):
                        result = self.run_fixture(platform, {("内容评测", 1): jobs}, sending=True,
                                                  target=target, selected=selected, levels=levels,
                                                  batch_target=5, per_run_limit=1)
                        self.assertEqual(result["state"]["sent"], target)
                        self.assertEqual(result["state"]["target_progress"], target)
                        self.assertEqual(result["state"]["target_levels"], selected)
                        self.assertEqual(result["state"]["target_mode"], "sending")
                        self.assertEqual(len(result["sent_jobs"]), target)
                        self.assertTrue(all(levels[key] in selected for key in result["sent_jobs"]))
                        expected_done = target if len(selected) == 2 else target * 2 - int(selected == ["COMPREHENSIVE"])
                        self.assertEqual(result["state"]["done"], expected_done)

    def test_screening_only_uses_both_fit_levels_and_never_sends(self):
        jobs = [card("c"), card("p"), card("unused")]
        for platform in ("boss", "zhilian"):
            with self.subTest(platform=platform):
                result = self.run_fixture(platform, {("内容评测", 1): jobs}, target=2, sending=False,
                                          levels={"c": "COMPREHENSIVE"})
                self.assertEqual(result["send_count"], 0)
                self.assertEqual(result["state"]["done"], 2)
                self.assertEqual(result["state"]["target_mode"], "screening")
                self.assertEqual(result["state"]["target_progress"], 2)
                self.assertEqual(result["state"]["target_levels"], ["PERFECT", "COMPREHENSIVE"])

    def test_three_perfect_and_two_comprehensive_complete_one_shared_goal_of_five(self):
        pages = {("内容评测", 1): [card("p1"), card("c1"), card("p2")],
                 ("数据质检", 1): [card("c2"), card("p3")],
                 ("客服训练", 1): [card("unused")]}
        for platform in ("boss", "zhilian"):
            with self.subTest(platform=platform):
                result = self.run_fixture(platform, pages, target=5, sending=True,
                                          selected=["PERFECT", "COMPREHENSIVE"],
                                          levels={"c1": "COMPREHENSIVE", "c2": "COMPREHENSIVE"})
                self.assertEqual(result["sent_jobs"], ["p1", "c1", "p2", "c2", "p3"])
                self.assertEqual(result["state"]["target_progress"], 5)
                self.assertEqual(result["state"]["done"], 5)
                self.assertNotIn(("客服训练", 1), result["visits"])

    def test_unsent_or_blocked_jobs_do_not_complete_a_sending_target(self):
        pages = {("内容评测", 1): [card("blocked"), card("failed"), card("sent"), card("unused")]}
        for platform in ("boss", "zhilian"):
            with self.subTest(platform=platform):
                result = self.run_fixture(platform, pages, sending=True, target=1,
                                          reviews={"blocked": True}, responses={"failed": {"ok": False}})
                self.assertEqual(result["state"]["done"], 3)
                self.assertEqual(result["state"]["sent"], 1)
                self.assertEqual(result["state"]["target_progress"], 1)
                self.assertEqual(result["sent_jobs"], ["failed", "sent"])

    def test_unverified_action_occupies_target_without_a_second_send(self):
        pages = {("内容评测", 1): [card("unknown"), card("unused")]}
        for platform in ("boss", "zhilian"):
            receipt = {"ok": True} if platform == "boss" else {"ok": False, "unverified": True, "state": "待核实"}
            with self.subTest(platform=platform):
                result = self.run_fixture(platform, pages, sending=True, target=1, responses={"unknown": receipt})
                self.assertEqual(result["state"]["done"], 1)
                self.assertEqual(result["state"]["sent"], 0)
                self.assertEqual(result["state"]["unverified"], 1)
                self.assertEqual(result["state"]["target_progress"], 1)
                self.assertEqual(result["send_count"], 1)

    def test_previously_contacted_jobs_do_not_fill_a_new_target(self):
        pages = {("内容评测", 1): [card("already"), card("new"), card("unused")]}
        for platform in ("boss", "zhilian"):
            receipt = {"ok": True, "already_contacted": True} if platform == "boss" else {"ok": True, "already": True}
            with self.subTest(platform=platform):
                result = self.run_fixture(platform, pages, sending=True, target=1, responses={"already": receipt})
                self.assertEqual(result["state"]["done"], 2)
                self.assertEqual(result["state"]["sent"], 1)
                self.assertEqual(result["state"]["target_progress"], 1)
                self.assertEqual(result["sent_jobs"], ["already", "new"])

    def test_formal_application_review_does_not_complete_zhilian_target(self):
        pages = {("内容评测", 1): [card("review"), card("pass"), card("unused")]}
        result = self.run_fixture("zhilian", pages, sending=True, target=1, decisions={"review": "REVIEW"})
        self.assertEqual(result["state"]["done"], 2)
        self.assertEqual(result["sent_jobs"], ["pass"])
        self.assertEqual(result["state"]["target_progress"], 1)

    def test_salary_floor_skips_low_jobs_and_keeps_high_and_expected_pay_eligible(self):
        for platform in ("boss", "zhilian"):
            for sending in (True, False):
                for pay in ("10-12K", "22-26K"):
                    with self.subTest(platform=platform, sending=sending, salary=pay):
                        pages = {("内容评测", 1): [card("low", "3-5K"), card("match", pay), card("unused")]}
                        result = self.run_fixture(platform, pages, sending=sending, target=1)
                        self.assertEqual([job["job_id"] for job in result["jobs"]], ["match"])
                        self.assertEqual(result["state"]["done"], 1)
                        self.assertEqual(result["state"]["eligible"], 1)
                        self.assertEqual(result["state"]["target_progress"], 1)
                        self.assertEqual(result["sent_jobs"], ["match"] if sending else [])

    def test_above_expected_pay_counts_toward_the_first_keyword_window(self):
        broad = [card(f"b{i}", "22-26K") for i in range(25)]
        pages = {("内容评测", 1): broad, ("数据质检", 1): [card("next", "22-26K")]}
        levels = {job["job_id"]: ("COMPREHENSIVE" if i % 4 == 0 else "UNFIT")
                  for i, job in enumerate(broad)}
        for platform in ("boss", "zhilian"):
            with self.subTest(platform=platform):
                result = self.run_fixture(platform, pages, levels=levels, sending=True,
                                          selected=["PERFECT"], target=1)
                self.assertEqual([job["job_id"] for job in result["jobs"]], [f"b{i}" for i in range(20)] + ["next"])
                self.assertEqual(result["sent_jobs"], ["next"])

    def test_seventy_judgements_are_total_across_directions(self):
        pages = {(direction, 1): [card(f"{i}-{number}", "20-30K") for number in range(35)]
                 for i, direction in enumerate(("内容评测", "数据质检", "客服训练"))}
        levels = {job["job_id"]: ("PERFECT" if i % 3 == 0 else "UNFIT")
                  for jobs in pages.values() for i, job in enumerate(jobs)}
        for platform in ("boss", "zhilian"):
            with self.subTest(platform=platform):
                result = self.run_fixture(platform, pages, target=50, limit=999, levels=levels)
                self.assertEqual(result["state"]["done"], 70)
                self.assertEqual(result["state"]["limit"], 70)
                self.assertEqual(result["state"]["target_progress"], 24)
                self.assertNotIn(("客服训练", 1), result["visits"])

    def test_eligible_target_and_read_limit_stop_without_resetting_on_next_direction(self):
        pages = {("内容评测", 1): [card("one")],
                 ("数据质检", 1): [card("two")],
                 ("客服训练", 1): [card("three")]}
        for platform in ("boss", "zhilian"):
            for target, limit in ((2, 50), (20, 2)):
                with self.subTest(platform=platform, target=target, limit=limit):
                    result = self.run_fixture(platform, pages, target=target, limit=limit)
                    self.assertEqual(result["state"]["done"], 2)
                    self.assertEqual(result["state"]["eligible"], 2)
                    self.assertNotIn(("客服训练", 1), result["visits"])

    def test_retired_followup_does_not_leave_the_search_page(self):
        pages = {("数据质检", 1): [card("one")], ("数据质检", 2): [card("two")]}
        result = self.run_fixture("boss", pages, sending=True, target=None, context=False, followup=True)
        self.assertEqual(result["result"], 0)
        self.assertEqual(result["visits"], [("内容评测", 1), ("数据质检", 1)])
        self.assertEqual([job["job_id"] for job in result["jobs"]], ["one", "two"])
        self.assertEqual(result["send_count"], 2)
        self.assertEqual(result["followups"], [])

    def test_legacy_followup_does_not_add_messages_or_change_send_counts(self):
        keys = ("already", "failed", "pending", "perfect", "comprehensive", "another-perfect")
        pages = {("内容评测", 1): [card(key) for key in keys]}
        result = self.run_fixture(
            "boss", pages, sending=True, target=4, followup=True, selected=["PERFECT", "COMPREHENSIVE"],
            levels={"comprehensive": "COMPREHENSIVE"}, responses={
                "already": {"already_contacted": True},
                "failed": {"ok": False},
                "pending": {"ok": True, "confirmed": False},
            },
        )
        self.assertEqual(result["followups"], [])
        self.assertEqual(result["state"]["sent"], 3)
        self.assertEqual(result["state"]["target_progress"], 4)

    def test_zhaopin_page_limit_resets_for_each_direction(self):
        pages = {(direction, page): [card(f"job-{i}-{page}")]
                 for i, direction in enumerate(("内容评测", "数据质检", "客服训练"))
                 for page in (1, 2, 3)}
        with patch.object(deliver_run.zhaopin, "MAX_PAGES", 2):
            result = self.run_fixture("zhilian", pages)
        self.assertEqual(result["result"], 0)
        self.assertEqual(result["state"]["done"], 6)
        self.assertEqual(result["visits"], [(direction, page)
            for direction in ("内容评测", "数据质检", "客服训练") for page in (1, 2)])

    def test_zhaopin_search_error_is_not_reported_as_empty_results(self):
        def blocked(ws_url, url):
            return {"ok": False, "error": "需要登录，未取得搜索结果"}

        result = self.run_fixture("zhilian", {}, navigate=blocked)
        self.assertEqual(result["result"], 1)
        self.assertIn("需要登录", result["state"]["error"])
        self.assertEqual(result["state"]["done"], 0)
        self.assertEqual(result["finish_count"], 1)


if __name__ == "__main__":
    unittest.main()
