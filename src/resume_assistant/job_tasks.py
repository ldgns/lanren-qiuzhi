"""岗位判断队列：脚本抓一条，Agent 判一条，脚本再决定发不发。

和收简历那边的 ``ai_jobs`` 是同一个思路，但**不用批量**：
这里的流程是同步的——脚本把岗位停在浏览器上等人判，判完立刻决定发不发，
再去看下一条。所以队列里通常只有一条 ``waiting``。

三条状态线：
- ``waiting``  脚本已入队，等 Agent 领
- ``judging``  Agent 领走了，带可续租占用；租约过期后可被重新领取
- ``judged``   判定回来了；``failed`` 是 Agent 明确报的失败
"""

from __future__ import annotations

import json
import math
import secrets
import sqlite3
import time
import unicodedata
from contextlib import closing
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

from . import deliver_config, job_store

TABLE = "job_tasks"
_V3_LEVELS = {
    "完美符合": "PERFECT",
    "综合符合": "COMPREHENSIVE",
    "待确定": "UNCERTAIN",
    "不符合": "UNFIT",
}

_SCHEMA = f"""
CREATE TABLE IF NOT EXISTS {TABLE} (
    task_id     INTEGER PRIMARY KEY AUTOINCREMENT,
    job_id      TEXT UNIQUE NOT NULL,
    run_id      TEXT NOT NULL DEFAULT '',
    status      TEXT NOT NULL DEFAULT 'waiting',
    snapshot    TEXT NOT NULL DEFAULT '{{}}',
    lease_token TEXT NOT NULL DEFAULT '',
    lease_until REAL NOT NULL DEFAULT 0,
    worker_id   TEXT NOT NULL DEFAULT '',
    verdict     TEXT NOT NULL DEFAULT '',
    error       TEXT NOT NULL DEFAULT '',
    created_at  REAL NOT NULL,
    updated_at  REAL NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_{TABLE}_status ON {TABLE}(status);
"""

#: 无续租时多久可被其他 Agent 接管；不是判定必须完成的期限。
LEASE_SECONDS = 1200


def normalize_wait_timeout(value: Any = None) -> float:
    """0 表示不设判定截止；显式正数保留给 CLI 或调用方主动限时。"""
    try:
        seconds = float(value) if value not in (None, "") else 0.0
    except (TypeError, ValueError) as exc:
        raise ValueError("判岗等待时间应为非负秒数，0 表示不限时。") from exc
    if not math.isfinite(seconds) or seconds < 0:
        raise ValueError("判岗等待时间应为非负秒数，0 表示不限时。")
    return seconds


def db_path(root: Path) -> Path:
    return Path(root) / "data" / "resume_assistant.sqlite3"


def _connect(root: Path) -> sqlite3.Connection:
    path = db_path(root)
    path.parent.mkdir(parents=True, exist_ok=True)
    con = sqlite3.connect(str(path), timeout=20)
    con.row_factory = sqlite3.Row
    con.executescript(_SCHEMA)
    columns = {row[1] for row in con.execute(f"PRAGMA table_info({TABLE})")}
    if "run_id" not in columns:
        with con:
            con.execute("BEGIN IMMEDIATE")
            columns = {row[1] for row in con.execute(f"PRAGMA table_info({TABLE})")}
            if "run_id" not in columns:
                con.execute(f"ALTER TABLE {TABLE} ADD COLUMN run_id TEXT NOT NULL DEFAULT ''")
    return con


def _public(row: sqlite3.Row) -> dict[str, Any]:
    return {
        "task_id": row["task_id"],
        "job_id": row["job_id"],
        "run_id": row["run_id"],
        "status": row["status"],
        "lease_token": row["lease_token"],
        "lease_until": row["lease_until"],
        "worker_id": row["worker_id"],
        "job": json.loads(row["snapshot"] or "{}"),
        "verdict": json.loads(row["verdict"]) if row["verdict"] else None,
        "error": row["error"],
        "created_at": row["created_at"],
        "updated_at": row["updated_at"],
    }


