"""求职轮次的固定上下文和运行状态，供网页、抓取进程和 MCP 共用。"""

from __future__ import annotations

import hashlib
import json
import sqlite3
import time
from collections import Counter
from contextlib import closing
from pathlib import Path
from typing import Any
from uuid import uuid4

from . import deliver_config, job_store
from .job_search_analysis import AnalysisStore
from .screening_prompt import read_rules, stage_prompt


ACTIVE_STATUSES = {"starting", "running"}
_CONFIRMED_KEYS = ("directions", "search_terms", "keywords", "combined_query")
_MATCHING_KEYS = ("directions", "keywords", "combined_query", "platform", "city", "city_code", "degree", "salary",
                  "salary_min_k", "salary_max_k", "salary_tolerance", "work_schedule_preference")
_SUMMARY_COLUMNS = {
    "mode": "TEXT NOT NULL DEFAULT ''",
    "summary_input": "TEXT NOT NULL DEFAULT ''",
    "summary_prompt": "TEXT NOT NULL DEFAULT ''",
    "summary_report": "TEXT NOT NULL DEFAULT ''",
}
_SUMMARY_JOB_FIELDS = ("title", "company", "job_url", "salary", "location", "degree", "experience", "scraped_at")
_SUMMARY_VERDICT_FIELDS = (
    "level", "decision", "reason", "evidence", "resume_gaps", "skill_gaps", "match_score", "review_reasons",
    "work_hours", "salary_and_conditions", "employment", "company_review", "application_rules", "is_major_company",
    "entry_requirements", "resume_optimization", "career_reference", "reference_only",
)


def _connect(root: Path) -> sqlite3.Connection:
    path = job_store.db_path(root)
    path.parent.mkdir(parents=True, exist_ok=True)
    db = sqlite3.connect(path, timeout=20)
    db.row_factory = sqlite3.Row
    db.execute("""
        CREATE TABLE IF NOT EXISTS deliver_runs (
            run_id TEXT PRIMARY KEY,
            status TEXT NOT NULL,
            context TEXT NOT NULL,
            error TEXT NOT NULL DEFAULT '',
            created_at REAL NOT NULL,
            updated_at REAL NOT NULL
        )
    """)
    columns = {row[1] for row in db.execute("PRAGMA table_info(deliver_runs)")}
    if not _SUMMARY_COLUMNS.keys() <= columns:
        with db:
            db.execute("BEGIN IMMEDIATE")
            columns = {row[1] for row in db.execute("PRAGMA table_info(deliver_runs)")}
            for name, definition in _SUMMARY_COLUMNS.items():
                if name not in columns:
                    db.execute(f"ALTER TABLE deliver_runs ADD COLUMN {name} {definition}")
    return db


