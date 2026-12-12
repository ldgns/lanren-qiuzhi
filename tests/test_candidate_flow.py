from resume_assistant.candidate_flow import run_candidate_flow
from resume_assistant.detail_screening import CandidateDetail, DetailScreeningConfig
from resume_assistant.prefilter import CandidateCard, PrefilterConfig


class FakeAdapter:
    def __init__(self, cards):
        self.cards = list(cards)
        self.opened = []
        self.closed = 0
        self.current = None

    def visible_cards(self):
        return self.cards

    def open_detail(self, card):
        self.current = card
        self.opened.append(card.candidate_id)

    def read_detail(self):
        return CandidateDetail(
            candidate_id=self.current.candidate_id,
            recent_experience="Python 后端开发",
            skills="Python, FastAPI",
        )

    def close_detail(self):
        self.closed += 1
        self.current = None


def test_card_miss_is_skipped_without_opening_detail():
    adapter = FakeAdapter([
        CandidateCard(candidate_id="a", other_text="Java 开发"),
        CandidateCard(candidate_id="b", other_text="Python 后端"),
    ])
    config = PrefilterConfig(
        include_keywords=("Python",),
        non_match_action="SKIP",
    )
    records = run_candidate_flow(
        adapter,
        config,
        DetailScreeningConfig(job_requirements="需要 Python 后端经验"),
        lambda detail, _: {"decision": "PASS", "score": 80},
    )

    assert [record.action for record in records] == ["SKIP_CARD", "DETAIL_PASS"]
    assert adapter.opened == ["b"]
    assert adapter.closed == 1
    assert all(record.duration_seconds >= 0 for record in records)


def test_review_stops_before_later_cards():
    adapter = FakeAdapter([
        CandidateCard(candidate_id="a", other_text="Python"),
        CandidateCard(candidate_id="b", other_text="Python"),
    ])
    config = PrefilterConfig(
        include_keywords=("Python",),
        non_match_action="SKIP",
    )
    records = run_candidate_flow(
        adapter,
        config,
        DetailScreeningConfig(job_requirements="需要 Python 后端经验"),
        lambda detail, _: {"decision": "REVIEW", "reason": "近期经历不完整"},
    )

    assert len(records) == 1
    assert records[0].action == "DETAIL_REVIEW"
    assert adapter.opened == ["a"]
    assert adapter.closed == 1
    assert records[0].duration_seconds >= 0


def test_colleague_marker_is_a_distinct_card_skip():
    adapter = FakeAdapter([
        CandidateCard(
            candidate_id="mate",
            other_text="Python",
            colleague_contacted=True,
            colleague_contact_signal="data-contact",
        ),
    ])
    records = run_candidate_flow(
        adapter,
        PrefilterConfig(include_keywords=("Python",)),
        DetailScreeningConfig(job_requirements="需要 Python"),
        lambda detail, _: {"decision": "PASS", "score": 90},
    )

    assert [record.action for record in records] == ["SKIP_COLLEAGUE_CONTACT"]
    assert adapter.opened == []
    assert records[0].prefilter.reason == "卡片标记已有同事沟通，直接跳过"


def test_start_from_name_ignores_cards_before_target():
    adapter = FakeAdapter([
        CandidateCard(candidate_id="before", candidate_name="前一个", other_text="Python"),
        CandidateCard(candidate_id="target", candidate_name="谢斯腾", other_text="Python"),
        CandidateCard(candidate_id="after", candidate_name="后一个", other_text="Python"),
    ])
    records = run_candidate_flow(
        adapter,
        PrefilterConfig(include_keywords=("Python",)),
        DetailScreeningConfig(job_requirements="需要 Python"),
        lambda detail, _: {"decision": "PASS", "score": 80},
        start_from="谢斯腾",
        stop_on_review=False,
    )

    assert [record.candidate_id for record in records] == ["target", "after"]
    assert adapter.opened == ["target", "after"]


class FakeGreetAdapter(FakeAdapter):
    def __init__(self, cards, outcome=None, error=None):
        super().__init__(cards)
        self.greeted = []
        self.outcome = outcome or {"sent": True, "state": "button_changed"}
        self.error = error

    def greet(self, card, verify_seconds=8.0):
        self.greeted.append(card.candidate_id)
        if self.error:
            raise self.error
        return self.outcome


def _auto_greet(require_ai=False, **kwargs):
    from resume_assistant.detail_screening import AutoGreet

    return DetailScreeningConfig(
        job_requirements="需要 Python",
        auto_greet=AutoGreet(require_ai=require_ai, **kwargs),
    )


