"""跨次运行保存找岗搜索进度；不保存或复用岗位判定作为新搜索依据。"""

from __future__ import annotations

import hashlib
import json
import sqlite3
import time
from contextlib import closing
from pathlib import Path
from typing import Any

from . import job_store


def _connect(root: Path) -> sqlite3.Connection:
    path = job_store.db_path(root)
    # 全新安装或隔离运行时，岗位库尚未创建，data 目录也可能不存在。
    # 搜索进度不能依赖其他模块先初始化该目录。
    path.parent.mkdir(parents=True, exist_ok=True)
    db = sqlite3.connect(path, timeout=20)
    db.execute("""
        CREATE TABLE IF NOT EXISTS deliver_search_progress (
            session_key TEXT PRIMARY KEY,
            status TEXT NOT NULL,
            state TEXT NOT NULL,
            updated_at REAL NOT NULL
        )
    """)
    return db


def _session_material(
    config: dict[str, Any], queries: list[str], context: dict[str, Any], send_levels: list[str] | None,
) -> dict[str, Any]:
    return {
        "analysis_id": context.get("analysis_id", ""),
        "platform": config.get("platform", ""),
        "city": config.get("city", ""),
        "city_code": config.get("city_code", ""),
        "salary": config.get("salary", ""),
        "salary_min_k": config.get("salary_min_k"),
        "salary_max_k": config.get("salary_max_k"),
        "salary_tolerance": config.get("salary_tolerance"),
        "degree": config.get("degree", ""),
        "queries": queries,
        # 发送档位变化时重新扫一遍，避免跳过之前筛过但当时未获准发送的岗位。
        "auto_send_levels": send_levels or [],
    }


def _digest(material: dict[str, Any]) -> str:
    payload = json.dumps(material, sort_keys=True, ensure_ascii=False, separators=(",", ":"))
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


def _session_key(
    config: dict[str, Any], queries: list[str], context: dict[str, Any], send_levels: list[str] | None,
) -> str:
    """按简历、确认方向及搜索条件续搜，提示词文字版本单独留在轮次中。"""
    return _digest({
        **_session_material(config, queries, context, send_levels),
        "resume_analysis": context.get("resume_analysis", {}),
        "user_added_keywords": context.get("user_added_keywords", []),
        **{key: config.get(key, [] if key in {"directions", "keywords"} else "")
           for key in ("directions", "keywords", "combined_query", "work_schedule_preference")},
    })


def _legacy_progress(
    db: sqlite3.Connection, config: dict[str, Any], queries: list[str],
    context: dict[str, Any], send_levels: list[str] | None,
) -> tuple | None:
    """用历史轮次的固定条件核对旧游标，不凭词表猜测它属于哪份简历。"""
    key = _session_key(config, queries, context, send_levels)
    checked = set()
    newest = None

    def consider(candidate_config: dict[str, Any], candidate_context: dict[str, Any]) -> None:
        nonlocal newest
        if _session_key(candidate_config, queries, candidate_context, send_levels) != key:
            return
        legacy_key = _digest({
            **_session_material(candidate_config, queries, candidate_context, send_levels),
            "decision_version": candidate_context.get("decision_version", ""),
        })
        if legacy_key in checked:
            return
        checked.add(legacy_key)
        row = db.execute(
            "SELECT status, state, updated_at FROM deliver_search_progress WHERE session_key=?",
            (legacy_key,),
        ).fetchone()
        if row and (newest is None or row[2] > newest[2]):
            newest = row

    consider(config, context)
    if db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='deliver_runs'").fetchone():
        for (raw_context,) in db.execute("SELECT context FROM deliver_runs"):
            try:
                candidate = json.loads(raw_context)
            except (TypeError, ValueError):
                continue
            if isinstance(candidate, dict) and isinstance(candidate.get("config"), dict):
                consider(candidate["config"], candidate)
    return newest


