"""求职端 V3 简历分析。网页和外部 Agent 共用本地任务。"""

from __future__ import annotations

import base64
import binascii
import hashlib
import io
import json
import secrets
import sqlite3
import time
import zipfile
from contextlib import closing
from pathlib import Path
from xml.etree import ElementTree

from . import deliver_config
from .screening_prompt import read_rules, stage_prompt

MAX_FILE_MB = 10
MAX_FILE_BYTES = MAX_FILE_MB * 1024 * 1024
MAX_UPLOAD_BODY = (MAX_FILE_BYTES + 2) // 3 * 4 + 32_768
LEASE_SECONDS = 1800
WORD_NS = "{http://schemas.openxmlformats.org/wordprocessingml/2006/main}"


def _extract_resume(filename: str, content: bytes) -> str:
    suffix = Path(filename).suffix.lower()
    if suffix == ".txt":
        try:
            text = content.decode("utf-8-sig")
        except UnicodeDecodeError:
            try:
                text = content.decode("gb18030")
            except UnicodeDecodeError as exc:
                raise ValueError("TXT 无法解码，请另存为 UTF-8。") from exc
    elif suffix == ".docx":
        try:
            with zipfile.ZipFile(io.BytesIO(content)) as archive:
                entry = archive.getinfo("word/document.xml")
                if entry.file_size > MAX_FILE_BYTES:
                    raise ValueError("DOCX 正文太大，请删减后重试。")
                document = ElementTree.fromstring(archive.read(entry))
        except (KeyError, zipfile.BadZipFile, ElementTree.ParseError) as exc:
            raise ValueError("DOCX 无法读取，请重新导出。") from exc
        text = "\n".join(
            "".join(run.text or "" for run in paragraph.iter(WORD_NS + "t"))
            for paragraph in document.iter(WORD_NS + "p")
        )
    elif suffix == ".pdf":
        try:
            from pypdf import PdfReader
            from pypdf.errors import PdfReadError
        except ImportError as exc:
            raise ValueError("读取 PDF 需要安装 pypdf，或使用 DOCX、TXT。") from exc
        try:
            reader = PdfReader(io.BytesIO(content))
            if reader.is_encrypted:
                raise ValueError("请提供未加密的 PDF。")
            if len(reader.pages) > 50:
                raise ValueError("PDF 页数超过 50 页，请删减后重试。")
            text = "\n".join(page.extract_text() or "" for page in reader.pages)
        except PdfReadError as exc:
            raise ValueError("PDF 无法读取，请重新导出。") from exc
    else:
        raise ValueError("请选择 PDF、DOCX 或 TXT；旧版 DOC 请先另存为 DOCX。")
    text = text.strip()
    if not text:
        raise ValueError("简历没有可提取的文字，请使用文本版 PDF、DOCX 或 TXT。")
    if len(text) > 80_000:
        raise ValueError("简历正文太长，请删减后重试。")
    return text


def _has_profile_evidence(profile: dict, keywords: list[str]) -> bool:
    # 兼容旧画像的经历短句；技能标签本身不能充当交付或材料缺口说明。
    labels = {word.strip().casefold() for word in keywords}
    skills = profile.get("skills")
    if isinstance(skills, list):
        labels.update(word.strip().casefold() for word in skills if isinstance(word, str))
    labels.update({"", "无", "暂无", "无资料", "未知", "待补充", "待核实", "未说明", "未提供"})

    def has_detail(value: object) -> bool:
        return isinstance(value, str) and value.strip().casefold() not in labels

    if has_detail(profile.get("evidence_limits")):
        return True
    for key in ("experience_evidence", "experience", "projects"):
        entries = profile.get(key, [])
        if key == "experience_evidence" and not isinstance(entries, list):
            continue
        if not isinstance(entries, list):
            entries = [entries]
        for entry in entries:
            if isinstance(entry, dict):
                source = entry.get("experience")
                if key == "experience_evidence" and (not isinstance(source, str) or not source.strip()):
                    continue
                if has_detail(entry.get("contribution")):
                    return True
            elif key != "experience_evidence" and has_detail(entry):
                return True
    return False


