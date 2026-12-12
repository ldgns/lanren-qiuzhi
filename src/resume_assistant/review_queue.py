from __future__ import annotations

import csv
from datetime import datetime
from pathlib import Path
from typing import Any, Iterable

from .candidate_flow import ScreeningRecord


QUEUE_COLUMNS = (
    "timestamp",
    "candidate_id",
    "candidate_name",
    "card_decision",
    "detail_decision",
    "score",
    "confidence",
    "reason",
    "evidence",
    "missing",
    "ai_decision",
    "ai_reason",
    "ai_evidence",
    "ai_missing",
    "user_decision",
    "greeting_status",
    "followup_status",
)

AI_QUEUE_COLUMNS = ("ai_decision", "ai_reason", "ai_evidence", "ai_missing")

_APPROVED_VALUES = {"合适", "适合", "通过", "同意", "确定", "确认", "yes", "y", "approve", "approved"}


def _clean(value: Any) -> str:
    return str(value or "").strip()


def _existing_rows(path: Path) -> dict[str, dict[str, str]]:
    if not path.exists():
        return {}
    try:
        with path.open(encoding="utf-8-sig", newline="") as handle:
            rows = list(csv.DictReader(handle))
    except (OSError, UnicodeError, csv.Error):
        return {}
    return {
        _clean(row.get("candidate_id")): row
        for row in rows
        if _clean(row.get("candidate_id"))
    }


def _row_from_record(record: ScreeningRecord, old: dict[str, str] | None) -> dict[str, str]:
    result = record.ai_result
    old = old or {}
    return {
        "timestamp": datetime.now().astimezone().isoformat(timespec="seconds"),
        "candidate_id": record.candidate_id,
        "candidate_name": record.card.candidate_name,
        "card_decision": record.prefilter.decision,
        "detail_decision": result.decision if result else "",
        "score": str(result.score) if result and result.score is not None else "",
        "confidence": str(result.confidence) if result and result.confidence is not None else "",
        "reason": result.reason if result else record.prefilter.reason,
        "evidence": "；".join(result.evidence) if result else "",
        "missing": "；".join(result.missing) if result else "",
        "user_decision": _clean(old.get("user_decision")),
        "greeting_status": _clean(old.get("greeting_status")) or "NOT_READY",
        "followup_status": _clean(old.get("followup_status")) or "NOT_READY",
        # AI conclusions from earlier runs survive a new screening pass;
        # refresh them with ai-sync after new AI results arrive.
        "ai_decision": _clean(old.get("ai_decision")),
        "ai_reason": _clean(old.get("ai_reason")),
        "ai_evidence": _clean(old.get("ai_evidence")),
        "ai_missing": _clean(old.get("ai_missing")),
    }


#: 审核表保留的最大行数。再往前的老记录直接裁掉——它只是待办清单，
#: 完整审计在 screening_log.csv 里。
QUEUE_KEEP_ROWS = 300


def write_review_queue(
    path: str | Path,
    records: Iterable[ScreeningRecord],
    *,
    keep: int | None = None,
) -> Path:
    """Write human-review rows, accumulating instead of replacing.

    以前每轮都会整表重写，上一轮还没看的人就消失了。现在按候选人 ID 合并：
    本轮的人排在最前面，历史行保留在后面，超过 ``keep`` 行再裁掉最旧的。
    """

    destination = Path(path)
    destination.parent.mkdir(parents=True, exist_ok=True)
    old_rows = _existing_rows(destination)
    rows = []
    fresh_ids: set[str] = set()
    for record in records:
        # 自动打招呼开启后 action 会变成 DETAIL_PASS_GREETED /
        # DETAIL_PASS_GREET_FAILED / DETAIL_PASS_GREET_SKIPPED，仍然属于
        # "详情通过"，不能因为精确匹配 DETAIL_PASS 就把这一整类人从审核表里丢掉。
        if not (
            str(record.action).startswith("DETAIL_PASS")
            or record.action == "DETAIL_REVIEW"
        ):
            continue
        rows.append(_row_from_record(record, old_rows.get(record.candidate_id)))
        fresh_ids.add(record.candidate_id)

    # 本轮没有出现的老行原样保留（人工填过的列也都在里面）。
    rows.extend(row for cid, row in old_rows.items() if cid not in fresh_ids)
    limit = QUEUE_KEEP_ROWS if keep is None else max(1, keep)
    rows = rows[:limit]

    def write_to(target: Path) -> Path:
        with target.open("w", encoding="utf-8-sig", newline="") as handle:
            writer = csv.DictWriter(handle, fieldnames=QUEUE_COLUMNS)
            writer.writeheader()
            writer.writerows(rows)
        return target

    try:
        return write_to(destination)
    except PermissionError:
        # Excel or another viewer may keep the source CSV open. Preserve this
        # run in a sidecar file so the screening result is still reviewable.
        fallback = destination.with_name(f"{destination.stem}_pending{destination.suffix}")
        write_to(fallback)
        return fallback


