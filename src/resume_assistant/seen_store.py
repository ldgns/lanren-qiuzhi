"""记录「这个人看过没有」，用于暂停后断点续跑。

只存最少的信息：候选人 ID、姓名、结论、看的时间。它的唯一用途是重新开跑时
跳过已经处理过的人，所以过一段时间就该清掉，不做长期台账。
"""
from __future__ import annotations

import sqlite3
import time
from pathlib import Path


class SeenStore:
    def __init__(self, path: str | Path):
        self.path = Path(path).resolve()
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with self._connect() as db:
            db.execute(
                """
                CREATE TABLE IF NOT EXISTS seen_candidates (
                    candidate_id TEXT PRIMARY KEY,
                    name TEXT DEFAULT '',
                    decision TEXT DEFAULT '',
                    seen_at REAL NOT NULL
                )
                """
            )

    def _connect(self) -> sqlite3.Connection:
        connection = sqlite3.connect(self.path, timeout=5)
        connection.row_factory = sqlite3.Row
        return connection

    def load(self, days: int = 14) -> set[str]:
        """最近 N 天内看过的人。超出窗口的视为没看过，可以重新处理。"""
        cutoff = time.time() - max(1, days) * 86400
        with self._connect() as db:
            rows = db.execute(
                "SELECT candidate_id FROM seen_candidates WHERE seen_at >= ?", (cutoff,)
            ).fetchall()
        return {str(row["candidate_id"]) for row in rows}

    def mark(self, candidate_id: str, name: str = "", decision: str = "") -> None:
        if not candidate_id:
            return
        with self._connect() as db:
            db.execute(
                """
                INSERT INTO seen_candidates (candidate_id, name, decision, seen_at)
                VALUES (?, ?, ?, ?)
                ON CONFLICT(candidate_id) DO UPDATE SET
                    name=excluded.name,
                    decision=excluded.decision,
                    seen_at=excluded.seen_at
                """,
                (candidate_id, name[:80], decision[:20], time.time()),
            )

    def prune(self, days: int = 14) -> int:
        cutoff = time.time() - max(1, days) * 86400
        with self._connect() as db:
            cursor = db.execute("DELETE FROM seen_candidates WHERE seen_at < ?", (cutoff,))
            return cursor.rowcount or 0

    def count(self) -> int:
        with self._connect() as db:
            return int(db.execute("SELECT count(*) FROM seen_candidates").fetchone()[0])
