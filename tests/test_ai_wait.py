"""原地等 AI 结论：抽完不关弹窗、不切人，拿到 PASS 才打招呼。

对应招聘方的设计：判简历的 AI 在队列里标结论，脚本发现了再动作，
没收到结论就不往下切人。
"""
from resume_assistant.ai_queue import AIQueue
from resume_assistant.candidate_flow import run_candidate_flow
from resume_assistant.detail_screening import (
    AutoGreet,
    CandidateDetail,
    DetailScreeningConfig,
)
from resume_assistant.prefilter import CandidateCard, PrefilterConfig


class FakeAdapter:
    def __init__(self, cards):
        self.cards = list(cards)
        self.closed = 0
        self.current = None
        self.greeted = []
        self.events = []

    def visible_cards(self):
        return self.cards

    def open_detail(self, card):
        self.current = card
        self.events.append("open")

    def read_detail(self):
        return CandidateDetail(
            candidate_id=self.current.candidate_id,
            school="复旦大学",
            major="计算数学",
            education="博士",
            skills="Python",
        )

    def close_detail(self):
        self.closed += 1
        self.events.append("close")

    def greet(self, card, verify_seconds=8.0):
        self.greeted.append(card.candidate_id)
        self.events.append("greet")
        return {"sent": True, "state": "button_changed"}


def _config(require_ai=True):
    return DetailScreeningConfig(
        job_requirements="需要 Python",
        auto_greet=AutoGreet(enabled=True, require_ai=require_ai),
    )


def _run(adapter, waiter, require_ai=True):
    return run_candidate_flow(
        adapter,
        PrefilterConfig(include_keywords=("Python",)),
        _config(require_ai),
        lambda detail, _: {"decision": "PASS", "score": 90},
        ai_wait=waiter,
    )


def _card():
    return CandidateCard(candidate_id="c1", candidate_name="王某", other_text="Python 数学")


def test_ai_pass_triggers_greeting_before_closing():
    adapter = FakeAdapter([_card()])

    records = _run(adapter, lambda record: {"decision": "PASS", "evidence": ["Python"]})

    assert records[0].action == "DETAIL_PASS_GREETED"
    assert adapter.greeted == ["c1"]
    # 打招呼发生在关闭详情之前——人还在页面上。
    assert adapter.events.index("greet") < adapter.events.index("close")


def test_ai_reject_cancels_greeting():
    adapter = FakeAdapter([_card()])

    records = _run(adapter, lambda record: {"decision": "REJECT", "evidence": ["无 Python 项目"]})

    assert records[0].action == "DETAIL_REJECT"
    assert adapter.greeted == []


def test_no_verdict_means_no_greeting():
    adapter = FakeAdapter([_card()])

    records = _run(adapter, lambda record: None)

    assert records[0].action == "DETAIL_PASS_GREET_PENDING"
    assert adapter.greeted == []


def test_queue_result_lookup(tmp_path):
    queue = AIQueue(tmp_path / "q.sqlite3")
    assert queue.result_for(999) is None


def test_waits_for_real_queue_verdict(tmp_path):
    """真实队列的完整握手：入队 → 外部 AI 领取并回写 → 流程拿到结论再打招呼。"""
    import threading
    import time

    queue = AIQueue(tmp_path / "queue.sqlite3")

    def answer_after_delay(job_id):
        time.sleep(0.3)
        task = queue.claim("fake-ai", 30)
        assert task is not None
        queue.complete(
            task["job_id"],
            task["lease_token"],
            {"decision": "PASS", "reason": "有 Python 项目", "evidence": ["Python"], "missing": []},
        )

    def waiter(record):
        job_id, _ = queue.enqueue_record(record, _config())
        threading.Thread(target=answer_after_delay, args=(job_id,), daemon=True).start()
        deadline = time.time() + 5
        while time.time() < deadline:
            result = queue.result_for(job_id)
            if result is not None:
                return result
            time.sleep(0.05)
        return None

    adapter = FakeAdapter([_card()])
    records = _run(adapter, waiter)

    assert records[0].action == "DETAIL_PASS_GREETED"
    assert adapter.greeted == ["c1"]
