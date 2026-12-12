"""岗位落库：抓到的岗位、AI 的判断、投递状态都放这一张表。

设计上只做「存取」，不做判断——判断由 AI 队列那边做，这里负责把结果留住。
表在第一次访问时自动建好，不需要单独跑迁移。
"""

from __future__ import annotations

import json
import sqlite3
import time
from contextlib import closing
from pathlib import Path
from typing import Any

TABLE = "job_applications"

#: 抓到了但还没判断 / 判断完等投 / 已投 / 决定不投
STATUSES = ("new", "queued", "applied", "skipped")

#: 与 ai_screening_v3.md 的四档一致
MATCH_LEVELS = ("PERFECT", "COMPREHENSIVE", "UNCERTAIN", "UNFIT")

_SCHEMA = f"""
CREATE TABLE IF NOT EXISTS {TABLE} (
    id            INTEGER PRIMARY KEY AUTOINCREMENT,
    job_id        TEXT UNIQUE NOT NULL,
    platform      TEXT NOT NULL DEFAULT 'boss',
    title         TEXT NOT NULL DEFAULT '',
    company       TEXT NOT NULL DEFAULT '',
    salary        TEXT NOT NULL DEFAULT '',
    location      TEXT NOT NULL DEFAULT '',
    experience    TEXT NOT NULL DEFAULT '',
    degree        TEXT NOT NULL DEFAULT '',
    tags          TEXT NOT NULL DEFAULT '[]',
    jd_text       TEXT NOT NULL DEFAULT '',
    job_url       TEXT NOT NULL DEFAULT '',
    hr_name       TEXT NOT NULL DEFAULT '',
    company_info  TEXT NOT NULL DEFAULT '{{}}',
    match_level   TEXT NOT NULL DEFAULT '',
    decision      TEXT NOT NULL DEFAULT '',
    reason        TEXT NOT NULL DEFAULT '',
    dimensions    TEXT NOT NULL DEFAULT '{{}}',
    evidence      TEXT NOT NULL DEFAULT '[]',
    missing       TEXT NOT NULL DEFAULT '[]',
    suggestion    TEXT NOT NULL DEFAULT '',
    status        TEXT NOT NULL DEFAULT 'new',
    applied_at    TEXT NOT NULL DEFAULT '',
    created_at    TEXT NOT NULL,
    updated_at    TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_{TABLE}_status ON {TABLE}(status);
CREATE INDEX IF NOT EXISTS idx_{TABLE}_level ON {TABLE}(match_level);
"""

#: 允许页面直接改的字段（其余只由抓取/判断写入）
_EDITABLE = {"status", "suggestion", "match_level", "decision", "reason",
             "dimensions", "evidence", "missing"}

_OBJECT_FIELDS = {"company_info", "dimensions", "verdict_details"}
_JSON_FIELDS = _OBJECT_FIELDS | {"tags", "evidence", "missing"}
_VERDICT_DETAILS = (
    "match_score", "review_reasons", "employment", "is_major_company",
    "application_rules", "company_review", "sources", "skill_gaps",
    "resume_optimization", "first_contact_requires_review", "work_hours", "career_reference", "reference_only",
    "resume_gaps", "entry_requirements", "salary_and_conditions",
)
_SNAPSHOT_FIELDS = (
    "job_id", "platform", "title", "company", "salary", "location",
    "experience", "degree", "tags", "jd_text", "job_url", "hr_name",
)
_ADDED_COLUMNS = {
    "verdict_details": "TEXT NOT NULL DEFAULT '{}'",
    "contact_status": "TEXT NOT NULL DEFAULT ''",
    "contacted_at": "TEXT NOT NULL DEFAULT ''",
    "contact_note": "TEXT NOT NULL DEFAULT ''",
    "application_confirmed": "INTEGER NOT NULL DEFAULT 0",
    "status_manually_set": "INTEGER NOT NULL DEFAULT 0",
    "resume_analysis_id": "TEXT NOT NULL DEFAULT ''",
    "resume_filename": "TEXT NOT NULL DEFAULT ''",
    "scraped_at": "TEXT NOT NULL DEFAULT ''",
}


