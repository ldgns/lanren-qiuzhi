"""自动打招呼改变 action 之后，下游不能把这些人丢掉。

`candidate_flow._maybe_greet` 会把 PASS 改写成 ``DETAIL_PASS_GREETED`` /
``DETAIL_PASS_GREET_FAILED`` / ``DETAIL_PASS_GREET_SKIPPED``。入库与写审核表
两处原来都精确匹配 ``DETAIL_PASS``，一旦打开自动发送，这些人就会静默消失。
"""
import csv

from resume_assistant.ai_queue import AIQueue
from resume_assistant.candidate_flow import ScreeningRecord
from resume_assistant.detail_screening import (
    CandidateDetail,
    DetailScreeningConfig,
    DetailScreeningResult,
)
from resume_assistant.prefilter import CandidateCard, PrefilterResult
from resume_assistant.review_queue import write_review_queue


def _record(candidate_id: str, action: str, decision: str = "PASS") -> ScreeningRecord:
    return ScreeningRecord(
        candidate_id=candidate_id,
        card=CandidateCard(
            candidate_id=candidate_id, candidate_name=f"候选人{candidate_id}", other_text="Python"
        ),
        prefilter=PrefilterResult("OPEN_DETAIL", reason="命中卡片关键词"),
        detail=CandidateDetail(
            candidate_id=candidate_id,
            school="示例大学",
            major="数学与应用数学",
            education="硕士",
            skills="Python",
        ),
        ai_result=DetailScreeningResult(decision=decision, reason="本地判断"),
        action=action,
        duration_seconds=1.0,
    )


def test_greeted_pass_still_enters_ai_queue(tmp_path):
    queue = AIQueue(tmp_path / "queue.sqlite3")

    saved = queue.enqueue_record(
        _record("c1", "DETAIL_PASS_GREETED"), DetailScreeningConfig(job_requirements="JD")
    )

    assert saved is not None
    assert queue.stats()["pending"] == 1


def test_plain_pass_enters_ai_queue(tmp_path):
    queue = AIQueue(tmp_path / "queue.sqlite3")

    saved = queue.enqueue_record(
        _record("c2", "DETAIL_PASS"), DetailScreeningConfig(job_requirements="JD")
    )

    assert saved is not None


def test_reject_never_enters_ai_queue(tmp_path):
    queue = AIQueue(tmp_path / "queue.sqlite3")

    saved = queue.enqueue_record(
        _record("c3", "DETAIL_REJECT", decision="REJECT"),
        DetailScreeningConfig(job_requirements="JD"),
    )

    assert saved is None


def test_review_queue_keeps_greeted_and_failed_rows(tmp_path):
    path = tmp_path / "review_queue.csv"

    write_review_queue(
        path,
        [
            _record("a", "DETAIL_PASS_GREETED"),
            _record("b", "DETAIL_PASS_GREET_FAILED"),
            _record("c", "DETAIL_PASS_GREET_SKIPPED"),
            _record("d", "DETAIL_REJECT", decision="REJECT"),
        ],
    )

    with path.open(encoding="utf-8-sig", newline="") as handle:
        ids = [row["candidate_id"] for row in csv.DictReader(handle)]

    assert "a" in ids and "b" in ids and "c" in ids
    assert "d" not in ids