def create(root: Path, job: dict[str, Any]) -> dict[str, Any]:
    """把一条岗位放进队列；同一个 job_id 只排一次。

    新一轮接管任务时撤销旧租约并重新判定。同一轮里输入相同的任务保持幂等。
    未关联投递轮次的旧调用仍按作息偏好决定是否重新排队。
    """
    job_id = str(job.get("job_id") or "").strip()
    if not job_id:
        raise ValueError("岗位缺少 job_id，不能入队")
    run_id = str(job.get("run_id") or "").strip()
    now = time.time()
    payload = json.dumps(job, ensure_ascii=False)
    with closing(_connect(root)) as db, db:
        db.execute(
            f"""INSERT INTO {TABLE}(job_id,run_id,status,snapshot,created_at,updated_at)
                VALUES(?,?,?,?,?,?) ON CONFLICT(job_id) DO NOTHING""",
            (job_id, run_id, "waiting", payload, now, now),
        )
        row = db.execute(f"SELECT * FROM {TABLE} WHERE job_id=?", (job_id,)).fetchone()
        task = _public(row)
        previous = task["job"]
        new_run = task["run_id"] != run_id
        if run_id or task["run_id"]:
            # 统一成 JSON 类型，避免 tuple 薪资区间和数据库里的 list 被误判为变化。
            snapshot = json.loads(payload)
            metadata = {"run_id", "scraped_at"}
            inputs_changed = ({key: value for key, value in snapshot.items() if key not in metadata}
                              != {key: value for key, value in previous.items() if key not in metadata})
        else:
            inputs_changed = (previous.get("work_schedule_preference") or "") != (
                job.get("work_schedule_preference") or ""
            )
        if new_run or inputs_changed:
            db.execute(
                f"""UPDATE {TABLE} SET run_id=?, snapshot=?, status='waiting', lease_token='', lease_until=0,
                    worker_id='', verdict='', error='', updated_at=? WHERE job_id=?""",
                (run_id, payload, now, job_id),
            )
            row = db.execute(f"SELECT * FROM {TABLE} WHERE job_id=?", (job_id,)).fetchone()
            task = _public(row)
        else:
            scraped_at = job.get("scraped_at")
            if isinstance(scraped_at, str) and scraped_at > (previous.get("scraped_at") or ""):
                previous["scraped_at"] = scraped_at
                db.execute(f"UPDATE {TABLE} SET snapshot=? WHERE job_id=?",
                           (json.dumps(previous, ensure_ascii=False), job_id))
    return task


def claim(root: Path, worker_id: str, lease_seconds: int = LEASE_SECONDS, *,
          run_id: str | None = None, serial: bool = False) -> dict[str, Any] | None:
    """领一条待判岗位。拿不到就返回 None（队列空，或都被别人领走了）。"""
    worker = str(worker_id or "").strip()
    if not worker:
        raise ValueError("worker_id 不能为空")
    scope = run_id or ""
    now = time.time()
    with closing(_connect(root)) as db, db:
        db.execute("BEGIN IMMEDIATE")
        if scope and not _run_is_active(db, scope):
            return None
        # 租约过期的判为失败过一次，退回队列，别让一条卡住整条流程。
        db.execute(
            f"""UPDATE {TABLE} SET status='waiting', lease_token='', lease_until=0,
                worker_id='', error='租约到期未回写', updated_at=?
                WHERE run_id=? AND status='judging' AND lease_until<=?""",
            (now, scope, now),
        )
        if serial and db.execute(
            f"SELECT 1 FROM {TABLE} WHERE run_id=? AND status='judging' LIMIT 1", (scope,),
        ).fetchone():
            return None
        row = db.execute(
            f"SELECT * FROM {TABLE} WHERE run_id=? AND status='waiting' ORDER BY task_id LIMIT 1",
            (scope,),
        ).fetchone()
        if row is None:
            return None
        token = secrets.token_urlsafe(24)
        db.execute(
            f"""UPDATE {TABLE} SET status='judging', lease_token=?, lease_until=?,
                worker_id=?, updated_at=? WHERE task_id=?""",
            (token, now + max(30, lease_seconds), worker, now, row["task_id"]),
        )
        row = db.execute(f"SELECT * FROM {TABLE} WHERE task_id=?", (row["task_id"],)).fetchone()
    return _public(row)


def _run_is_active(db: sqlite3.Connection, run_id: str) -> bool:
    row = db.execute("SELECT status FROM deliver_runs WHERE run_id=?", (run_id,)).fetchone()
    return row is not None and row["status"] in {"starting", "running"}