def db_path(root: Path) -> Path:
    return root / "data" / "resume_assistant.sqlite3"


def _connect(path: Path) -> sqlite3.Connection:
    path.parent.mkdir(parents=True, exist_ok=True)
    con = sqlite3.connect(str(path), timeout=20)
    con.row_factory = sqlite3.Row
    ensure_schema(con)
    return con


def ensure_schema(con: sqlite3.Connection) -> None:
    """建表和迁移都在调用方开始写事务之前完成。"""
    con.executescript(_SCHEMA)
    columns = {row[1] for row in con.execute(f"PRAGMA table_info({TABLE})")}
    if _ADDED_COLUMNS.keys() <= columns:
        return
    with con:
        con.execute("BEGIN IMMEDIATE")
        # 等锁期间，另一个进程可能已经完成了迁移。
        columns = {row[1] for row in con.execute(f"PRAGMA table_info({TABLE})")}
        for name, definition in _ADDED_COLUMNS.items():
            if name not in columns:
                con.execute(f"ALTER TABLE {TABLE} ADD COLUMN {name} {definition}")
        if "scraped_at" not in columns:
            _backfill_scraped_at(con, allow_queue_time=True)


def _backfill_scraped_at(
    con: sqlite3.Connection, *, job_id: str | None = None, allow_queue_time: bool = False,
) -> None:
    if not con.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='job_tasks'").fetchone():
        return
    sql = f"""
        SELECT jobs.job_id, jobs.jd_text, tasks.snapshot, tasks.created_at
        FROM {TABLE} AS jobs JOIN job_tasks AS tasks ON tasks.job_id = jobs.job_id
        WHERE jobs.scraped_at = '' AND jobs.jd_text <> '' AND tasks.status = 'judged'
    """
    params = ()
    if job_id is not None:
        sql += " AND jobs.job_id = ?"
        params = (job_id,)
    rows = con.execute(sql, params).fetchall()
    for stored_job_id, jd_text, raw, enqueued_at in rows:
        try:
            snapshot = json.loads(raw)
        except (TypeError, ValueError):
            continue
        if not isinstance(snapshot, dict) or snapshot.get("jd_text") != jd_text:
            continue
        scraped_at = snapshot.get("scraped_at")
        if not isinstance(scraped_at, str) or not scraped_at:
            # 历史脚本读完 JD 后马上入队，因此首次入队时间能追溯到这次抓取。
            if not allow_queue_time or not isinstance(enqueued_at, (int, float)) or enqueued_at <= 0:
                continue
            try:
                scraped_at = time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(enqueued_at))
            except (OSError, OverflowError, ValueError):
                continue
        con.execute(
            f"UPDATE {TABLE} SET scraped_at = ? WHERE job_id = ? AND jd_text = ? AND scraped_at = ''",
            (scraped_at, stored_job_id, jd_text),
        )


def _now() -> str:
    return time.strftime("%Y-%m-%d %H:%M:%S")


def _decode(row: sqlite3.Row) -> dict[str, Any]:
    item = dict(row)
    item.pop("status_manually_set", None)
    for key in _JSON_FIELDS:
        raw = item.get(key)
        empty = {} if key in _OBJECT_FIELDS else []
        try:
            item[key] = json.loads(raw) if raw else empty
        except (TypeError, ValueError):
            item[key] = empty
    details = item.pop("verdict_details", {})
    if isinstance(details, dict):
        item.update({key: details[key] for key in _VERDICT_DETAILS if key in details})
    return item