def load_approved_rows(path: str | Path) -> list[dict[str, str]]:
    destination = Path(path)
    if not destination.exists():
        return []
    with destination.open(encoding="utf-8-sig", newline="") as handle:
        rows = list(csv.DictReader(handle))
    return [
        row
        for row in rows
        if _clean(row.get("user_decision")).casefold() in _APPROVED_VALUES
        and _clean(row.get("greeting_status")) not in {"CONFIRMED_SENT", "SKIPPED"}
    ]


def update_queue_row(path: str | Path, candidate_id: str, **updates: Any) -> bool:
    """Update a human-review row after the user confirms an action."""

    destination = Path(path)
    if not destination.exists() or not candidate_id:
        return False
    with destination.open(encoding="utf-8-sig", newline="") as handle:
        rows = list(csv.DictReader(handle))
    target = next(
        (row for row in rows if _clean(row.get("candidate_id")) == candidate_id),
        None,
    )
    if target is None:
        return False
    for key, value in updates.items():
        if key not in QUEUE_COLUMNS:
            raise ValueError(f"unsupported review queue field: {key}")
        target[key] = _clean(value)
    with destination.open("w", encoding="utf-8-sig", newline="") as handle:
        writer = csv.DictWriter(handle, fieldnames=QUEUE_COLUMNS)
        writer.writeheader()
        writer.writerows({key: row.get(key, "") for key in QUEUE_COLUMNS} for row in rows)
    return True


def apply_ai_results(path: str | Path, jobs: Iterable[dict]) -> dict:
    """Write finished AI conclusions back into the human-review queue.

    ``jobs`` yields dicts with ``candidate_id`` and ``result`` (the validated
    PASS / REVIEW / REJECT payload). Rows are matched by candidate_id; the
    user's own decisions and send statuses are never touched.
    """

    destination = Path(path)
    if not destination.exists():
        raise ValueError(f"审核队列不存在，请先运行筛选生成：{destination}")
    with destination.open(encoding="utf-8-sig", newline="") as handle:
        reader = csv.DictReader(handle)
        rows = list(reader)
        existing_columns = tuple(reader.fieldnames or ())
    for column in AI_QUEUE_COLUMNS:
        if column not in existing_columns:
            # Older queues lack the ai_* columns; a fresh header rewrite below
            # adds them while keeping every existing value.
            break
    by_id = {
        _clean(row.get("candidate_id")): row
        for row in rows
        if _clean(row.get("candidate_id"))
    }
    updated = []
    unmatched = []
    for job in jobs:
        candidate_id = _clean(job.get("candidate_id"))
        result = job.get("result") or {}
        if not candidate_id or not isinstance(result, dict):
            continue
        row = by_id.get(candidate_id)
        if row is None:
            unmatched.append(candidate_id)
            continue
        row["ai_decision"] = _clean(result.get("decision"))
        row["ai_reason"] = _clean(result.get("reason"))
        row["ai_evidence"] = "；".join(str(v) for v in result.get("evidence", []) if str(v).strip())
        row["ai_missing"] = "；".join(str(v) for v in result.get("missing", []) if str(v).strip())
        if row not in updated:
            updated.append(row)
    merged_columns = QUEUE_COLUMNS
    with destination.open("w", encoding="utf-8-sig", newline="") as handle:
        writer = csv.DictWriter(handle, fieldnames=merged_columns)
        writer.writeheader()
        writer.writerows({key: row.get(key, "") for key in merged_columns} for row in rows)
    return {
        "updated": len(updated),
        "unmatched": unmatched,
        "queue_path": str(destination),
    }