def _require_judging(db: sqlite3.Connection, row: sqlite3.Row | None, token: str, *, allow_expired: bool = False) -> None:
    if row is None:
        raise ValueError("任务不存在")
    if row["status"] != "judging":
        raise ValueError(f"任务当前是 {row['status']}，不是待回写状态")
    if not secrets.compare_digest(row["lease_token"] or "", str(token or "")):
        raise ValueError("租约不匹配：可能已被别人领走，请重新领取")
    if not allow_expired and row["lease_until"] <= time.time():
        raise ValueError("租约已过期，请先用原凭证续租；已被接管时重新领取已有任务。")
    if row["run_id"] and not _run_is_active(db, row["run_id"]):
        raise ValueError("本轮投递已经结束，这条任务不能回写")


def renew(root: Path, task_id: int, token: str, run_id: str | None = None) -> dict[str, Any]:
    """凭证仍属于原持有者时续租；过期可恢复，被接管或轮次结束后拒绝。"""
    with closing(_connect(root)) as db, db:
        db.execute("BEGIN IMMEDIATE")
        row = db.execute(f"SELECT * FROM {TABLE} WHERE task_id=?", (task_id,)).fetchone()
        if row is not None and run_id is not None and row["run_id"] != run_id:
            raise ValueError("这条任务不属于指定轮次")
        _require_judging(db, row, token, allow_expired=True)
        now = time.time()
        until = now + LEASE_SECONDS
        db.execute(f"UPDATE {TABLE} SET lease_until=?, updated_at=? WHERE task_id=?", (until, now, task_id))
        return {"task_id": task_id, "run_id": row["run_id"], "status": "judging",
                "lease_until": until, "lease_seconds": LEASE_SECONDS}


def _string_items(value: Any, name: str) -> list[str]:
    if not isinstance(value, list) or not all(isinstance(item, str) for item in value):
        raise ValueError(f"{name} 必须是字符串数组")
    return [item.strip()[:300] for item in value if item.strip()][:20]


def _source_url_key(url: Any) -> str:
    if not isinstance(url, str):
        return ""
    url = url.strip()
    if any(character.isspace() or ord(character) < 32 for character in url):
        return ""
    try:
        parsed = urlsplit(url)
        hostname = parsed.hostname
        if parsed.scheme not in ("http", "https") or not hostname or parsed.port == 0:
            return ""
        if ":" in hostname:
            # URL 解析器已检查方括号内的 IPv6 地址。
            valid_host = parsed.netloc.rsplit("@", 1)[-1].startswith("[")
        else:
            labels = hostname.removesuffix(".").encode("idna").decode("ascii").split(".")
            valid_host = all(label and label[0].isalnum() and label[-1].isalnum()
                             and all(character.isalnum() or character == "-" for character in label)
                             for label in labels)
    except ValueError:
        return ""
    if not valid_host:
        return ""
    return parsed._replace(netloc=parsed.netloc.casefold(), path=parsed.path or "/", fragment="").geturl()