def upsert_verdict(
    con: sqlite3.Connection, job: dict[str, Any], verdict: dict[str, Any],
    *, only_if_missing: bool = False,
) -> None:
    """把判定写入列表，由调用方提交事务，保留已有沟通和人工投递状态。"""
    level = verdict["level"]
    now = _now()
    fields = {
        **{key: job[key] for key in _SNAPSHOT_FIELDS if key in job},
        **{key: verdict[key] for key in ("decision", "reason", "dimensions", "evidence",
                                        "missing", "suggestion") if key in verdict},
        "match_level": level,
        "status": "skipped" if level == "UNFIT" or verdict.get("reference_only") else "queued",
        "verdict_details": {key: verdict[key] for key in _VERDICT_DETAILS if key in verdict},
        "created_at": now,
        "updated_at": now,
    }
    analysis_id = job.get("resume_analysis_id")
    if isinstance(analysis_id, str) and analysis_id.strip():
        filename = job.get("resume_filename")
        fields.update(resume_analysis_id=analysis_id.strip(),
                      resume_filename=filename.strip() if isinstance(filename, str) else "")
    scraped_at = job.get("scraped_at")
    if isinstance(scraped_at, str) and scraped_at:
        fields["scraped_at"] = scraped_at
    for key in _JSON_FIELDS & fields.keys():
        fields[key] = json.dumps(fields[key], ensure_ascii=False)
    columns = ", ".join(fields)
    placeholders = ", ".join("?" for _ in fields)
    conflict = "DO NOTHING"
    if only_if_missing:
        if "scraped_at" in fields:
            conflict = (f"DO UPDATE SET scraped_at = excluded.scraped_at "
                        f"WHERE excluded.scraped_at > {TABLE}.scraped_at")
    else:
        updates = [f"{key} = excluded.{key}" for key in fields
                   if key not in {"job_id", "status", "created_at", "resume_filename", "scraped_at"}]
        updates.append(f"""
            status = CASE
                WHEN {TABLE}.status_manually_set = 1 OR {TABLE}.status = 'applied'
                     OR ({TABLE}.status = 'skipped' AND {TABLE}.match_level <> 'UNFIT'
                         AND COALESCE(json_extract(nullif({TABLE}.verdict_details, ''), '$.reference_only'), 0) = 0)
                THEN {TABLE}.status ELSE excluded.status
            END
        """)
        if "scraped_at" in fields:
            updates.append(f"scraped_at = max({TABLE}.scraped_at, excluded.scraped_at)")
        if "resume_filename" in fields:
            # 旧轮次可能只有分析 ID。仅在仍属同一份简历时保留已有文件名。
            updates.append(
                f"resume_filename = CASE WHEN excluded.resume_filename = '' "
                f"AND {TABLE}.resume_analysis_id = excluded.resume_analysis_id "
                f"THEN {TABLE}.resume_filename ELSE excluded.resume_filename END"
            )
        conflict = "DO UPDATE SET " + ", ".join(updates)
    con.execute(
        f"INSERT INTO {TABLE} ({columns}) VALUES ({placeholders}) "
        f"ON CONFLICT(job_id) {conflict}",
        list(fields.values()),
    )


def persist_missing_verdict(root: Path, job: dict[str, Any], verdict: dict[str, Any]) -> None:
    """补写历史判定缺失的岗位，或只更新已有岗位的最近抓取时间。"""
    with closing(_connect(db_path(root))) as con, con:
        upsert_verdict(con, job, verdict, only_if_missing=True)


def reserve_contact(root: Path, job_id: str) -> bool:
    """点按钮前占位，进程中断后也不会把未知结果当成从未尝试。"""
    with closing(_connect(db_path(root))) as con, con:
        updated = con.execute(
            f"""UPDATE {TABLE} SET contact_status = 'unverified', contact_note = ?, updated_at = ?
                WHERE job_id = ? AND status IN ('new', 'queued')
                  AND contact_status IN ('', 'pending')""",
            ("首次沟通结果待核实，请查看岗位原页。", _now(), job_id),
        )
        return updated.rowcount == 1