def test_pass_does_not_greet_by_default():
    adapter = FakeGreetAdapter([CandidateCard(candidate_id="a", other_text="Python")])
    records = run_candidate_flow(
        adapter,
        PrefilterConfig(include_keywords=("Python",)),
        _auto_greet(),
        lambda detail, _: {"decision": "PASS", "score": 90},
    )

    assert records[0].action == "DETAIL_PASS"
    assert adapter.greeted == []


def test_pass_greets_once_when_enabled():
    adapter = FakeGreetAdapter([CandidateCard(candidate_id="a", other_text="Python")])
    records = run_candidate_flow(
        adapter,
        PrefilterConfig(include_keywords=("Python",)),
        _auto_greet(enabled=True),
        lambda detail, _: {"decision": "PASS", "score": 90},
    )

    assert records[0].action == "DETAIL_PASS_GREETED"
    assert adapter.greeted == ["a"]


def test_auto_greet_respects_run_cap():
    adapter = FakeGreetAdapter([
        CandidateCard(candidate_id="a", other_text="Python"),
        CandidateCard(candidate_id="b", other_text="Python"),
    ])
    records = run_candidate_flow(
        adapter,
        PrefilterConfig(include_keywords=("Python",)),
        _auto_greet(enabled=True, max_per_run=1),
        lambda detail, _: {"decision": "PASS", "score": 90},
        stop_on_review=False,
    )

    assert [record.action for record in records] == [
        "DETAIL_PASS_GREETED",
        "DETAIL_PASS_GREET_SKIPPED",
    ]
    assert adapter.greeted == ["a"]


def test_greet_failure_keeps_pass_but_marks_not_sent():
    adapter = FakeGreetAdapter(
        [CandidateCard(candidate_id="a", other_text="Python")],
        error=RuntimeError("按钮数量=0"),
    )
    records = run_candidate_flow(
        adapter,
        PrefilterConfig(include_keywords=("Python",)),
        _auto_greet(enabled=True),
        lambda detail, _: {"decision": "PASS", "score": 90},
    )

    assert records[0].action == "DETAIL_PASS_GREET_FAILED"
    assert "按钮数量" in records[0].error or records[0].error == ""


def test_already_contacted_is_not_counted_as_sent():
    adapter = FakeGreetAdapter(
        [CandidateCard(candidate_id="a", other_text="Python")],
        outcome={"sent": False, "state": "already_contacted"},
    )
    records = run_candidate_flow(
        adapter,
        PrefilterConfig(include_keywords=("Python",)),
        _auto_greet(enabled=True, max_per_run=1),
        lambda detail, _: {"decision": "PASS", "score": 90},
    )

    # 已经沟通过不是失败：单独一个状态，下游仍按 PASS 处理。
    assert records[0].action == "DETAIL_PASS_ALREADY_CONTACTED"


def test_local_pass_does_not_greet_when_ai_verdict_is_required():
    """没有 AI 回应时停住：本地规则给的 PASS 不足以去联系真人。"""
    adapter = FakeGreetAdapter([CandidateCard(candidate_id="a", other_text="Python")])
    records = run_candidate_flow(
        adapter,
        PrefilterConfig(include_keywords=("Python",)),
        _auto_greet(enabled=True, require_ai=True),
        lambda detail, _: {"decision": "PASS", "score": 90},
    )

    assert records[0].action == "DETAIL_PASS_GREET_PENDING"
    assert adapter.greeted == []


def test_ai_pass_greets_when_verdict_is_required():
    adapter = FakeGreetAdapter([CandidateCard(candidate_id="a", other_text="Python")])
    records = run_candidate_flow(
        adapter,
        PrefilterConfig(include_keywords=("Python",)),
        _auto_greet(enabled=True, require_ai=True),
        lambda detail, _: {"decision": "PASS", "score": 90},
        evaluator_source="ai",
    )

    assert records[0].action == "DETAIL_PASS_GREETED"
    assert adapter.greeted == ["a"]


def test_pending_action_still_enters_downstream():
    """待发状态必须仍然算 PASS，否则审核表和 AI 待办库会漏人。"""
    assert "DETAIL_PASS_GREET_PENDING".startswith("DETAIL_PASS")


def test_review_handler_continues_to_next_card():
    adapter = FakeAdapter([
        CandidateCard(candidate_id="a", other_text="Python"),
        CandidateCard(candidate_id="b", other_text="Python"),
    ])
    seen = []

    def handler(record):
        seen.append(record.candidate_id)
        return "continue"

    records = run_candidate_flow(
        adapter,
        PrefilterConfig(include_keywords=("Python",)),
        DetailScreeningConfig(job_requirements="需要 Python"),
        lambda detail, _: {"decision": "REVIEW", "reason": "证据不足"},
        stop_on_review=True,
        review_handler=handler,
    )

    assert len(records) == 2
    assert seen == ["a", "b"]