def _normalize_company_review(review: dict[str, Any], sources: list[Any], job_url: Any) -> dict[str, Any]:
    coverage: dict[tuple[str, str], dict[str, set[str]]] = {}
    listing_urls = {_source_url_key(job_url)}
    for source in sources:
        if not isinstance(source, dict):
            continue
        category, access = source.get("category"), source.get("access")
        if category == "job_listing":
            listing_urls.add(_source_url_key(source.get("url")))
            continue
        if category not in ("identity", "reputation", "recruitment_risk") or access not in (
            "opened", "search_result", "blocked",
        ):
            continue
        subject, finding = source.get("subject"), source.get("finding")
        if not all(isinstance(value, str) and value.strip() for value in (subject, finding)):
            continue
        url = _source_url_key(source.get("url"))
        if not url:
            continue
        subject_key = "".join(unicodedata.normalize("NFKC", subject).casefold().split())
        coverage.setdefault((category, access), {}).setdefault(subject_key, set()).add(url)

    def company_sources(category: str, access: str = "opened") -> dict[str, set[str]]:
        eligible = {}
        for subject, urls in coverage.get((category, access), {}).items():
            remaining = urls - listing_urls
            if remaining:
                eligible[subject] = remaining
        return eligible

    result = dict(review)
    notes = []
    opened_identity = company_sources("identity")
    if result.get("identity_status") == "主体可查" and not opened_identity:
        result["identity_status"] = "待核实"
        notes.append("缺少已打开的招聘主体核查来源。")

    reputation = result.get("reputation_status")
    opened_reputation = company_sources("reputation")
    searched_reputation = company_sources("reputation", "search_result")
    if ((reputation == "找到相关评价" and not opened_reputation)
            or (reputation == "已检索未找到相关评价" and not (opened_reputation or searched_reputation))):
        result["reputation_status"] = "无法核查" if company_sources("reputation", "blocked") else "未记录核查"
        notes.append("缺少支持该评价结论的核查来源。")

    opened_risk = company_sources("recruitment_risk")
    checked_risk = any(opened_risk[subject] - opened_identity[subject]
                       for subject in opened_identity.keys() & opened_risk.keys())
    if result.get("risk") == "未发现明确线索" and not (
        result.get("identity_status") == "主体可查" and checked_risk
    ):
        result["risk"] = "待核实"
        notes.append("需留存同一主体已打开的身份来源及不同的招聘风险来源。")

    if notes:
        checks = result.get("pending_checks")
        checks = list(checks) if isinstance(checks, list) else [checks] if checks else []
        result["pending_checks"] = checks + [note for note in notes if note not in checks]
    return result


CATEGORIZED_VERDICT_VERSION = 2


def formal_application_decision(verdict: dict) -> str | None:
    """新判定和缓存判定共用正式申请规则；首次沟通另行判断。"""
    decision = verdict.get("decision")
    if verdict.get("level") == "UNFIT" or decision == "REJECT":
        return "REJECT"
    employment = verdict.get("employment")
    client = employment.get("is_major_client") if isinstance(employment, dict) else None
    # 旧版未限制客户标记的类型，有些记录用文字表示“是”。
    major_client = client is True or (isinstance(client, str) and client.strip().lower() in {"是", "true"})
    if verdict.get("level") == "UNCERTAIN" or verdict.get("is_major_company") is True or major_client:
        return "REVIEW"
    return decision