def record_contact(
    root: Path, job_id: str, status: str, note: str = "", *, confirmed_now: bool = False,
) -> None:
    """记录浏览器回执，单独更新沟通字段。"""
    if status not in {"pending", "unverified", "contacted"}:
        raise ValueError(f"无效的沟通状态：{status}")
    now = _now()
    with closing(_connect(db_path(root))) as con, con:
        con.execute(
            f"""UPDATE {TABLE} SET contact_status = ?, contact_note = ?, updated_at = ?,
                       contacted_at = CASE WHEN ? THEN ? ELSE contacted_at END
                WHERE job_id = ? AND (contact_status = 'unverified' OR
                    (contact_status = 'contacted' AND ? = 'contacted'))""",
            (status, note, now, confirmed_now, now, job_id, status),
        )


def upsert(root: Path, payload: dict[str, Any]) -> dict[str, Any]:
    """按 job_id 新增或更新；已有记录的判断结果不会被空值冲掉。"""
    job_id = str(payload.get("job_id") or "").strip()
    if not job_id:
        raise ValueError("job_id 不能为空")

    con = _connect(db_path(root))
    try:
        now = _now()
        existing = con.execute(f"SELECT * FROM {TABLE} WHERE job_id = ?", (job_id,)).fetchone()
        data = dict(payload)
        for key in _JSON_FIELDS:
            if key in data and not isinstance(data[key], str):
                data[key] = json.dumps(data[key], ensure_ascii=False)

        if existing is None:
            data.setdefault("created_at", now)
            data["updated_at"] = now
            cols = [k for k in data if k]
            placeholders = ", ".join("?" for _ in cols)
            con.execute(
                f"INSERT INTO {TABLE} ({', '.join(cols)}) VALUES ({placeholders})",
                [data[c] for c in cols],
            )
        else:
            # 只覆盖传进来的字段，避免一次局部更新把 JD、判断结果清空
            fields = [k for k in data if k in _ALL_COLUMNS and k not in ("id", "job_id", "created_at")]
            if fields:
                assignment = ", ".join(f"{k} = ?" for k in fields)
                con.execute(
                    f"UPDATE {TABLE} SET {assignment}, updated_at = ? WHERE job_id = ?",
                    [data[k] for k in fields] + [now, job_id],
                )
        con.commit()
        row = con.execute(f"SELECT * FROM {TABLE} WHERE job_id = ?", (job_id,)).fetchone()
        return _decode(row) if row else {}
    finally:
        con.close()


def list_jobs(root: Path, status: str = "", level: str = "", limit: int = 200, *,
              current_resume_id: str = "") -> list[dict[str, Any]]:
    con = _connect(db_path(root))
    try:
        # 旧进程可能在列已存在时只保存了任务快照。读取岗位时补回可核对的时间。
        with con:
            _backfill_scraped_at(con)
        sql = f"SELECT * FROM {TABLE}"
        where, args = [], []
        if status:
            where.append("status = ?")
            args.append(status)
        if level:
            where.append("match_level = ?")
            args.append(level)
        if where:
            sql += " WHERE " + " AND ".join(where)
        sql += " ORDER BY "
        if current_resume_id:
            sql += "CASE WHEN resume_analysis_id = ? THEN 0 ELSE 1 END, "
            args.append(current_resume_id)
        sql += "CASE status WHEN 'queued' THEN 0 WHEN 'new' THEN 1 WHEN 'applied' THEN 2 ELSE 3 END, updated_at DESC LIMIT ?"
        args.append(max(1, min(int(limit), 1000)))
        return [_decode(row) for row in con.execute(sql, args).fetchall()]
    finally:
        con.close()