class SearchProgress:
    """单一平台、单一搜索范围的可续搜游标。"""

    def __init__(self, root: Path, session_key: str, state: dict[str, Any], *, resumed: bool):
        self.root = root
        self.session_key = session_key
        self.state = state
        self.resumed = resumed
        self.state.setdefault("term_index", 0)
        self.state.setdefault("processed_job_ids", [])
        self.state.setdefault("term_levels", {})
        self._processed = set(self.state["processed_job_ids"])

    @classmethod
    def open(
        cls, root: Path, config: dict[str, Any], queries: list[str], context: dict[str, Any] | None,
        send_levels: list[str] | None = None,
    ) -> "SearchProgress | None":
        # 没有网页创建的简历分析上下文时无法安全判断是不是同一份简历，退回单次运行行为。
        if not context or not context.get("analysis_id") or not queries:
            return None
        key = _session_key(config, queries, context, send_levels)
        with closing(_connect(root)) as db, db:
            row = db.execute(
                "SELECT status, state FROM deliver_search_progress WHERE session_key=?", (key,),
            ).fetchone()
            if row is None and (legacy := _legacy_progress(db, config, queries, context, send_levels)):
                # 同时迁移 completed，避免复活更早的未完成进度。
                db.execute(
                    "INSERT INTO deliver_search_progress(session_key,status,state,updated_at) VALUES(?,?,?,?)",
                    (key, *legacy),
                )
                row = legacy[:2]
            if row and row[0] == "active":
                try:
                    state = json.loads(row[1])
                    term_index = int(state.get("term_index", 0)) if isinstance(state, dict) else -1
                except (TypeError, ValueError, json.JSONDecodeError):
                    state, term_index = {}, -1
                if isinstance(state, dict) and state.get("queries") == queries and 0 <= term_index < len(queries):
                    raw_ids = state.get("processed_job_ids", [])
                    state["processed_job_ids"] = [value for value in raw_ids if isinstance(value, str)] \
                        if isinstance(raw_ids, list) else []
                    raw_levels = state.get("term_levels", {})
                    if isinstance(raw_levels, dict):
                        state["term_levels"] = {
                            str(index): [level for level in values if isinstance(level, str)]
                            for index, values in raw_levels.items() if isinstance(values, list)
                        }
                    else:
                        state["term_levels"] = {}
                    state["term_index"] = term_index
                    return cls(root, key, state, resumed=True)
            # 上一轮搜索已走完全部词时，本次重新开一轮，重新发现新职位。
            state = {
                "queries": list(queries),
                "term_index": 0,
                "processed_job_ids": [],
                "term_levels": {},
            }
            db.execute(
                """INSERT INTO deliver_search_progress(session_key,status,state,updated_at)
                   VALUES(?, 'active', ?, ?)
                   ON CONFLICT(session_key) DO UPDATE SET
                       status='active', state=excluded.state, updated_at=excluded.updated_at""",
                (key, json.dumps(state, ensure_ascii=False), time.time()),
            )
        return cls(root, key, state, resumed=False)

    @property
    def term_index(self) -> int:
        return max(0, int(self.state.get("term_index", 0)))

    @property
    def processed_job_ids(self) -> set[str]:
        return set(self._processed)

    def is_processed(self, job_id: str) -> bool:
        return bool(job_id) and job_id in self._processed

    def levels_for(self, term_index: int) -> list[str]:
        values = self.state.get("term_levels", {}).get(str(term_index), [])
        return [str(value) for value in values if isinstance(value, str)]

    def advance(self, term_index: int) -> None:
        self.state["term_index"] = max(0, int(term_index))
        self._save()

    def mark_processed(self, job_id: str, level: str = "", *, term_index: int | None = None) -> None:
        if not job_id:
            return
        self._processed.add(job_id)
        self.state["processed_job_ids"] = sorted(self._processed)
        if level:
            index = self.term_index if term_index is None else max(0, int(term_index))
            bucket = self.state.setdefault("term_levels", {}).setdefault(str(index), [])
            bucket.append(level)
        self._save()

    def mark_complete(self) -> None:
        with closing(_connect(self.root)) as db, db:
            self.state["completed_at"] = time.time()
            db.execute(
                "UPDATE deliver_search_progress SET status='completed', state=?, updated_at=? WHERE session_key=?",
                (json.dumps(self.state, ensure_ascii=False), time.time(), self.session_key),
            )

    def _save(self) -> None:
        with closing(_connect(self.root)) as db, db:
            db.execute(
                "UPDATE deliver_search_progress SET state=?, updated_at=? WHERE session_key=?",
                (json.dumps(self.state, ensure_ascii=False), time.time(), self.session_key),
            )
