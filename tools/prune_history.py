#!/usr/bin/env python
"""清理过期的候选人历史记录，默认保留最近 7 天。

清理对象（均在 data/ 目录下）：
  seen.sqlite3              seen_candidates  去重表，删掉会影响"已处理"判断
  resume_assistant.sqlite3  ai_jobs / ai_events  AI 队列（默认全部是 pending）
  screening_log.csv         明细日志，保留表头

删除规则：按"日期"判断，保留 >= 今天-N 天 的记录。
例如今天是 11-02、N=7，则保留 10-26 起的全部记录，删除 10-25 及更早。

用法：
    python tools/prune_history.py               # 真删，保留 7 天
    python tools/prune_history.py --dry-run     # 只统计，不动数据
    python tools/prune_history.py --days 14     # 保留 14 天
    python tools/prune_history.py --no-vacuum   # 不回收数据库空间
"""

from __future__ import annotations

import argparse
import csv
import json
import os
import shutil
import sqlite3
import sys
from datetime import date, datetime, time, timedelta
from pathlib import Path

ROOT = Path(os.environ.get("RESUME_ASSISTANT_ROOT") or Path(__file__).resolve().parents[1])
DATA = ROOT / "data"
SEEN_DB = DATA / "seen.sqlite3"
APP_DB = DATA / "resume_assistant.sqlite3"
LOG_CSV = DATA / "screening_log.csv"


def _cutoff(days: int) -> tuple[date, float]:
    """返回截止日期与该日期 00:00 的时间戳。"""
    day = date.today() - timedelta(days=days)
    ts = datetime.combine(day, time.min).timestamp()
    return day, ts


KEEP_BACKUPS = 4


def _backup_dir() -> Path | None:
    """为本次清理建一个目录，只用来存放"被删掉的那部分记录"。"""
    stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
    dest = DATA / "backup" / f"prune-{stamp}"
    try:
        dest.mkdir(parents=True, exist_ok=True)
        _rotate_backups()
        return dest
    except OSError as exc:
        print(f"[警告] 备份目录创建失败：{exc}")
        return None


def _rotate_backups() -> None:
    """只保留最近 KEEP_BACKUPS 份清理备份，其余删除。"""
    root = DATA / "backup"
    if not root.is_dir():
        return
    items = sorted(
        (p for p in root.iterdir() if p.is_dir() and p.name.startswith("prune-")),
        key=lambda p: p.name,
    )
    for old in items[:-KEEP_BACKUPS]:
        shutil.rmtree(old, ignore_errors=True)


def _count_rows(db_path: Path, table: str, column: str, cutoff_ts: float) -> int:
    if not db_path.exists():
        return 0
    try:
        con = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True)
        try:
            return con.execute(
                f"SELECT COUNT(*) FROM {table} WHERE {column} < ?", (cutoff_ts,)
            ).fetchone()[0]
        finally:
            con.close()
    except sqlite3.Error:
        return 0


def _count_csv(cutoff_day: date) -> int:
    if not LOG_CSV.exists():
        return 0
    total = 0
    with LOG_CSV.open("r", encoding="utf-8", newline="") as fh:
        reader = csv.reader(fh)
        next(reader, None)
        for row in reader:
            if not row:
                continue
            ts = _parse_ts(row[0])
            if ts is not None and ts.date() < cutoff_day:
                total += 1
    return total


def _dump_rows(rows: list[sqlite3.Row], dest: Path, drop: tuple[str, ...] = ()) -> None:
    """把即将删除的行写成 JSONL，体积只有整库的百分之一量级。

    drop 里的字段不进导出——比如 ai_jobs.snapshot_json 是整份简历快照，
    留着纯占地方，出问题也只需知道"哪些人被动过"。
    """
    if not rows:
        return
    with dest.open("w", encoding="utf-8") as fh:
        for row in rows:
            item = {k: v for k, v in dict(row).items() if k not in drop}
            fh.write(json.dumps(item, ensure_ascii=False, default=str) + "\n")


def _prune_table(
    db_path: Path,
    table: str,
    column: str,
    cutoff_ts: float,
    dry_run: bool,
    where: str = "",
    backup_dir: Path | None = None,
    drop: tuple[str, ...] = (),
) -> tuple[int, int]:
    """删除表中 column < cutoff_ts 的记录，返回 (删除数, 剩余数)。"""
    if not db_path.exists():
        print(f"  {db_path.name}/{table}: 文件不存在，跳过")
        return 0, 0

    con = sqlite3.connect(str(db_path), timeout=20)
    con.row_factory = sqlite3.Row
    try:
        cond = f"{column} < ?" + (f" AND ({where})" if where else "")
        before = con.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0]
        if dry_run:
            removed = con.execute(f"SELECT COUNT(*) FROM {table} WHERE {cond}", (cutoff_ts,)).fetchone()[0]
            left = before - removed
        else:
            con.execute("BEGIN IMMEDIATE")
            removed = con.execute(f"SELECT COUNT(*) FROM {table} WHERE {cond}", (cutoff_ts,)).fetchone()[0]
            if removed and backup_dir is not None:
                _dump_rows(
                    con.execute(f"SELECT * FROM {table} WHERE {cond}", (cutoff_ts,)).fetchall(),
                    backup_dir / f"{table}.jsonl",
                    drop=drop,
                )
            if removed:
                con.execute(f"DELETE FROM {table} WHERE {cond}", (cutoff_ts,))
            con.commit()
            left = con.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0]
        return removed, left
    except sqlite3.Error as exc:
        print(f"  [错误] {table}: {exc}")
        return 0, -1
    finally:
        con.close()