def create_run(
    root: Path, analysis_id: str, *, require_directions: bool = True,
    mode: str = "", summary_target: int | None = None,
    auto_send_levels: list[str] | None = None,
) -> dict[str, Any]:
    profile = AnalysisStore(root).get_confirmed_profile(analysis_id, include_research=True)
    config = deliver_config.load(root)
    confirmed_config = profile["confirmed_config"]
    config.update({key: confirmed_config.get(key, []) if key == "search_terms"
                   else confirmed_config[key] for key in _CONFIRMED_KEYS})
    if mode != "review":
        deliver_config.validate_search_scope(config)
        target = config["batch_limit"] if summary_target is None else summary_target
        if type(target) is not int or not 1 <= target <= 50:
            raise ValueError("每次上限需要是 1 到 50 的整数。")
        config["batch_limit"] = summary_target = target
    if auto_send_levels is not None:
        config["auto_send_levels"] = deliver_config.normalize_auto_send_levels(auto_send_levels)
    if require_directions and not config["directions"]:
        raise ValueError("请至少确认一个找岗方向。")

    template = read_rules(root, "ai_screening_v3.md")
    summary_prompt = stage_prompt(root, template, "round_summary") if mode != "review" else ""
    context = {
        "analysis_id": profile["analysis_id"],
        "resume_filename": profile["resume_filename"],
        "resume_analysis": profile["resume_analysis"],
        "direction_research": profile.get("direction_research", {}),
        "user_added_keywords": profile.get("user_added_keywords", []),
        "v3_prompt": stage_prompt(root, template, "job_evaluation"),
        "job_screening_rules": read_rules(root, "job_screening_rules.md"),
        "company_review_rules": read_rules(root, "knowledge/company_review.md"),
        "jd_review_rules": read_rules(root, "knowledge/jd_review.md"),
    }
    matching_inputs = {**context, "config": {key: config[key] for key in _MATCHING_KEYS}}
    digest = json.dumps(matching_inputs, sort_keys=True, ensure_ascii=False).encode("utf-8")
    target_levels = config.get("auto_send_levels") or ["PERFECT", "COMPREHENSIVE"]
    context.update(config=config, decision_version=hashlib.sha256(digest).hexdigest(), summary_target=summary_target,
                   target_mode="sending" if config.get("auto_send_levels") else "screening",
                   target_levels=target_levels)
    run_id, now = uuid4().hex, time.time()
    with closing(_connect(root)) as db, db:
        _recover_legacy_summaries(root, db)
        db.execute("BEGIN IMMEDIATE")
        active = db.execute("SELECT 1 FROM deliver_runs WHERE status IN ('starting', 'running')").fetchone()
        if active:
            raise ValueError("上一轮找岗还没结束。")
        db.execute("""
            INSERT INTO deliver_runs (run_id, status, context, created_at, updated_at, mode, summary_prompt)
            VALUES (?, 'starting', ?, ?, ?, ?, ?)
        """, (run_id, json.dumps(context, ensure_ascii=False), now, now, mode, summary_prompt))
    return {"run_id": run_id, "status": "starting", "context": context, "mode": mode}


def get_run(root: Path, run_id: str | None = None, *, include_context: bool = True) -> dict[str, Any] | None:
    columns = "run_id, status, error, created_at, updated_at, mode"
    if include_context:
        columns += ", context"
    with closing(_connect(root)) as db:
        if run_id is None:
            row = db.execute(f"SELECT {columns} FROM deliver_runs ORDER BY created_at DESC LIMIT 1").fetchone()
        else:
            row = db.execute(f"SELECT {columns} FROM deliver_runs WHERE run_id=?", (run_id,)).fetchone()
    if row is None:
        return None
    run = dict(row)
    if include_context:
        run["context"] = json.loads(run["context"])
    return run


def mark_running(root: Path, run_id: str) -> bool:
    with closing(_connect(root)) as db, db:
        changed = db.execute("""
            UPDATE deliver_runs SET status='running', updated_at=? WHERE run_id=? AND status='starting'
        """, (time.time(), run_id)).rowcount
    return bool(changed)


def _summary_jobs(db: sqlite3.Connection, run_id: str) -> list[dict[str, Any]]:
    if "run_id" not in {row[1] for row in db.execute("PRAGMA table_info(job_tasks)")}:
        return []
    rows = db.execute("""
        SELECT job_id, snapshot, verdict FROM job_tasks
        WHERE run_id=? AND status='judged' ORDER BY updated_at, task_id
    """, (run_id,))
    jobs = []
    for row in rows:
        snapshot, verdict = json.loads(row["snapshot"]), json.loads(row["verdict"])
        jobs.append({
            "job_id": row["job_id"],
            **{key: snapshot.get(key, "") for key in _SUMMARY_JOB_FIELDS},
            "verdict": {key: verdict[key] for key in _SUMMARY_VERDICT_FIELDS if key in verdict},
        })
    return jobs