def stats(root: Path, *, resume_analysis_id: str | None = None) -> dict[str, int]:
    con = _connect(db_path(root))
    try:
        out = {"total": 0, "queued": 0, "applied": 0, "skipped": 0, "new": 0,
               "contacted": 0, "formal_applied": 0}
        if resume_analysis_id == "":
            return out
        where, args = ("WHERE resume_analysis_id = ?", (resume_analysis_id,)) if resume_analysis_id else ("", ())
        for row in con.execute(f"""
            SELECT status, COUNT(*) AS n, SUM(contact_status = 'contacted') AS contacted,
                   SUM(status = 'applied' AND application_confirmed = 1) AS formal_applied
            FROM {TABLE} {where} GROUP BY status
        """, args):
            out[str(row["status"])] = int(row["n"])
            out["total"] += int(row["n"])
            out["contacted"] += int(row["contacted"])
            out["formal_applied"] += int(row["formal_applied"])
        return out
    finally:
        con.close()


def applied_today(root: Path, day: str | None = None) -> int:
    """今天已经投出去多少个，跨平台合计。

    按 ``applied_at`` 的日期前缀算，包含手动记录和其他脚本的投递，仅用于统计；
    自动发送上限按每次运行计算，不扣减这里的历史数量。
    """
    prefix = (day or _now()[:10]) + "%"
    with closing(_connect(db_path(root))) as con:
        row = con.execute(
            f"SELECT COUNT(*) AS n FROM {TABLE} WHERE status = 'applied' AND applied_at LIKE ?",
            (prefix,),
        ).fetchone()
    return int(row["n"] if row else 0)


def clear(root: Path) -> int:
    """清空岗位表，返回删除条数。"""
    con = _connect(db_path(root))
    try:
        count = con.execute(f"SELECT COUNT(*) FROM {TABLE}").fetchone()[0]
        con.execute(f"DELETE FROM {TABLE}")
        con.commit()
        return int(count)
    finally:
        con.close()


def get(root: Path, job_id: str) -> dict[str, Any] | None:
    con = _connect(db_path(root))
    try:
        with con:
            _backfill_scraped_at(con, job_id=job_id)
        row = con.execute(f"SELECT * FROM {TABLE} WHERE job_id = ?", (job_id,)).fetchone()
        return _decode(row) if row else None
    finally:
        con.close()


def update_fields(root: Path, job_id: str, patch: dict[str, Any]) -> dict[str, Any] | None:
    """只允许改白名单里的字段，避免页面随手写坏判断结果。"""
    fields = {k: v for k, v in patch.items() if k in _EDITABLE}
    if not fields:
        return get(root, job_id)

    if "status" in fields and fields["status"] not in STATUSES:
        raise ValueError(f"status 只能是 {', '.join(STATUSES)}")
    if "status" in fields:
        fields["status_manually_set"] = 1

    for key in _JSON_FIELDS & set(fields):
        if not isinstance(fields[key], str):
            fields[key] = json.dumps(fields[key], ensure_ascii=False)
    if fields.get("status") == "applied":
        fields.setdefault("applied_at", _now())
        fields["application_confirmed"] = 1

    con = _connect(db_path(root))
    try:
        assignment = ", ".join(f"{k} = ?" for k in fields)
        con.execute(
            f"UPDATE {TABLE} SET {assignment}, updated_at = ? WHERE job_id = ?",
            list(fields.values()) + [_now(), job_id],
        )
        con.commit()
        row = con.execute(f"SELECT * FROM {TABLE} WHERE job_id = ?", (job_id,)).fetchone()
        return _decode(row) if row else None
    finally:
        con.close()


#: 表里的全部列，供 upsert 判断哪些能写
_ALL_COLUMNS = {
    "id", "job_id", "platform", "title", "company", "salary", "location",
    "experience", "degree", "tags", "jd_text", "job_url", "hr_name",
    "company_info", "match_level", "decision", "reason", "dimensions",
    "evidence", "missing", "suggestion", "status", "applied_at",
    "created_at", "updated_at", *_ADDED_COLUMNS,
}