def _validate_result(result: dict) -> dict:
    if not isinstance(result, dict):
        raise ValueError("分析结果必须是 JSON 对象。")
    if result.get("stage") != "简历分析" or result.get("status") != "等待用户确认":
        raise ValueError("请提交 V3 第一阶段结果，状态应为「等待用户确认」。")
    directions = result.get("directions")
    search_terms = result.get("search_terms")
    keywords = result.get("keywords")
    profile = result.get("resume_analysis")
    if (not isinstance(directions, list) or not isinstance(search_terms, list)
            or not isinstance(keywords, list) or not isinstance(profile, dict)):
        raise ValueError("结果需要包含简历画像、方向数组、搜索词数组和关键词数组。")
    if result.get("selection_confirmed") or result.get("jobs") or result.get("recommendations"):
        raise ValueError("第一阶段应保留待确认状态，岗位和推荐列表应为空。")
    sources = result.get("sources")
    if not isinstance(sources, list) or not any(
        isinstance(item, dict) and str(item.get("url", "")).startswith(("https://", "http://"))
        for item in sources
    ):
        raise ValueError("V3 要求联网分析方向，请附招聘或行业来源。")
    details = []
    for item in directions:
        if not isinstance(item, dict) or any(
            not isinstance(item.get(key), str) or not item[key].strip() for key in ("direction", "source", "basis")
        ):
            raise ValueError("每个建议方向都需要名称、来源和依据（用户经历或自述技能如何对应市场职责）。")
        details.append({key: item[key].strip() for key in ("direction", "source", "basis")})
    names = [item["direction"] for item in details]
    if not all(isinstance(name, str) for name in names + search_terms + keywords):
        raise ValueError("方向、搜索词和关键词必须包含可显示的文字。")
    # normalize 会为旧配置截词、限量；新分析应让模型修正，不能把建议静默截断。
    for label, words, max_len, max_count in (
        ("建议方向名称", names, deliver_config.MAX_DIRECTION_LEN, deliver_config.MAX_DIRECTIONS),
        ("岗位搜索词", search_terms, deliver_config.MAX_SEARCH_TERM_LEN, deliver_config.MAX_SEARCH_TERMS),
        ("经历与技能关键词", keywords, deliver_config.MAX_KEYWORD_LEN, deliver_config.MAX_KEYWORDS),
    ):
        unique = set()
        for index, word in enumerate(words, 1):
            word = word.strip()
            if len(word) > max_len:
                raise ValueError(f"{label}第 {index} 项最多 {max_len} 字，请缩短后重新提交。")
            if word:
                unique.add(word.lower())
        if len(unique) > max_count:
            raise ValueError(f"{label}最多 {max_count} 个，请合并或删减后重新提交。")
    cleaned = deliver_config.normalize({
        "directions": names, "search_terms": search_terms, "keywords": keywords,
    })
    if cleaned["directions"] and not cleaned["search_terms"]:
        raise ValueError("有求职方向时，请至少提供一个对应的岗位搜索词。")
    if cleaned["directions"] and not _has_profile_evidence(profile, keywords):
        raise ValueError("推荐了方向，请在画像 experience_evidence 中写明经历出处（experience）和本人任务或产出"
                         "（contribution）。课程、作品或练习均可；材料确实未说明时，用 evidence_limits 写清"
                         "哪项任务或责任无法确认。请按现有材料补充后重新提交。")
    normalized = {
        "directions": cleaned["directions"],
        "search_terms": cleaned["search_terms"],
        "keywords": cleaned["keywords"],
        "resume_analysis": profile,
        "direction_details": details,
        "sources": sources,
    }
    if len(json.dumps(normalized, ensure_ascii=False, allow_nan=False)) > 200_000:
        raise ValueError("分析结果过长，请简化后提交。")
    return normalized