def normalize_verdict(raw: Any, *, job_url: str | None = None, categorized: bool = False) -> dict[str, Any]:
    """校验岗位判定，只保留判断字段。沟通和正式投递结果由执行端记录。"""
    if not isinstance(raw, dict):
        raise ValueError("判定必须是一个对象")

    def text(name: str, limit: int = 2000) -> str:
        value = raw.get(name)
        return str(value).strip()[:limit] if isinstance(value, (str, int, float)) else ""

    def words(name: str, limit: int = 20) -> list[str]:
        value = raw.get(name)
        if not isinstance(value, list):
            return []
        return [str(item).strip()[:300] for item in value if str(item).strip()][:limit]

    def notes_section(name: str, value: Any, *fields: str) -> dict[str, Any]:
        if not isinstance(value, dict):
            raise ValueError(f"{name} 必须是对象")
        if categorized and (unexpected := value.keys() - {*fields, "pending_checks"}):
            raise ValueError(f"{name} 有未定义字段：{', '.join(sorted(unexpected))}")
        empty_text = None if categorized else ""
        result = {}
        for field in fields:
            part = value.get(field, empty_text)
            if not isinstance(part, str):
                raise ValueError(f"{name}.{field} 必须是字符串，无内容时填空字符串")
            result[field] = part.strip()[:2000]
        checks = value.get("pending_checks", None if categorized else [])
        result["pending_checks"] = _string_items(checks, f"{name}.pending_checks")
        return result

    if categorized:
        if not isinstance(raw.get("reason"), str):
            raise ValueError("reason 必须是说明岗位胜任力的字符串")
        if raw.get("missing") not in (None, []):
            raise ValueError("新判定请将 missing 按入场条件、薪资作息、简历补充、技能或用工等分类提交")

    level = str(raw.get("level") or raw.get("fit_level") or "").strip().upper()
    level = _V3_LEVELS.get(level, level)
    if level not in job_store.MATCH_LEVELS:
        raise ValueError(f"level 必须是 {'/'.join(job_store.MATCH_LEVELS)} 之一，或提供 V3 的 fit_level")

    dimensions = raw.get("dimensions")
    if not isinstance(dimensions, dict):
        dimensions = {}

    reason = text("reason")
    if not reason:
        raise ValueError("必须给一句判断理由")

    normalized = {
        "level": level,
        "reason": reason,
        "evidence": _string_items(raw.get("evidence"), "evidence") if categorized else words("evidence"),
        "missing": words("missing"),
        "suggestion": text("suggestion", 500),
        "dimensions": {str(k)[:20]: str(v)[:40] for k, v in list(dimensions.items())[:12]},
    }
    if "decision" in raw:
        decision = text("decision").upper()
        if decision not in {"PASS", "REVIEW", "REJECT"}:
            raise ValueError("decision 必须是 PASS、REVIEW 或 REJECT")
        normalized["decision"] = decision
    if "review_reasons" in raw:
        if not isinstance(raw["review_reasons"], list):
            raise ValueError("review_reasons 必须是数组")
        normalized["review_reasons"] = words("review_reasons")
    if "resume_gaps" in raw:
        normalized["resume_gaps"] = _string_items(raw["resume_gaps"], "resume_gaps")
    if categorized or "entry_requirements" in raw:
        normalized["entry_requirements"] = notes_section(
            "entry_requirements", raw.get("entry_requirements"), "summary",
        )
    if categorized or "salary_and_conditions" in raw:
        terms = raw.get("salary_and_conditions")
        if not categorized and isinstance(terms, str):
            terms = {"salary_terms": terms}
        fields = ("salary_terms", "assessment") if categorized or (
            isinstance(terms, dict) and "assessment" in terms
        ) else ("salary_terms",)
        normalized["salary_and_conditions"] = notes_section("salary_and_conditions", terms, *fields)
    if "work_hours" in raw:
        if raw["work_hours"] is not None and not isinstance(raw["work_hours"], str):
            raise ValueError("work_hours 必须是字符串或 null")
        normalized["work_hours"] = text("work_hours", 120) or None
    for name in ("employment", "application_rules", "company_review", "resume_optimization"):
        if name not in raw:
            continue
        value = raw[name]
        if not isinstance(value, dict) and not (name == "resume_optimization" and value is None):
            raise ValueError(f"{name} 必须是对象")
        if categorized and name == "employment":
            major_client = value.get("is_major_client")
            if major_client is not None and type(major_client) is not bool:
                raise ValueError("employment.is_major_client 必须是布尔值或 null")
        normalized[name] = value
    for name in ("sources", "skill_gaps"):
        if name in raw:
            if not isinstance(raw[name], list):
                raise ValueError(f"{name} 必须是数组")
            normalized[name] = raw[name]
    if "company_review" in normalized:
        normalized["company_review"] = _normalize_company_review(
            normalized["company_review"], normalized.get("sources", []), job_url,
        )
    if "match_score" in raw:
        score = raw["match_score"]
        if score is not None and (type(score) is not int or not 0 <= score <= 100):
            raise ValueError("match_score 必须是 0 到 100 的整数或 null")
        normalized["match_score"] = score
    if "is_major_company" in raw:
        major = raw["is_major_company"]
        if major is not None and type(major) is not bool:
            raise ValueError("is_major_company 必须是布尔值或 null")
        normalized["is_major_company"] = major
    if "first_contact_requires_review" in raw:
        contact_review = raw["first_contact_requires_review"]
        if type(contact_review) is not bool:
            raise ValueError("first_contact_requires_review 必须是布尔值")
        normalized["first_contact_requires_review"] = contact_review
    decision = formal_application_decision(normalized)
    if decision is not None:
        normalized["decision"] = decision
    if level == "UNFIT":
        if "review_reasons" in normalized:
            normalized["review_reasons"] = []
        if "first_contact_requires_review" in normalized:
            normalized["first_contact_requires_review"] = False
    return normalized


