from __future__ import annotations

"""Small, local, Excel-friendly audit log for screening runs."""

import csv
from dataclasses import asdict, dataclass
from datetime import datetime
from pathlib import Path
from typing import Any


LOG_COLUMNS = (
    "timestamp",
    "candidate_id",
    "candidate_name",
    "card_decision",
    "detail_decision",
    "greeting_attempted",
    "greeting_sent",
    "greeting_status",
    "followup_attempted",
    "followup_sent",
    "followup_status",
    "reason",
    "evidence",
    "duration_seconds",
    "error",
)


def _yes_no(value: bool) -> str:
    return "是" if value else "否"


@dataclass(frozen=True)
class ScreeningLogRow:
    """One auditable candidate outcome; no password or session data is stored."""

    timestamp: str = ""
    candidate_id: str = ""
    candidate_name: str = ""
    card_decision: str = ""
    detail_decision: str = ""
    greeting_attempted: bool = False
    greeting_sent: bool = False
    greeting_status: str = "NOT_ATTEMPTED"
    followup_attempted: bool = False
    followup_sent: bool = False
    followup_status: str = "NOT_ATTEMPTED"
    reason: str = ""
    evidence: str = ""
    duration_seconds: float | None = None
    error: str = ""

    def to_csv_row(self) -> dict[str, Any]:
        raw = asdict(self)
        raw["greeting_attempted"] = _yes_no(self.greeting_attempted)
        raw["greeting_sent"] = _yes_no(self.greeting_sent)
        raw["followup_attempted"] = _yes_no(self.followup_attempted)
        raw["followup_sent"] = _yes_no(self.followup_sent)
        return {key: raw.get(key, "") for key in LOG_COLUMNS}


def new_log_row(**values: Any) -> ScreeningLogRow:
    """Create a row with a local ISO timestamp when one is not supplied."""

    values.setdefault(
        "timestamp",
        datetime.now().astimezone().isoformat(timespec="seconds"),
    )
    return ScreeningLogRow(**values)


def append_screening_log(path: str | Path, row: ScreeningLogRow) -> Path:
    """Append one row, creating a UTF-8 CSV with a stable header if needed."""

    destination = Path(path)
    destination.parent.mkdir(parents=True, exist_ok=True)
    needs_header = not destination.exists() or destination.stat().st_size == 0
    # Do not insert a UTF-8 BOM in the middle when a hand-created template
    # already exists without one.
    encoding = "utf-8-sig" if needs_header else "utf-8"
    with destination.open("a", encoding=encoding, newline="") as handle:
        writer = csv.DictWriter(handle, fieldnames=LOG_COLUMNS)
        if needs_header:
            writer.writeheader()
        writer.writerow(row.to_csv_row())
    return destination


def update_latest_screening_log(
    path: str | Path,
    candidate_id: str,
    **updates: Any,
) -> bool:
    """Update the latest row for a candidate after an explicit action.

    This keeps greeting and follow-up confirmation on the same audit row. If
    no screening row exists yet, the function returns ``False`` and leaves the
    file unchanged so callers cannot create an incomplete audit record by
    accident.
    """

    destination = Path(path)
    if not destination.exists() or not candidate_id:
        return False
    with destination.open(encoding="utf-8-sig", newline="") as handle:
        rows = list(csv.DictReader(handle))
    index = next(
        (position for position in range(len(rows) - 1, -1, -1)
         if rows[position].get("candidate_id", "") == candidate_id),
        None,
    )
    if index is None:
        return False
    allowed = set(LOG_COLUMNS) - {"timestamp", "candidate_id"}
    for key, value in updates.items():
        if key not in allowed:
            raise ValueError(f"unsupported audit field: {key}")
        if key in {"greeting_attempted", "greeting_sent", "followup_attempted", "followup_sent"}:
            rows[index][key] = _yes_no(bool(value))
        else:
            rows[index][key] = "" if value is None else str(value)
    with destination.open("w", encoding="utf-8-sig", newline="") as handle:
        writer = csv.DictWriter(handle, fieldnames=LOG_COLUMNS)
        writer.writeheader()
        writer.writerows({key: row.get(key, "") for key in LOG_COLUMNS} for row in rows)
    return True