def _new_words(words: list[str], known: list[str]) -> list[str]:
    seen = {word.casefold() for word in known}
    new = []
    for word in words:
        if word.casefold() not in seen:
            new.append(word)
            seen.add(word.casefold())
    return new


def _direction_suggestions(raw, review):
    if not isinstance(raw, list):
        raise ValueError("请提交补充方向数组；没有新方向时传空数组。")
    if len(raw) > deliver_config.MAX_DIRECTIONS:
        raise ValueError(f"补充方向最多 {deliver_config.MAX_DIRECTIONS} 项，请合并后重新提交。")
    draft, excluded = review["draft"], review["excluded"]
    known_dirs = draft["directions"] + excluded["directions"]
    # 搜索词留空时，执行端会按方向搜索。
    known_terms = (draft["search_terms"] or draft["directions"]) + excluded["search_terms"]
    suggestions = []
    for item in raw:
        if not isinstance(item, dict):
            raise ValueError("每个补充方向都需要方向、搜索词和依据。")
        name, reason, terms = (item.get(key) for key in ("direction", "reason", "search_terms"))
        if (not isinstance(name, str) or not 0 < len(name.strip()) <= deliver_config.MAX_DIRECTION_LEN
                or not isinstance(reason, str) or not 0 < len(reason.strip()) <= 500
                or not isinstance(terms, list) or not terms or not all(
                    isinstance(term, str) and 0 < len(term.strip()) <= deliver_config.MAX_SEARCH_TERM_LEN
                    for term in terms)):
            raise ValueError("补充方向需提供有效名称、可搜索的岗位词和简短依据。")
        name = name.strip()
        new_terms = _new_words([term.strip() for term in terms], known_terms)
        if len(new_terms) > deliver_config.MAX_SEARCH_TERMS:
            raise ValueError(f"每个补充方向的搜索词最多 {deliver_config.MAX_SEARCH_TERMS} 个，请合并后重新提交。")
        if _new_words([name], known_dirs) and new_terms:
            suggestions.append({"direction": name, "search_terms": new_terms, "reason": reason.strip()})
            known_dirs.append(name)
    return suggestions