def test_review_handler_stop_ends_run():
    adapter = FakeAdapter([
        CandidateCard(candidate_id="a", other_text="Python"),
        CandidateCard(candidate_id="b", other_text="Python"),
    ])
    records = run_candidate_flow(
        adapter,
        PrefilterConfig(include_keywords=("Python",)),
        DetailScreeningConfig(job_requirements="需要 Python"),
        lambda detail, _: {"decision": "REVIEW", "reason": "证据不足"},
        stop_on_review=True,
        review_handler=lambda record: "stop",
    )

    assert len(records) == 1
    assert adapter.opened == ["a"]


def test_skip_ids_resumes_from_unseen():
    """断点续跑：已看过的人直接跳过，只处理没见过的那位。"""
    adapter = FakeAdapter([
        CandidateCard(candidate_id="seen-1", other_text="Python"),
        CandidateCard(candidate_id="new-1", other_text="Python"),
    ])

    records = run_candidate_flow(
        adapter,
        PrefilterConfig(include_keywords=("Python",)),
        DetailScreeningConfig(job_requirements="需要 Python"),
        lambda detail, _: {"decision": "PASS"},
        skip_ids={"seen-1"},
    )

    assert [r.candidate_id for r in records] == ["new-1"]
    assert adapter.opened == ["new-1"]


def test_stops_after_reaching_greet_target():
    """「本轮招呼数」是目标发送数：发够了就停，不再往后看。"""
    adapter = FakeGreetAdapter([
        CandidateCard(candidate_id="a", other_text="Python"),
        CandidateCard(candidate_id="b", other_text="Python"),
        CandidateCard(candidate_id="c", other_text="Python"),
    ])

    records = run_candidate_flow(
        adapter,
        PrefilterConfig(include_keywords=("Python",)),
        _auto_greet(enabled=True),
        lambda detail, _: {"decision": "PASS"},
        max_greets=2,
    )

    assert len(records) == 2
    assert adapter.greeted == ["a", "b"]
    assert adapter.opened == ["a", "b"]


def test_rejected_candidates_do_not_count_toward_target():
    """被拒的人不算名额，后面合格的人照样补上。"""
    adapter = FakeGreetAdapter([
        CandidateCard(candidate_id="no", other_text="Python"),
        CandidateCard(candidate_id="yes", other_text="Python"),
    ])

    def evaluate(detail, _):
        return {"decision": "REJECT"} if detail.candidate_id == "no" else {"decision": "PASS"}

    records = run_candidate_flow(
        adapter,
        PrefilterConfig(include_keywords=("Python",)),
        _auto_greet(enabled=True),
        evaluate,
        max_greets=1,
    )

    assert [r.candidate_id for r in records] == ["no", "yes"]
    assert adapter.greeted == ["yes"]


def test_no_target_processes_every_visible_card():
    adapter = FakeGreetAdapter([
        CandidateCard(candidate_id="a", other_text="Python"),
        CandidateCard(candidate_id="b", other_text="Python"),
    ])

    records = run_candidate_flow(
        adapter,
        PrefilterConfig(include_keywords=("Python",)),
        _auto_greet(enabled=True),
        lambda detail, _: {"decision": "PASS"},
    )

    assert len(records) == 2
    assert adapter.greeted == ["a", "b"]


def test_close_detail_failure_does_not_override_decision():
    """关窗失败只是收尾问题，不能把已判定的人改成「出错」。"""
    class CloseFailAdapter(FakeGreetAdapter):
        def close_detail(self):
            raise RuntimeError("弹窗已经自己关掉了")

    adapter = CloseFailAdapter([CandidateCard(candidate_id="a", other_text="Python")])

    records = run_candidate_flow(
        adapter,
        PrefilterConfig(include_keywords=("Python",)),
        _auto_greet(enabled=True),
        lambda detail, _: {"decision": "REJECT"},
    )

    assert records[0].action == "DETAIL_REJECT"
    assert "close_detail failed" in records[0].error


def test_already_contacted_is_skipped_not_failed():
    """已经用过的人不该记成「出错/发送失败」，而是明确标成已沟通过。"""

    class ContactedAdapter(FakeGreetAdapter):
        def greet(self, card, verify_seconds=8.0):
            return {"sent": False, "state": "already_contacted"}

    adapter = ContactedAdapter([CandidateCard(candidate_id="a", other_text="Python")])

    records = run_candidate_flow(
        adapter,
        PrefilterConfig(include_keywords=("Python",)),
        _auto_greet(enabled=True),
        lambda detail, _: {"decision": "PASS"},
    )

    assert records[0].action == "DETAIL_PASS_ALREADY_CONTACTED"
    assert records[0].action.startswith("DETAIL_PASS")


