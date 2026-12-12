import csv
import tempfile
from pathlib import Path

from resume_assistant.audit_log import (
    append_screening_log,
    new_log_row,
    update_latest_screening_log,
)


def test_audit_log_writes_status_columns_and_rows():
    with tempfile.TemporaryDirectory() as directory:
        path = Path(directory) / "screening_log.csv"
        append_screening_log(
            path,
            new_log_row(
                candidate_id="candidate-1",
                card_decision="OPEN_DETAIL",
                detail_decision="PASS",
                greeting_attempted=True,
                greeting_sent=False,
                greeting_status="MANUAL_APPROVAL_REQUIRED",
                reason="岗位相关经历充分",
                duration_seconds=1.25,
            ),
        )
        with path.open(encoding="utf-8-sig", newline="") as handle:
            rows = list(csv.DictReader(handle))
        assert rows[0]["greeting_sent"] == "否"
        assert rows[0]["detail_decision"] == "PASS"
        assert rows[0]["duration_seconds"] == "1.25"
        assert update_latest_screening_log(
            path,
            "candidate-1",
            greeting_attempted=True,
            greeting_status="CONFIRMED",
            greeting_sent=True,
        ) is True
        with path.open(encoding="utf-8-sig", newline="") as handle:
            updated = list(csv.DictReader(handle))
        assert updated[0]["greeting_sent"] == "是"
        assert updated[0]["greeting_status"] == "CONFIRMED"