class AnalysisStore:
    def __init__(self, root: Path):
        self.root = root
        self.path = root / "data" / "job_search_analysis.sqlite3"
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with closing(self._connect()) as db, db:
            db.execute("""
                CREATE TABLE IF NOT EXISTS resume_analysis (
                    analysis_id TEXT PRIMARY KEY,
                    fingerprint TEXT NOT NULL UNIQUE,
                    filename TEXT NOT NULL,
                    resume_text TEXT NOT NULL,
                    prompt TEXT NOT NULL,
                    config TEXT NOT NULL,
                    status TEXT NOT NULL,
                    created_at REAL NOT NULL,
                    lease_token TEXT,
                    lease_until REAL,
                    worker_id TEXT,
                    result TEXT,
                    confirmed_config TEXT,
                    direction_review TEXT,
                    error TEXT
                )
            """)
            if "direction_review" not in {col["name"] for col in db.execute("PRAGMA table_info(resume_analysis)")}:
                db.execute("BEGIN IMMEDIATE")
                # 网页和 MCP 可能同时首次打开旧库。
                if "direction_review" not in {col["name"] for col in db.execute("PRAGMA table_info(resume_analysis)")}:
                    db.execute("ALTER TABLE resume_analysis ADD COLUMN direction_review TEXT")

    def _connect(self) -> sqlite3.Connection:
        db = sqlite3.connect(self.path, timeout=10)
        db.row_factory = sqlite3.Row
        return db

    @staticmethod
    def _row(db: sqlite3.Connection, analysis_id: str) -> sqlite3.Row:
        row = db.execute("SELECT * FROM resume_analysis WHERE analysis_id=?", (analysis_id,)).fetchone()
        if row is None:
            raise KeyError("分析任务不存在。")
        return row

    @staticmethod
    def _public(row: sqlite3.Row) -> dict:
        status = row["status"]
        if status in ("processing", "review_processing") and row["lease_until"] <= time.time():
            status = status.replace("processing", "pending")
        review = json.loads(row["direction_review"] or "{}")
        return {
            "analysis_id": row["analysis_id"],
            "filename": row["filename"],
            "status": status,
            "result": json.loads(row["result"]) if row["result"] else None,
            "config": json.loads(row["confirmed_config"]) if row["confirmed_config"] else None,
            "review_id": review.get("id", ""),
            "direction_review": {key: review[key] for key in ("added", "draft", "suggestions")}
            if status.startswith("review_") else None,
            "error": row["error"],
        }

    def start(self, filename: str, content_base64: str, config: dict) -> dict:
        if not isinstance(filename, str) or not filename.strip() or len(filename) > 255:
            raise ValueError("请选择有效的简历文件。")
        filename = filename.replace("\\", "/").rsplit("/", 1)[-1]
        try:
            if not isinstance(content_base64, str) or len(content_base64) > MAX_UPLOAD_BODY:
                raise ValueError(f"简历文件最大支持 {MAX_FILE_MB} MB。")
            content = base64.b64decode(content_base64, validate=True)
        except (binascii.Error, UnicodeError) as exc:
            raise ValueError("简历上传内容无效。") from exc
        if not 0 < len(content) <= MAX_FILE_BYTES:
            raise ValueError(f"请选择非空且不超过 {MAX_FILE_MB} MB 的简历。")

        template = read_rules(self.root, "ai_screening_v3.md")
        prompt = stage_prompt(self.root, template, "resume_directions")
        resume_text = _extract_resume(filename, content)
        analysis_id = secrets.token_hex(16)
        fingerprint = hashlib.sha256(content).hexdigest()
        preferences = dict(config) if isinstance(config, dict) else {}
        preferences.update(directions=[], search_terms=[], keywords=[], combined_query="")
        with closing(self._connect()) as db, db:
            db.execute("BEGIN IMMEDIATE")
            settings = deliver_config.normalize(preferences, base=deliver_config.load(self.root))
            db.execute("DELETE FROM resume_analysis")
            db.execute("""
                INSERT INTO resume_analysis
                    (analysis_id, fingerprint, filename, resume_text, prompt, config, status, created_at)
                VALUES (?, ?, ?, ?, ?, ?, 'pending', ?)
            """, (analysis_id, fingerprint, filename, resume_text, prompt,
                  json.dumps(settings, ensure_ascii=False), time.time()))
            # 文件通过校验后再清除上一份简历的搜索条件。保存失败时回滚分析任务的替换。
            deliver_config.save(self.root, settings)
            return self._public(self._row(db, analysis_id))

    def get(self, analysis_id: str) -> dict:
        with closing(self._connect()) as db:
            return self._public(self._row(db, analysis_id))

    def get_resume_text(self, analysis_id: str) -> str:
        """按分析编号读取原文，供总结核对措辞；不替换已确认画像。"""
        with closing(self._connect()) as db:
            return self._row(db, analysis_id)["resume_text"]

    def current_id(self) -> str:
        with closing(self._connect()) as db:
            row = db.execute("SELECT analysis_id FROM resume_analysis ORDER BY created_at DESC LIMIT 1").fetchone()
            return row["analysis_id"] if row else ""

    def has_open_direction_review(self) -> bool:
        with closing(self._connect()) as db:
            return db.execute("SELECT 1 FROM resume_analysis WHERE status GLOB 'review_*' LIMIT 1").fetchone() is not None

    def get_confirmed_profile(self, analysis_id: str, *, include_research: bool = False) -> dict:
        """给判岗阶段读取已确认的画像，不传递简历正文。"""
        with closing(self._connect()) as db:
            row = self._row(db, analysis_id)
        if row["status"] != "confirmed":
            raise ValueError("请先确认简历分析结果。")
        try:
            result = json.loads(row["result"] or "null")
            config = json.loads(row["confirmed_config"] or "null")
        except json.JSONDecodeError as exc:
            raise ValueError("已确认的简历画像或设置无法读取。") from exc
        profile = result.get("resume_analysis") if isinstance(result, dict) else None
        if not isinstance(profile, dict) or not isinstance(config, dict):
            raise ValueError("已确认的简历画像或设置缺失，请重新完成简历分析。")
        suggested = {word.casefold() for word in result.get("keywords", []) if isinstance(word, str)}
        # 保留用户补充来源，不把新词悄悄写成简历原有经历。
        added = [word for word in config.get("keywords", []) if word.casefold() not in suggested]
        confirmed = {"analysis_id": row["analysis_id"], "resume_filename": row["filename"],
                     "resume_analysis": profile, "confirmed_config": config, "user_added_keywords": added}
        if include_research:
            review = json.loads(row["direction_review"] or "{}")
            details = result.get("direction_details", []) + review.get("accepted_notes", [])
            names = {name.casefold() for name in config.get("directions", [])}
            confirmed["direction_research"] = {
                "directions": config.get("directions", []),
                "basis": [item for item in details if isinstance(item, dict)
                          and str(item.get("direction", "")).casefold() in names],
                "sources": result.get("sources", []),
            }
        return confirmed

    def claim(self, worker_id: str, analysis_id: str | None = None) -> dict | None:
        now = time.time()
        with closing(self._connect()) as db, db:
            db.execute("BEGIN IMMEDIATE")
            row = db.execute("""
                SELECT * FROM resume_analysis
                WHERE (? IS NULL OR analysis_id=?) AND
                    (status IN ('pending', 'review_pending')
                    OR (status IN ('processing', 'review_processing') AND lease_until<=?))
                ORDER BY created_at LIMIT 1
            """, (analysis_id, analysis_id, now)).fetchone()
            if row is None:
                return None
            token = secrets.token_urlsafe(24)
            reviewing = row["status"].startswith("review_")
            db.execute("""
                UPDATE resume_analysis SET status=?, lease_token=?, lease_until=?, worker_id=?
                WHERE analysis_id=?
            """, ("review_processing" if reviewing else "processing", token, now + LEASE_SECONDS, worker_id, row["analysis_id"]))
            if reviewing:
                review = json.loads(row["direction_review"])
                original = json.loads(row["result"])
                draft = review["draft"]
                return {
                    "task_kind": "direction_review", "analysis_id": row["analysis_id"],
                    "lease_token": token, "lease_seconds": LEASE_SECONDS, "lease_until": now + LEASE_SECONDS,
                    "prompt": row["prompt"],
                    "resume_analysis": original["resume_analysis"], "sources": original["sources"],
                    "added_skills": review["added"],
                    "draft": {key: draft[key] for key in ("directions", "search_terms", "keywords", "city")},
                    "excluded": review["excluded"],
                    "instructions": "结合新增技能自述、画像中的真实交付、用户编辑的方向和岗位市场叫法，"
                    "只建议原搜索范围未覆盖且有依据的新方向。已有来源不足时核对公开岗位资料。"
                    "尊重已删除项；工具熟悉度不能证明独立交付。通过 submit_direction_review 返回"
                    "方向、可直接检索的岗位词和简短依据，无新方向传 []。长处理期间可调用 renew_job_search_analysis 续租，"
                    "租约不是分析截止；无法完成时调用 fail_job_search_analysis。",
                }
            config = json.loads(row["config"])
            return {
                "task_kind": "resume_analysis",
                "analysis_id": row["analysis_id"],
                "lease_token": token,
                "lease_seconds": LEASE_SECONDS,
                "lease_until": now + LEASE_SECONDS,
                "filename": row["filename"],
                "prompt": row["prompt"],
                "instructions": (
                    "以 prompt 中的 V3 为判断规则，将 resume_text、preferences、search_config 用作输入。"
                    "仅完成第一阶段：读简历、联网分析方向、返回等待用户确认的 V3 JSON。"
                    "JD 为空，当前不找具体岗位。由服务保存档案并回填页面，"
                    "将 JSON 对象交给 submit_job_search_analysis。若无法联网，"
                    "调用 fail_job_search_analysis 说明原因。长处理期间可用 renew_job_search_analysis 续租。"
                ),
                "resume_text": row["resume_text"],
                "preferences": {
                    "preselected_directions": config["directions"],
                    "keywords": config["keywords"],
                    "city": config["city"],
                    "salary_range_k": deliver_config.salary_range(config),
                },
                "search_config": {**config, "selection_confirmed": False},
            }

    def renew(self, analysis_id: str, lease_token: str) -> dict:
        """原凭证仍有效时延续占用；过期但尚未被接管也可恢复，不重传简历。"""
        if not isinstance(lease_token, str) or not lease_token.strip():
            raise ValueError("请提供有效的任务领取凭证。")
        with closing(self._connect()) as db, db:
            db.execute("BEGIN IMMEDIATE")
            row = self._row(db, analysis_id)
            if (row["status"] not in {"processing", "review_processing"}
                    or not secrets.compare_digest(row["lease_token"] or "", lease_token)):
                raise ValueError("任务已结束或领取凭证已被替换，请查看已有任务状态，无需重新上传。")
            until = time.time() + LEASE_SECONDS
            db.execute("UPDATE resume_analysis SET lease_until=? WHERE analysis_id=?", (until, analysis_id))
            return {"analysis_id": analysis_id, "status": row["status"],
                    "lease_seconds": LEASE_SECONDS, "lease_until": until}

    def _finish(self, analysis_id: str, lease_token: str, status: str, result=None, error=None) -> dict:
        with closing(self._connect()) as db, db:
            changed = db.execute("""
                UPDATE resume_analysis SET status=?, result=?, error=?, lease_token=NULL, lease_until=NULL
                WHERE analysis_id=? AND status='processing' AND lease_token=?
            """, (status, result, error, analysis_id, lease_token)).rowcount
            if not changed:
                raise ValueError("任务已结束或领取凭证已被替换，请查看已有任务状态。")
            return self._public(self._row(db, analysis_id))

    def submit(self, analysis_id: str, lease_token: str, result: dict) -> dict:
        output = _validate_result(result)
        return self._finish(analysis_id, lease_token, "ready", json.dumps(output, ensure_ascii=False))

    def fail(self, analysis_id: str, lease_token: str, error: str) -> dict:
        with closing(self._connect()) as db, db:
            changed = db.execute("""
                UPDATE resume_analysis SET status=CASE status WHEN 'review_processing' THEN 'review_failed'
                    ELSE 'failed' END, error=?, lease_token=NULL, lease_until=NULL
                WHERE analysis_id=? AND status IN ('processing','review_processing')
                  AND lease_token=?
            """, (error.strip()[:500], analysis_id, lease_token)).rowcount
            if not changed:
                raise ValueError("任务已结束或领取凭证已被替换，请查看已有任务状态。")
            return self._public(self._row(db, analysis_id))

    def _save_confirmed(self, db, analysis_id, config, review):
        saved = deliver_config.save(self.root, config)
        db.execute("""
            UPDATE resume_analysis SET status='confirmed', confirmed_config=?, direction_review=?,
                lease_token=NULL, lease_until=NULL, error=NULL WHERE analysis_id=?
        """, (json.dumps(saved, ensure_ascii=False), json.dumps(review, ensure_ascii=False), analysis_id))

    def submit_direction_review(self, analysis_id: str, lease_token: str, suggestions: list) -> dict:
        with closing(self._connect()) as db, db:
            db.execute("BEGIN IMMEDIATE")
            row = self._row(db, analysis_id)
            if row["status"] != "review_processing" or row["lease_token"] != lease_token:
                raise ValueError("方向复核已结束或凭证已被替换，请查看已有任务状态。")
            review = json.loads(row["direction_review"])
            review["suggestions"] = _direction_suggestions(suggestions, review)
            if review["suggestions"]:
                db.execute("""
                    UPDATE resume_analysis SET status='review_ready', direction_review=?,
                        lease_token=NULL, lease_until=NULL WHERE analysis_id=?
                """, (json.dumps(review, ensure_ascii=False), analysis_id))
            else:
                self._save_confirmed(db, analysis_id, review["draft"], {
                    "id": review["id"], "excluded": review["excluded"], "accepted_notes": review.get("accepted_notes", []),
                })
            return self._public(self._row(db, analysis_id))

    def confirm(self, analysis_id: str, config: dict) -> dict:
        if not all(isinstance(config.get(key), list) for key in ("directions", "keywords")):
            raise ValueError("请提交确认后的求职方向、岗位搜索词和技能关键词。")
        with closing(self._connect()) as db, db:
            db.execute("BEGIN IMMEDIATE")
            row = self._row(db, analysis_id)
            status = row["status"]
            review = json.loads(row["direction_review"] or "{}")
            if status in {"review_pending", "review_processing"}:
                if deliver_config.normalize(config, base=review["draft"]) != review["draft"]:
                    raise ValueError("已有另一份修改正在复核，请刷新页面查看。")
                return self._public(row)
            if status not in {"ready", "confirmed", "review_ready", "review_failed"}:
                raise ValueError("请等待 AI 分析完成后再确认。")
            if ("review_id" in config or status.startswith("review_")) and config.get("review_id") != review.get("id", ""):
                raise ValueError("方向复核结果已更新，请刷新页面后保存。")
            original = json.loads(row["result"])
            previous = json.loads(row["confirmed_config"] or "{}")
            draft = deliver_config.normalize(config, base=deliver_config.load(self.root))
            offered = review.get("suggestions", [])
            accepted_notes = list(review.get("accepted_notes", []))
            if status == "review_ready":
                choices = config.get("selected_directions")
                if not isinstance(choices, list) or not all(
                    isinstance(name, str) and any(item["direction"] == name for item in offered) for name in choices
                ):
                    raise ValueError("请在网页查看补充方向后再次保存。")
                # 搜索词原来留空时保留原方向的检索顺序，再追加用户选中的词。
                terms = list(draft["search_terms"] or draft["directions"])
                for item in offered:
                    if item["direction"] in choices:
                        accepted_notes.append(item)
                        draft["directions"] += _new_words([item["direction"]], draft["directions"])
                        terms += _new_words(item["search_terms"], terms)
                if choices:
                    draft["search_terms"] = terms
            deliver_config.validate_search_scope(draft)
            accepted_notes = [item for item in accepted_notes if item["direction"] in draft["directions"]]
            excluded = {}
            for key in ("directions", "search_terms"):
                seen = (review.get("excluded", {}).get(key, []) + original.get(key, []) + previous.get(key, [])
                        + review.get("draft", {}).get(key, []))
                for item in offered:
                    seen += [item["direction"]] if key == "directions" else item["search_terms"]
                excluded[key] = _new_words(seen, draft[key])
            known = original["keywords"] + previous.get("keywords", [])
            if status == "review_ready":
                known += review["draft"]["keywords"]
            elif status == "review_failed":
                known += review.get("reviewed", [])
            added = _new_words(draft["keywords"], known)
            if added:
                review = {"id": secrets.token_hex(12), "draft": draft, "added": added,
                          "accepted_notes": accepted_notes, "reviewed": _new_words(draft["keywords"], added), "excluded": excluded, "suggestions": []}
                db.execute("""
                    UPDATE resume_analysis SET status='review_pending', direction_review=?, error=NULL
                    WHERE analysis_id=?
                """, (json.dumps(review, ensure_ascii=False), analysis_id))
            else:
                self._save_confirmed(db, analysis_id, draft, {
                    "id": secrets.token_hex(12), "excluded": excluded, "accepted_notes": accepted_notes,
                })
            return self._public(self._row(db, analysis_id))