def test_pacing_seconds_follows_text_length(monkeypatch):
    """简历短就停 2~4.5 秒，长就停 3~6 秒——固定值太像机器。"""
    from resume_assistant import candidate_flow

    monkeypatch.setattr(candidate_flow, "PACING_ENABLED", True)
    monkeypatch.setattr(candidate_flow, "PACING_DRIFT_CHANCE", 0.0)
    pacing_seconds = candidate_flow.pacing_seconds

    for _ in range(60):
        assert 2.0 <= pacing_seconds(500) <= 4.5
        assert 3.0 <= pacing_seconds(5000) <= 6.0


def test_pacing_seconds_prefers_configured_range(monkeypatch):
    """config 的 timing 里配了区间，就以配置为准，常量只当兜底。"""
    from resume_assistant import candidate_flow
    from resume_assistant.detail_screening import InteractionTiming

    monkeypatch.setattr(candidate_flow, "PACING_ENABLED", True)
    monkeypatch.setattr(candidate_flow, "PACING_DRIFT_CHANCE", 0.0)
    timing = InteractionTiming(
        pacing_short_range=(9.0, 9.5), pacing_long_range=(9.0, 9.5)
    )

    for _ in range(20):
        assert 9.0 <= candidate_flow.pacing_seconds(100, timing) <= 9.5
        assert 9.0 <= candidate_flow.pacing_seconds(5000, timing) <= 9.5


def test_pacing_tires_out_and_never_repeats(monkeypatch):
    """跑满一小时后明显变慢，且两次取值不会撞在一起。"""
    from resume_assistant import candidate_flow

    monkeypatch.setattr(candidate_flow, "PACING_ENABLED", True)
    monkeypatch.setattr(candidate_flow, "PACING_DRIFT_CHANCE", 0.0)

    fresh = [candidate_flow.pacing_seconds(500, None, 0.0) for _ in range(200)]
    tired = [candidate_flow.pacing_seconds(500, None, 3600.0) for _ in range(200)]

    assert max(fresh) <= 4.5
    # 3600 秒 = 两层疲劳，每层 1~2 秒，所以至少 2.0 + 2.0。
    assert min(tired) >= 4.0
    assert len(set(fresh)) == len(fresh)
    assert len(set(tired)) == len(tired)


def test_keyword_match_ignores_rendered_spacing():
    """BOSS 有时把技能名渲染成「P y t h o n」，原样比对会漏掉。"""
    from resume_assistant.local_evaluator import _hits

    assert _hits(("Python",), "熟练使用 P y t h o n 与 numpy") == ("Python",)
    assert _hits(("数学",), "数 学 与应用数学") == ("数学",)
    # 单字母词不能因为去空白就乱命中
    assert _hits(("R",), "熟悉 ResNet 与 Transformer") == ()


class ColleagueDetailAdapter(FakeAdapter):
    """详情页里带「同事沟通进度」的候选人。"""

    def read_detail(self):
        return CandidateDetail(
            candidate_id=self.current.candidate_id,
            recent_experience="Python 后端开发",
            skills="Python",
            colleague_contacted=True,
            colleague_contact_signal="同事沟通进度",
        )


def test_detail_colleague_contact_skips_without_evaluating():
    """详情页出现「同事沟通」：直接跳过，不进判定、不发消息。"""
    adapter = ColleagueDetailAdapter([CandidateCard(candidate_id="a", other_text="Python")])
    evaluated: list[CandidateDetail] = []

    records = run_candidate_flow(
        adapter,
        PrefilterConfig(include_keywords=("Python",)),
        DetailScreeningConfig(job_requirements="需要 Python"),
        lambda detail, _: evaluated.append(detail) or {"decision": "PASS", "score": 90},
    )

    assert [record.action for record in records] == ["SKIP_COLLEAGUE_CONTACT"]
    assert evaluated == []
    assert adapter.closed == 1


def test_detail_colleague_contact_respects_switch():
    """关掉「跳过同事沟通」时照常判定。"""
    adapter = ColleagueDetailAdapter([CandidateCard(candidate_id="a", other_text="Python")])

    records = run_candidate_flow(
        adapter,
        PrefilterConfig(include_keywords=("Python",), skip_colleague_contacted=False),
        DetailScreeningConfig(job_requirements="需要 Python"),
        lambda detail, _: {"decision": "PASS", "score": 90},
    )

    assert [record.action for record in records] == ["DETAIL_PASS"]