def _recover_legacy_summaries(root: Path, db: sqlite3.Connection) -> None:
    """Freeze retained tasks for runs that predate the summary fields."""
    try:
        state = json.loads((root / "data" / "deliver_run.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        state = {}
    if not isinstance(state, dict) or state.get("mode") != "delivery" or state.get("running"):
        state = {}
    state_run_id = state.get("run_id") or ""
    has_scoped_tasks = "run_id" in {row[1] for row in db.execute("PRAGMA table_info(job_tasks)")}
    candidates = """
        SELECT run_id FROM deliver_runs
        WHERE mode='' AND status IN ('finished', 'stopped', 'failed') AND (run_id=?
    """
    if has_scoped_tasks:
        candidates += """
            OR EXISTS (
                SELECT 1 FROM job_tasks
                WHERE job_tasks.run_id=deliver_runs.run_id
                AND json_extract(snapshot, '$.scraped_at') <> ''
                AND coalesce(json_extract(snapshot, '$.jd_source'), '') = ''
            )
        """
    candidates += ")"
    if db.execute(candidates + " LIMIT 1", (state_run_id,)).fetchone() is None:
        return
    with db:
        db.execute("BEGIN IMMEDIATE")
        for row in db.execute(candidates, (state_run_id,)).fetchall():
            run_id = row["run_id"]
            counters = state if run_id == state_run_id else {}
            frozen = {
                "jobs": _summary_jobs(db, run_id), "recovered": True,
                "eligible": counters.get("eligible"), "contacted": counters.get("sent"),
                "judged": counters.get("done"), "target": counters.get("eligible_target"),
            }
            db.execute("UPDATE deliver_runs SET mode='delivery', summary_input=? WHERE run_id=?",
                       (json.dumps(frozen, ensure_ascii=False), run_id))


def finish_run(
    root: Path, run_id: str, status: str, error: str = "", *,
    eligible: int | None = None, contacted: int | None = None,
) -> None:
    if status not in {"finished", "stopped", "failed"}:
        raise ValueError(f"无效的轮次结束状态：{status}")
    with closing(_connect(root)) as db, db:
        db.execute("BEGIN IMMEDIATE")
        row = db.execute("""
            SELECT mode, context FROM deliver_runs WHERE run_id=? AND status IN ('starting', 'running')
        """, (run_id,)).fetchone()
        if row is None:
            return
        frozen = ""
        if row["mode"] == "delivery":
            jobs = _summary_jobs(db, run_id)
            context = json.loads(row["context"])
            try:
                counters = json.loads((root / "data" / "deliver_run.json").read_text(encoding="utf-8"))
            except (OSError, ValueError):
                counters = {}
            if not isinstance(counters, dict) or counters.get("run_id") != run_id:
                counters = {}
            target_mode = counters.get("target_mode", context.get("target_mode"))
            unverified = counters.get("unverified")
            if type(unverified) is not int or unverified < 0:
                unverified = None if target_mode == "sending" else 0
            progress = eligible
            if target_mode == "sending":
                progress = contacted + unverified if type(contacted) is int and unverified is not None else None
            frozen = json.dumps({
                "jobs": jobs, "eligible": eligible, "contacted": contacted,
                "judged": counters.get("done"), "unverified": unverified,
                "target_progress": progress, "target_mode": target_mode,
                "target_levels": counters.get("target_levels", context.get("target_levels", [])),
            }, ensure_ascii=False)
        db.execute("""
            UPDATE deliver_runs SET status=?, error=?, updated_at=?, summary_input=? WHERE run_id=?
        """, (status, error, time.time(), frozen, run_id))


def _summary_row(db: sqlite3.Connection, run_id: str | None, analysis_id: str) -> sqlite3.Row | None:
    if run_id is not None:
        return db.execute("SELECT * FROM deliver_runs WHERE mode IN ('delivery', 'summary') AND run_id=?", (run_id,)).fetchone()
    if not analysis_id:
        return None
    return db.execute("""
        SELECT * FROM deliver_runs WHERE mode IN ('delivery', 'summary') AND json_extract(context, '$.analysis_id')=?
        ORDER BY created_at DESC LIMIT 1
    """, (analysis_id,)).fetchone()


def _rejected_in_round(job: dict[str, Any]) -> bool:
    verdict = job["verdict"]
    return bool(verdict.get("reference_only") or verdict.get("level") == "UNFIT" or verdict.get("decision") == "REJECT")


def _summary_view(row: sqlite3.Row, *, include_jobs: bool = False) -> dict[str, Any]:
    context = json.loads(row["context"])
    frozen = json.loads(row["summary_input"]) if row["summary_input"] else {}
    summary = json.loads(row["summary_report"]) if row["summary_report"] else None
    jobs = frozen.get("jobs", [])
    if summary and summary.get("stretch_jobs"):
        # 老总结按当轮冻结的判定展示，避免用后续简历的复评结果改写历史。
        rejected_ids = {job["job_id"] for job in jobs if _rejected_in_round(job)}
        summary["stretch_jobs"] = [
            item for item in summary["stretch_jobs"] if item.get("job_id") not in rejected_ids
        ]
    judged = frozen.get("judged")
    if type(judged) is not int or judged < len(jobs):
        judged = len(jobs) if frozen else None
    levels = Counter(job["verdict"].get("level") for job in jobs)
    if row["status"] in ACTIVE_STATUSES:
        summary_status = "running"
    elif summary is not None:
        summary_status = "ready"
    else:
        summary_status = "awaiting_agent" if jobs else "empty"
    target = context.get("summary_target") or frozen.get("target")
    progress = frozen.get("target_progress")
    mode = frozen.get("target_mode", context.get("target_mode"))
    if mode == "sending" and frozen.get("contacted") is None:
        progress = None  # 旧快照有时把匹配数误写成了发送进度。
    remaining = max(0, target - progress) if type(target) is int and type(progress) is int else None
    result = {
        "run_id": row["run_id"], "status": row["status"], "summary_status": summary_status,
        "error": row["error"], "summary": summary,
        "counts": {"judged": judged, "eligible": frozen.get("eligible"),
                   "contacted": frozen.get("contacted"), "target": target,
                   "unverified": frozen.get("unverified"), "target_progress": progress, "remaining_target": remaining},
        "target_mode": mode,
        "target_levels": frozen.get("target_levels", context.get("target_levels", [])),
        "level_counts": {level: levels[level] for level in job_store.MATCH_LEVELS} if jobs else {},
        "recovered": bool(frozen.get("recovered")),
        "ended_at": row["updated_at"] if row["status"] not in ACTIVE_STATUSES else None,
    }
    if include_jobs:
        result.update(jobs=jobs, summary_prompt=row["summary_prompt"] or context.get("v3_prompt", ""),
                      summary_only=context.get("summary_only", False),
                      summary_source_run_ids=context.get("summary_source_run_ids", []),
                      direction_research=context.get("direction_research", {}),
                      high_reference_job_ids=[job["job_id"] for job in jobs if job["verdict"].get("career_reference")],
                      resume_analysis=context.get("resume_analysis", {}),
                      keywords=context.get("config", {}).get("keywords", []),
                      user_added_keywords=context.get("user_added_keywords", []))
    return result


def get_latest_summary(root: Path) -> dict[str, Any] | None:
    """优先显示当前简历的轮次，没有时单独展示最近保留的结果。"""
    analysis_id = AnalysisStore(root).current_id()
    with closing(_connect(root)) as db:
        _recover_legacy_summaries(root, db)
        row = _summary_row(db, None, analysis_id)
        if row is None:
            if not analysis_id:
                return None
            previous = db.execute("""
                SELECT * FROM deliver_runs WHERE mode IN ('delivery', 'summary')
                  AND json_array_length(nullif(summary_input, ''), '$.jobs') > 0
                ORDER BY created_at DESC LIMIT 1
            """).fetchone()
            return {"summary_status": "no_current_run", "previous": _summary_view(previous)} if previous else None
        report = _summary_view(row)
        if report["summary_status"] == "empty":
            previous = db.execute("""
                SELECT * FROM deliver_runs WHERE mode IN ('delivery', 'summary') AND created_at < ?
                  AND json_extract(context, '$.analysis_id')=?
                  AND json_array_length(nullif(summary_input, ''), '$.jobs') > 0
                ORDER BY created_at DESC LIMIT 1
            """, (row["created_at"], analysis_id)).fetchone()
            if previous is not None:
                report["previous"] = _summary_view(previous)
        return report


def _summary_scope(context: dict[str, Any]) -> str:
    config = context.get("config", {})
    material = {
        "analysis_id": context.get("analysis_id"),
        "resume_analysis": context.get("resume_analysis"),
        "user_added_keywords": context.get("user_added_keywords", []),
        "config": {key: config.get(key) for key in (*_MATCHING_KEYS, "search_terms", "auto_send_levels")},
    }
    return json.dumps(material, sort_keys=True, ensure_ascii=False)


def _summary_coverage(db: sqlite3.Connection, row: sqlite3.Row) -> dict[str, Any]:
    frozen = json.loads(row["summary_input"]) if row["summary_input"] else {}
    jobs = frozen.get("jobs", [])
    ids = [job["job_id"] for job in jobs]
    expected = frozen.get("judged")
    known = type(expected) is int and expected >= 0
    unfinished = None
    columns = {info[1] for info in db.execute("PRAGMA table_info(job_tasks)")}
    if "run_id" in columns:
        unfinished = db.execute(
            "SELECT count(*) FROM job_tasks WHERE run_id=? AND status IN ('waiting', 'judging', 'failed')",
            (row["run_id"],),
        ).fetchone()[0]
    return {
        "reported_judged": expected if known else None,
        "available_job_records": len(jobs),
        "unique_jobs": len(set(ids)),
        "duplicate_job_records": len(ids) - len(set(ids)),
        "missing_judged_records": max(0, expected - len(jobs)) if known else None,
        "count_matches_records": expected == len(jobs) if known else None,
        "unfinished_tasks": unfinished,
    }


def _interrupted_runs(db: sqlite3.Connection, row: sqlite3.Row) -> list[dict[str, Any]]:
    scope = _summary_scope(json.loads(row["context"]))
    result = []
    for previous in db.execute(
        "SELECT * FROM deliver_runs WHERE mode='delivery' AND created_at < ? ORDER BY created_at DESC",
        (row["created_at"],),
    ):
        if previous["status"] not in {"failed", "stopped"}:
            break
        context = json.loads(previous["context"])
        if _summary_scope(context) != scope:
            break
        view = _summary_view(previous)
        result.append({
            "run_id": previous["run_id"], "status": previous["status"],
            "error": previous["error"], "counts": view["counts"],
            "summary_status": view["summary_status"],
            "decision_version": context.get("decision_version"),
            "coverage_check": _summary_coverage(db, previous),
        })
    return list(reversed(result))


def get_summary_context(
    root: Path, run_id: str | None = None, *, include_resume_text: bool = False,
) -> dict[str, Any] | None:
    analysis_id = AnalysisStore(root).current_id() if run_id is None else ""
    with closing(_connect(root)) as db:
        _recover_legacy_summaries(root, db)
        row = _summary_row(db, run_id, analysis_id)
        if row is None:
            return None
        result = _summary_view(row, include_jobs=True)
        frozen_context = json.loads(row["context"])
        result.update(
            analysis_id=frozen_context.get("analysis_id"), decision_version=frozen_context.get("decision_version"),
            coverage_check=_summary_coverage(db, row), interrupted_runs=_interrupted_runs(db, row),
        )
    if include_resume_text:
        analysis_id = json.loads(row["context"]).get("analysis_id", "")
        try:
            result["resume_text"] = AnalysisStore(root).get_resume_text(analysis_id)
        except KeyError:
            result["resume_text"] = None
        result["resume_text_status"] = "available" if result["resume_text"] else "unavailable"
    return result


def create_summary_run(root: Path, source_run_ids: list[str]) -> dict[str, Any]:
    """只汇总已结束的同范围记录，不创建判岗任务或启动浏览器。"""
    if not isinstance(source_run_ids, list) or any(
        not isinstance(run_id, str) or not run_id.strip() or len(run_id) > 100
        for run_id in source_run_ids
    ):
        raise ValueError("source_run_ids 必须是有效轮次编号的数组。")
    source_run_ids = [run_id.strip() for run_id in source_run_ids]
    if not source_run_ids or len(set(source_run_ids)) != len(source_run_ids):
        raise ValueError("请选择不重复的已结束轮次。")
    current_id = AnalysisStore(root).current_id()
    with closing(_connect(root)) as db, db:
        db.execute("BEGIN IMMEDIATE")
        if db.execute("SELECT 1 FROM deliver_runs WHERE status IN ('starting', 'running')").fetchone():
            raise ValueError("请等当前找岗结束后再生成完整回顾。")
        rows = []
        for run_id in source_run_ids:
            row = db.execute("SELECT * FROM deliver_runs WHERE mode='delivery' AND run_id=?", (run_id,)).fetchone()
            if row is None or row["status"] not in {"finished", "failed", "stopped"}:
                raise ValueError("完整回顾只能使用已结束的找岗轮次。")
            rows.append(row)
        rows.sort(key=lambda row: row["created_at"])
        contexts = [json.loads(row["context"]) for row in rows]
        if contexts[-1].get("analysis_id") != current_id or any(
            _summary_scope(context) != _summary_scope(contexts[-1]) for context in contexts
        ):
            raise ValueError("不能合并不同简历、画像或求职条件的轮次。")
        jobs_by_id = {}
        snapshots = []
        for row in rows:
            frozen = json.loads(row["summary_input"] or "{}")
            if not frozen and row["mode"] == "delivery":
                raise ValueError("部分轮次缺少已保存的记录快照，无法生成完整回顾。")
            check = _summary_coverage(db, row)
            if check["count_matches_records"] is False or check["duplicate_job_records"]:
                raise ValueError("部分轮次记录数量不一致，请先核对缺失或重复记录。")
            for job in frozen.get("jobs", []):
                jobs_by_id[job["job_id"]] = job
            snapshots.append(frozen)
        if not jobs_by_id:
            raise ValueError("没有可汇总的已判岗位。")

        def total(key):
            values = [snapshot.get(key) for snapshot in snapshots]
            return sum(values) if all(type(value) is int and value >= 0 for value in values) else None

        context = {**contexts[-1], "summary_only": True, "summary_source_run_ids": [row["run_id"] for row in rows]}
        jobs = list(jobs_by_id.values())
        eligible = sum(job["verdict"].get("level") in {"PERFECT", "COMPREHENSIVE"}
                       and not job["verdict"].get("reference_only") for job in jobs)
        contacted, unverified = total("contacted"), total("unverified")
        progress = eligible
        if context.get("target_mode") == "sending":
            progress = contacted + unverified if contacted is not None and unverified is not None else None
        snapshot = {
            "jobs": jobs, "judged": len(jobs), "eligible": eligible,
            "contacted": contacted, "unverified": unverified, "target_progress": progress,
            "target_mode": context.get("target_mode"), "target_levels": context.get("target_levels", []),
        }
        template = read_rules(root, "ai_screening_v3.md")
        prompt = stage_prompt(root, template, "round_summary")
        run_id, now = uuid4().hex, time.time()
        db.execute("""
            INSERT INTO deliver_runs
                (run_id, status, mode, context, summary_input, summary_prompt, created_at, updated_at)
            VALUES (?, 'finished', 'summary', ?, ?, ?, ?, ?)
        """, (run_id, json.dumps(context, ensure_ascii=False), json.dumps(snapshot, ensure_ascii=False), prompt, now, now))
    return {"run_id": run_id, "mode": "summary", "source_run_ids": context["summary_source_run_ids"], "judged": len(jobs)}


def _normalize_summary(summary: Any, jobs: list[dict[str, Any]]) -> dict[str, Any]:
    if not isinstance(summary, dict):
        raise ValueError("总结必须是对象。")

    def text(value: Any, key: str, limit: int = 500) -> str:
        if not isinstance(value, str) or not value.strip():
            raise ValueError(f"{key} 必须是非空字符串。")
        return value.strip()[:limit]

    def entries(key: str, limit: int | None = 5) -> list[Any]:
        value = summary.get(key, [])
        if not isinstance(value, list):
            raise ValueError(f"{key} 必须是数组。")
        if limit is not None and len(value) > limit:
            raise ValueError(f"{key} 必须是最多 {limit} 条的数组。")
        return value

    def reference_id(value: Any) -> str:
        # 引用标识不可截断，否则可能把无效或外轮标识变成本轮有效标识。
        if not isinstance(value, str) or not value.strip() or len(value.strip()) > 300:
            raise ValueError("总结中的 job_id 必须是最多 300 字符的非空字符串。")
        return value.strip()

    result = {"overview": text(summary.get("overview"), "overview", 2000)}
    for key in ("strengths", "issues", "job_patterns"):
        result[key] = [text(item, key) for item in entries(key, None if key == "issues" else 5)]
    result["resume_weaknesses"] = []
    for item in entries("resume_weaknesses", None):
        if not isinstance(item, dict):
            raise ValueError("resume_weaknesses 必须包含简历问题、依据、影响和修改建议。")
        result["resume_weaknesses"].append({
            key: text(item.get(key), key, 1000)
            for key in ("issue", "basis", "impact", "suggestion")
        })
    jobs_by_id = {job["job_id"]: job for job in jobs}
    result["skills"] = []
    for item in entries("skills", None):
        if not isinstance(item, dict):
            raise ValueError("skills 必须包含技能和练习建议。")
        suggestion = {key: text(item.get(key), key) for key in ("skill", "action")}
        if "job_ids" in item:
            raw_ids = item["job_ids"]
            if not isinstance(raw_ids, list) or not 1 <= len(raw_ids) <= 5:
                raise ValueError("技能建议须关联 1 到 5 个本轮已判定的岗位。")
            job_ids = []
            for raw_id in raw_ids:
                job_id = reference_id(raw_id)
                if job_id not in jobs_by_id or job_id in job_ids:
                    raise ValueError("技能建议只能引用本轮已判定的岗位，同一条建议内不可重复。")
                job_ids.append(job_id)
            suggestion.update(job_ids=job_ids, jobs=[{
                "job_id": job_id, **{key: jobs_by_id[job_id][key] for key in ("title", "company", "job_url")},
            } for job_id in job_ids])
        result["skills"].append(suggestion)

    references = {key: job for key, job in jobs_by_id.items() if job["verdict"].get("career_reference")}
    result["career_directions"] = []
    covered = set()

    def add_direction(name, action, ids):
        related = [{field: references[key].get(field, "") for field in ("job_id", "title", "company", "job_url", "salary")}
                   for key in ids]
        result["career_directions"].append({"direction": name, "next_step": action, "jobs": related})
        covered.update(ids)

    for item in entries("career_directions", None):
        if not isinstance(item, dict) or not isinstance(item.get("job_ids"), list) or not item["job_ids"]:
            raise ValueError("发展方向必须关联本轮标记为高参考的岗位。")
        ids = list(dict.fromkeys(reference_id(key) for key in item["job_ids"]))
        if any(key not in references for key in ids):
            raise ValueError("发展方向引用了外轮或未标为高参考的岗位。")
        add_direction(text(item.get("direction"), "direction"), text(item.get("next_step"), "next_step"), ids)
    for key, job in references.items():
        if key not in covered:
            note = job["verdict"]["career_reference"]
            add_direction(note["direction"], note["next_step"], [key])

    by_id = jobs_by_id.copy()
    result["stretch_jobs"] = []
    for item in entries("stretch_jobs", 3):
        if not isinstance(item, dict):
            raise ValueError("stretch_jobs 必须包含本轮岗位和建议。")
        job_id = reference_id(item.get("job_id"))
        job = by_id.pop(job_id, None)
        if job is None:
            raise ValueError("冲刺建议只能引用本轮已判定的岗位，每个岗位只列一次。")
        if _rejected_in_round(job):
            raise ValueError(f"{job_id} 不属于本轮可推进岗位，不能列入冲刺岗位。方向对口且有具体路径的高参考笔记可归入 career_directions。")
        result["stretch_jobs"].append({
            "job_id": job_id,
            **{key: job[key] for key in ("title", "company", "job_url")},
            **{key: text(item.get(key), key) for key in ("reason", "gap", "next_step")},
        })
    result["resume_optimization"] = []
    for item in entries("resume_optimization", 3):
        if not isinstance(item, dict):
            raise ValueError("resume_optimization 必须包含本轮岗位和简历补写建议。")
        raw_ids = item.get("job_ids")
        if not isinstance(raw_ids, list) or not 1 <= len(raw_ids) <= 5:
            raise ValueError("简历补写须关联 1 到 5 个本轮已判定的岗位。")
        job_ids = []
        for raw_id in raw_ids:
            job_id = reference_id(raw_id)
            if job_id not in jobs_by_id or job_id in job_ids:
                raise ValueError("简历补写只能引用本轮已判定的岗位，同一条建议内不可重复。")
            job_ids.append(job_id)
        pending = item.get("pending_checks", [])
        if not isinstance(pending, list) or len(pending) > 5:
            raise ValueError("简历补写的 pending_checks 必须是最多 5 条的数组。")
        pending_checks = [text(check, "pending_checks") for check in pending]
        optional = {}
        for key, limit in (("basis", 1000), ("draft", 1200)):
            value = item.get(key)
            if value is not None and not isinstance(value, str):
                raise ValueError(f"简历补写的 {key} 必须是字符串或空值。")
            optional[key] = value.strip()[:limit] if value else ""
        if optional["draft"] and (not optional["basis"] or pending_checks):
            raise ValueError("简历补写草稿须有真实经历依据，待确认事实未补齐时 draft 必须留空。")
        related = {}
        if "related_issues" in item:
            titles = {entry["issue"] for entry in result["resume_weaknesses"]}
            names = item["related_issues"]
            if (not isinstance(names, list) or any(not isinstance(name, str) or name.strip() not in titles for name in names)
                    or len({name.strip() for name in names}) != len(names)):
                raise ValueError("简历补写的 related_issues 只能引用本份总结中的简历问题标题，且不可重复。")
            related["related_issues"] = [name.strip() for name in names]
        result["resume_optimization"].append({
            **related,
            "job_ids": job_ids,
            "jobs": [{"job_id": job_id, **{key: jobs_by_id[job_id][key]
                     for key in ("title", "company", "job_url")}} for job_id in job_ids],
            "location": text(item.get("location"), "location", 300),
            "basis": optional["basis"],
            "suggestion": text(item.get("suggestion"), "suggestion", 1000),
            "draft": optional["draft"],
            "pending_checks": pending_checks,
        })
    return result


def submit_summary(root: Path, run_id: str, summary: Any) -> dict[str, Any]:
    """收尾总结单独回写，不阻塞新一轮找岗。"""
    with closing(_connect(root)) as db, db:
        _recover_legacy_summaries(root, db)
        db.execute("BEGIN IMMEDIATE")
        row = _summary_row(db, run_id, "")
        if row is None:
            raise ValueError("找不到可提交总结的找岗轮次。")
        context = _summary_view(row, include_jobs=True)
        if context["summary_status"] == "ready":
            return _summary_view(row)
        if context["summary_status"] != "awaiting_agent":
            raise ValueError("这一轮尚未结束或没有可总结的岗位。")
        normalized = _normalize_summary(summary, context["jobs"])
        db.execute("UPDATE deliver_runs SET summary_report=? WHERE run_id=?",
                   (json.dumps(normalized, ensure_ascii=False), run_id))
        row = _summary_row(db, run_id, "")
    return _summary_view(row)
