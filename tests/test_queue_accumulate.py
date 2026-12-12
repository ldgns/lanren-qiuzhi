"""审核表要累积，不能每轮把上一轮还没看的人冲掉。"""
import csv

from resume_assistant.candidate_flow import ScreeningRecord
from resume_assistant.detail_screening import CandidateDetail, DetailScreeningResult
from resume_assistant.prefilter import CandidateCard, PrefilterResult
from resume_assistant.review_queue import write_review_queue


def _record(candidate_id, name):
    return ScreeningRecord(
        candidate_id=candidate_id,
        card=CandidateCard(candidate_id=candidate_id, candidate_name=name),
        prefilter=PrefilterResult("OPEN_DETAIL", reason="命中"),
        detail=CandidateDetail(candidate_id=candidate_id, major="数学"),
        ai_result=DetailScreeningResult(decision="PASS", reason="本地判断"),
        action="DETAIL_PASS",
        duration_seconds=1.0,
    )


def _ids(path):
    with path.open(encoding="utf-8-sig", newline="") as handle:
        return [row["candidate_id"] for row in csv.DictReader(handle)]


def test_second_round_keeps_first_round_rows(tmp_path):
    path = tmp_path / "queue.csv"

    write_review_queue(path, [_record("a", "甲"), _record("b", "乙")])
    write_review_queue(path, [_record("c", "丙")])

    ids = _ids(path)
    assert "c" in ids          # 本轮排在最前
    assert "a" in ids and "b" in ids   # 上一轮的人还在


def test_same_candidate_is_not_duplicated(tmp_path):
    path = tmp_path / "queue.csv"

    write_review_queue(path, [_record("a", "甲")])
    write_review_queue(path, [_record("a", "甲")])

    assert _ids(path).count("a") == 1


def test_queue_caps_at_keep_rows(tmp_path):
    path = tmp_path / "queue.csv"

    write_review_queue(path, [_record(f"old{i}", f"老{i}") for i in range(10)])
    write_review_queue(path, [_record("new", "新")], keep=5)

    ids = _ids(path)
    assert len(ids) == 5
    assert ids[0] == "new"