def _refresh_review_snapshot(job: dict[str, Any], live: Any, sources: list[Any]) -> None:
    required = ("jd_text", "title", "company")
    if not isinstance(live, dict) or not all(
        isinstance(live.get(key), str) and live[key].strip() for key in required
    ):
        raise ValueError("复评需要原始链接上的当前 JD、岗位名称和招聘公司。")
    job_url = _source_url_key(job.get("job_url"))
    if not job_url or not any(
        isinstance(source, dict) and source.get("category") == "job_listing" and source.get("access") == "opened"
        and _source_url_key(source.get("url")) == job_url
        and all(isinstance(source.get(key), str) and source[key].strip() for key in ("subject", "finding"))
        for source in sources
    ):
        raise ValueError("复评需要附上已打开的岗位原始链接。无法打开时请报告需要当前 JD。")
    for key in (*required, "salary", "location", "degree", "experience", "hr_name"):
        value = live.get(key, "")
        if not isinstance(value, str):
            raise ValueError(f"live_job.{key} 必须是字符串")
        job[key] = value.strip()
    job["tags"] = _string_items(live.get("tags", []), "live_job.tags")
    job["jd_source"] = "live_verified"
    job["scraped_at"] = time.strftime("%Y-%m-%d %H:%M:%S")


def _record_career_reference(job: dict, verdict: dict, note: Any) -> None:
    # 已入队的旧任务沿用创建时的动作限制。
    if job.get("salary_scope") == "development_only":
        verdict["reference_only"] = True
    if note is None:
        return
    if not isinstance(note, dict) or deliver_config.below_salary_floor(job.get("salary", ""), job.get("salary_accept_k")):
        raise ValueError("高参考岗位需要有效笔记，低于薪资下限的岗位不收录。")
    fields = ("direction", "profile_basis", "jd_quote", "next_step")
    if any(not isinstance(note.get(key), str) or not 0 < len(note[key].strip()) <= 500 for key in fields):
        raise ValueError("发展笔记需包含方向、画像依据、JD 原句和下一步，每项最多 500 字。")
    if "".join(note["jd_quote"].split()) not in "".join(str(job.get("jd_text") or "").split()):
        raise ValueError("发展笔记的 JD 引文需要能在当前岗位正文中定位。")
    verdict["career_reference"] = {key: note[key].strip() for key in fields}


def submit(root: Path, task_id: int, token: str, verdict: Any) -> dict[str, Any]:
    """在同一事务回写判定并更新岗位列表，Agent 提交后即可查看。"""
    now = time.time()
    with closing(_connect(root)) as db, db:
        job_store.ensure_schema(db)
        db.execute("BEGIN IMMEDIATE")
        row = db.execute(f"SELECT * FROM {TABLE} WHERE task_id=?", (task_id,)).fetchone()
        _require_judging(db, row, token, allow_expired=True)
        job = json.loads(row["snapshot"] or "{}")
        job["job_id"] = row["job_id"]
        clean = normalize_verdict(
            verdict, job_url=job.get("job_url"),
            categorized=job.get("verdict_schema_version") == CATEGORIZED_VERDICT_VERSION,
        )
        snapshot = row["snapshot"]
        if job.get("jd_source") == "live_required":
            _refresh_review_snapshot(job, verdict.get("live_job"), clean.get("sources", []))
            snapshot = json.dumps(job, ensure_ascii=False)
        if job.get("salary_scope") == "development_only" and "career_reference" not in verdict:
            raise ValueError("请评估该高薪岗位的发展价值，提交 career_reference 笔记或明确填 null。")
        _record_career_reference(job, clean, verdict.get("career_reference"))
        db.execute(
            f"""UPDATE {TABLE} SET status='judged', snapshot=?, verdict=?, lease_token='',
                lease_until=0, updated_at=? WHERE task_id=?""",
            (snapshot, json.dumps(clean, ensure_ascii=False), now, task_id),
        )
        job_store.upsert_verdict(db, job, clean)
        row = db.execute(f"SELECT * FROM {TABLE} WHERE task_id=?", (task_id,)).fetchone()
    return _public(row)


def fail(root: Path, task_id: int, token: str, error: str) -> dict[str, Any]:
    """Agent 明确说判不了（比如 JD 读不到）。标 failed，脚本会停下报错。"""
    message = str(error or "").strip()[:500] or "未说明原因"
    now = time.time()
    with closing(_connect(root)) as db, db:
        db.execute("BEGIN IMMEDIATE")
        row = db.execute(f"SELECT * FROM {TABLE} WHERE task_id=?", (task_id,)).fetchone()
        _require_judging(db, row, token, allow_expired=True)
        db.execute(
            f"""UPDATE {TABLE} SET status='failed', error=?, lease_token='',
                lease_until=0, updated_at=? WHERE task_id=?""",
            (message, now, task_id),
        )
        row = db.execute(f"SELECT * FROM {TABLE} WHERE task_id=?", (task_id,)).fetchone()
    return _public(row)