def _prune_csv(cutoff_day: date, dry_run: bool, backup_dir: Path | None = None) -> tuple[int, int]:
    """保留 timestamp >= cutoff_day 的行，表头不动。"""
    if not LOG_CSV.exists():
        print("  screening_log.csv: 文件不存在，跳过")
        return 0, 0

    with LOG_CSV.open("r", encoding="utf-8", newline="") as fh:
        reader = csv.reader(fh)
        try:
            header = next(reader)
        except StopIteration:
            return 0, 0
        kept, dropped = [], []
        for row in reader:
            if not row:
                continue
            ts = _parse_ts(row[0])
            if ts is not None and ts.date() < cutoff_day:
                dropped.append(row)
            else:
                kept.append(row)

    if not dry_run and dropped:
        if backup_dir is not None:
            with (backup_dir / "screening_log.removed.csv").open(
                "w", encoding="utf-8", newline=""
            ) as fh:
                writer = csv.writer(fh)
                writer.writerow(header)
                writer.writerows(dropped)
        tmp = LOG_CSV.with_suffix(".csv.tmp")
        with tmp.open("w", encoding="utf-8", newline="") as fh:
            writer = csv.writer(fh)
            writer.writerow(header)
            writer.writerows(kept)
        os.replace(tmp, LOG_CSV)
    return len(dropped), len(kept)


def _parse_ts(text: str) -> datetime | None:
    try:
        return datetime.fromisoformat(text)
    except (TypeError, ValueError):
        return None


def _vacuum(db_path: Path) -> None:
    if not db_path.exists():
        return
    try:
        con = sqlite3.connect(str(db_path), timeout=20)
        con.execute("VACUUM")
        con.close()
        print(f"  {db_path.name}: 已回收空间，当前 {db_path.stat().st_size / 1048576:.1f} MB")
    except sqlite3.Error as exc:
        print(f"  {db_path.name}: 回收空间失败（可能有进程占用）{exc}")


def main() -> int:
    ap = argparse.ArgumentParser(description="清理 N 天前的候选人历史记录")
    ap.add_argument("--days", type=int, default=7, help="保留最近多少天，默认 7")
    ap.add_argument("--dry-run", action="store_true", help="只统计不删除")
    ap.add_argument("--no-vacuum", action="store_true", help="不回收数据库空间")
    ap.add_argument("--no-backup", action="store_true", help="不导出被删记录")
    args = ap.parse_args()

    if args.days < 1:
        print("--days 必须 >= 1")
        return 2

    cutoff_day, cutoff_ts = _cutoff(args.days)
    mode = "试运行（不删除）" if args.dry_run else "实际删除"
    print(f"数据目录: {DATA}")
    print(f"保留范围: {cutoff_day} 起（今天 {date.today()}，保留 {args.days} 天）")
    print(f"执行模式: {mode}\n")

    pending = (
        _count_rows(SEEN_DB, "seen_candidates", "seen_at", cutoff_ts)
        + _count_rows(APP_DB, "ai_events", "created_at", cutoff_ts)
        + _count_rows(APP_DB, "ai_jobs", "created_at", cutoff_ts)
        + _count_csv(cutoff_day)
    )
    if pending == 0:
        print("没有超过保留期的记录，无需清理。")
        return 0

    backup_dir = None
    if not args.dry_run and not args.no_backup:
        backup_dir = _backup_dir()
        if backup_dir is not None:
            print(f"被删记录将导出到: {backup_dir}\n")

    print("清理结果：")
    total = 0

    n, left = _prune_table(
        SEEN_DB, "seen_candidates", "seen_at", cutoff_ts, args.dry_run, backup_dir=backup_dir
    )
    total += n
    print(f"  seen_candidates   删除 {n:>6} 条，剩 {left:>6} 条")

    n, left = _prune_table(
        APP_DB, "ai_events", "created_at", cutoff_ts, args.dry_run, backup_dir=backup_dir
    )
    total += n
    print(f"  ai_events         删除 {n:>6} 条，剩 {left:>6} 条")

    n, left = _prune_table(
        APP_DB,
        "ai_jobs",
        "created_at",
        cutoff_ts,
        args.dry_run,
        backup_dir=backup_dir,
        drop=("snapshot_json",),
    )
    total += n
    print(f"  ai_jobs           删除 {n:>6} 条，剩 {left:>6} 条")

    n, left = _prune_csv(cutoff_day, args.dry_run, backup_dir=backup_dir)
    total += n
    print(f"  screening_log.csv 删除 {n:>6} 行，剩 {left:>6} 行")

    print(f"\n合计删除 {total} 条记录")

    if not args.dry_run and not args.no_vacuum:
        print("\n回收空间：")
        _vacuum(SEEN_DB)
        _vacuum(APP_DB)

    return 0


if __name__ == "__main__":
    sys.exit(main())