def get(root: Path, task_id: int) -> dict[str, Any] | None:
    with closing(_connect(root)) as db:
        row = db.execute(f"SELECT * FROM {TABLE} WHERE task_id=?", (task_id,)).fetchone()
    return _public(row) if row else None


def read_claimed(root: Path, task_id: int, token: str, run_id: str) -> dict[str, Any]:
    """独立判岗任务用父任务转交的租约读取本岗。"""
    with closing(_connect(root)) as db:
        row = db.execute(f"SELECT * FROM {TABLE} WHERE task_id=?", (task_id,)).fetchone()
        _require_judging(db, row, token)
        if row["run_id"] != run_id:
            raise ValueError("这条任务不属于指定轮次")
        return _public(row)


def receipt(root: Path, task_id: int, run_id: str | None = None) -> dict[str, Any]:
    """事务提交后核对前端岗位表，只返回独立任务的保存回执。"""
    with closing(_connect(root)) as db:
        job_store.ensure_schema(db)
        row = db.execute(
            f"""SELECT t.task_id, t.job_id, t.run_id, t.status,
                       json_extract(nullif(t.verdict, ''), '$.level') AS level,
                       a.job_id AS frontend_job_id, a.match_level AS frontend_level
                FROM {TABLE} t LEFT JOIN {job_store.TABLE} a ON a.job_id=t.job_id
                WHERE t.task_id=?""", (task_id,),
        ).fetchone()
    if row is None:
        raise ValueError("任务不存在")
    if run_id is not None and row["run_id"] != run_id:
        raise ValueError("这条任务不属于指定轮次")
    return {
        **{key: row[key] for key in ("task_id", "job_id", "run_id", "status", "level")},
        "frontend_saved": bool(row["status"] == "judged" and row["frontend_job_id"]
                               and row["frontend_level"] == row["level"]),
    }


def latest(root: Path) -> dict[str, Any] | None:
    """最近一条任务，页面用来显示「正在等判定」。"""
    with closing(_connect(root)) as db:
        row = db.execute(f"SELECT * FROM {TABLE} ORDER BY task_id DESC LIMIT 1").fetchone()
    return _public(row) if row else None


def wait_for_verdict(
    root: Path, task_id: int, timeout: float | None = None, poll: float = 1.0
) -> dict[str, Any]:
    """脚本停在这一条上等判定。

    默认一直等到判定或明确失败。调用方主动指定正数时，超时抛 TimeoutError，
    不在缺少判定时继续发送。
    """
    seconds = normalize_wait_timeout(timeout)
    deadline = time.monotonic() + seconds if seconds else None
    while deadline is None or time.monotonic() < deadline:
        task = get(root, task_id)
        if task is None:
            raise RuntimeError("任务不见了，队列可能被清空")
        if task["status"] == "judged":
            return task
        if task["status"] == "failed":
            raise RuntimeError(task["error"] or "Agent 报告无法判断")
        time.sleep(max(0.2, poll))
    raise TimeoutError(f"等了 {int(seconds)} 秒没有收到判定")


def stats(root: Path) -> dict[str, int]:
    with closing(_connect(root)) as db:
        rows = db.execute(f"SELECT status, COUNT(*) AS n FROM {TABLE} GROUP BY status").fetchall()
    out = {"waiting": 0, "judging": 0, "judged": 0, "failed": 0}
    for row in rows:
        out[str(row["status"])] = int(row["n"])
    return out


def clear(root: Path) -> int:
    """清空判断队列，返回删了多少条。

    换新简历时旧任务全部作废：它们带着旧简历的方向和关键词，
    Agent 再领到会按旧标准判，比没有更糟。
    """
    with closing(_connect(root)) as db, db:
        count = db.execute(f"SELECT COUNT(*) FROM {TABLE}").fetchone()[0]
        db.execute(f"DELETE FROM {TABLE}")
    return int(count)
