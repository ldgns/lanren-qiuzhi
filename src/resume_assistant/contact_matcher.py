"""把「一份姓名表格」对到 BOSS 里的具体候选人。

只读本地数据（AI 队列快照 / 筛选日志 / 审核队列），**不碰网页**，所以跑多少遍
都不影响正在进行的任务，也没有任何风控风险。

为什么需要它：BOSS 上同名的人不少，而「测试壬」「王女士」这类脱敏名根本没法
唯一确定。所以匹配结果分四档，只有「唯一命中」的才允许进入下一步（发话术、
申请交换微信），其余必须人工确认。
"""

from __future__ import annotations

import argparse
import csv
import json
import re
import sqlite3
import zipfile
from dataclasses import dataclass, field
from pathlib import Path
from typing import Iterable, Sequence
from xml.etree import ElementTree as ET

#: 姓名列可能的表头（小写比较），按优先级排列。
_NAME_HEADERS = ("姓名", "名字", "候选人", "应聘者", "称呼", "name", "candidate")

#: 「测试壬」「测试乙」这类是 BOSS 的脱敏名，天生无法区分。
_MASKED_SUFFIX = re.compile(r"(先生|女士|小姐|同学)$")

#: 「测试己（南京大学）」里的括号备注，可当消歧提示。
_HINT = re.compile(r"[（(]\s*([^）)]{2,24})\s*[）)]")

_WS = re.compile(r"[\s\u3000]+")

#: 证据串里的学校名：``学校命中：南京大学（985）`` / ``学校不符（重庆理工大学，要求…）
_SCHOOL_OK = re.compile(r"学校命中：([^（(;；]{2,40})")
_SCHOOL_BAD = re.compile(r"学校不符（([^，,）)]{2,40})")


@dataclass
class Person:
    """本地记录里的一个候选人（按 geekId 唯一）。"""

    candidate_id: str
    name: str
    school: str = ""
    major: str = ""
    degree: str = ""
    last_seen: str = ""
    sources: set[str] = field(default_factory=set)


@dataclass
class MatchResult:
    raw: str
    name: str
    status: str
    confidence: str
    person: Person | None = None
    others: list[Person] = field(default_factory=list)
    note: str = ""
    phone: str = ""


def _norm(name: str) -> str:
    """去掉所有空白和首尾标点，只留可比对的部分。"""
    text = _WS.sub("", str(name or ""))
    return text.strip("　.,，、;；:：-—_*")


def _split_hint(raw: str) -> tuple[str, str]:
    """把「测试己（南京大学）」拆成姓名和消歧提示。"""
    text = str(raw or "").strip()
    hints = _HINT.findall(text)
    name = _HINT.sub("", text).strip()
    return name, (hints[0].strip() if hints else "")


def _school_from_evidence(evidence: str) -> str:
    for pattern in (_SCHOOL_OK, _SCHOOL_BAD):
        found = pattern.search(str(evidence or ""))
        if found:
            return found.group(1).strip()
    return ""


def _add(index: dict[str, dict[str, Person]], name: str, person_id: str, **fields: str) -> None:
    key = _norm(name)
    if not key or not person_id:
        return
    bucket = index.setdefault(key, {})
    item = bucket.get(person_id)
    if item is None:
        item = Person(candidate_id=person_id, name=str(name).strip())
        bucket[person_id] = item
    for attr, value in fields.items():
        value = (value or "").strip()
        if value and not getattr(item, attr, ""):
            setattr(item, attr, value)


def load_local_index(root: Path) -> dict[str, dict[str, Person]]:
    """汇总三处本地记录：姓名 → {geekId: Person}。"""
    index: dict[str, dict[str, Person]] = {}

    # 1) AI 队列：有教育经历快照，最适合用来消歧。
    db = root / "data" / "resume_assistant.sqlite3"
    if db.exists():
        try:
            con = sqlite3.connect(f"file:{db}?mode=ro", uri=True)
            for name, cid, snap, updated in con.execute(
                "select candidate_name, candidate_id, snapshot_json, updated_at from ai_jobs"
            ):
                school = major = degree = ""
                try:
                    cand = (json.loads(snap or "{}") or {}).get("candidate") or {}
                    entries = cand.get("education_entries") or []
                    if entries:
                        school = str(entries[0].get("school") or "")
                        major = str(entries[0].get("major") or "")
                        degree = str(entries[0].get("degree") or "")
                except (ValueError, AttributeError, TypeError):
                    pass
                stamp = ""
                try:
                    import datetime

                    stamp = datetime.datetime.fromtimestamp(float(updated)).strftime("%Y-%m-%d %H:%M")
                except (TypeError, ValueError, OSError):
                    stamp = ""
                _add(
                    index,
                    name,
                    str(cid or ""),
                    school=school,
                    major=major,
                    degree=degree,
                    last_seen=stamp,
                )
                if (name or "") and (cid or ""):
                    index[_norm(name)][str(cid)].sources.add("ai_jobs")
            con.close()
        except sqlite3.Error:
            pass

    # 2) 筛选日志：覆盖最广，学校名写在证据串里。
    log = root / "data" / "screening_log.csv"
    if log.exists():
        try:
            with log.open(encoding="utf-8-sig", newline="") as handle:
                for row in csv.DictReader(handle):
                    _add(
                        index,
                        row.get("candidate_name", ""),
                        row.get("candidate_id", ""),
                        school=_school_from_evidence(row.get("evidence", "")),
                        last_seen=(row.get("timestamp", "") or "")[:16],
                    )
                    name, cid = row.get("candidate_name", ""), row.get("candidate_id", "")
                    if name and cid:
                        index.setdefault(_norm(name), {}).setdefault(
                            cid, Person(candidate_id=cid, name=name.strip())
                        ).sources.add("screening_log")
        except (OSError, csv.Error):
            pass

    # 3) 审核队列：补上没进 AI 队列、也没写进日志的人。
    for filename in ("review_queue.csv", "review_queue_pending.csv"):
        path = root / "data" / filename
        if not path.exists():
            continue
        try:
            with path.open(encoding="utf-8-sig", newline="") as handle:
                for row in csv.DictReader(handle):
                    name, cid = row.get("candidate_name", ""), row.get("candidate_id", "")
                    if not name or not cid:
                        continue
                    _add(
                        index, name, cid,
                        school=_school_from_evidence(row.get("evidence", "")),
                        last_seen=(row.get("timestamp", "") or "")[:16],
                    )
                    index.setdefault(_norm(name), {}).setdefault(
                        cid, Person(candidate_id=cid, name=name.strip())
                    ).sources.add("review_queue")
        except (OSError, csv.Error):
            continue

    return index


def _read_csv_rows(path: Path) -> list[list[str]]:
    for encoding in ("utf-8-sig", "gbk", "utf-8"):
        try:
            with path.open(encoding=encoding, newline="") as handle:
                return [row for row in csv.reader(handle)]
        except (UnicodeDecodeError, OSError):
            continue
    return []


#: 表头里出现这些词，就认为这一列是姓名。BOSS 导出的表头往往不是干净的「姓名」，
#: 常见写法：「姓名/用户名」「候选人姓名」「姓名(必填)」。所以用「包含」判断。
_NAME_HINTS = ("姓名", "名字", "候选人", "应聘者", "称呼", "昵称", "用户名", "name", "candidate")

#: 手机号列的表头。导入表里通常叫「手机号」「联系电话」，也见过「手机号码」。
_PHONE_HINTS = ("手机", "电话", "联系方式", "phone", "mobile", "tel")

#: 姓名不像这些东西：纯数字（用户ID、手机号）、带单位/公司后缀的表头词。
_DIGITS = re.compile(r"^[\d\s.,:+-]+$")
_NOT_NAME = ("姓名", "名字", "候选人", "岗位", "公司", "大学", "渠道", "时间", "归属", "手机")

#: 导出表里偶尔混进平台占位名（未设置姓名时 BOSS 会写「BOSS直聘」），
#: 当成人去匹配只会白跑一趟，直接跳过并告诉用户跳过了几个。
_NOT_PERSON = {
    "boss直聘", "boss", "系统", "管理员", "匿名", "匿名用户",
    "求职者", "test", "测试", "null", "none", "-",
}


@dataclass
class ParsedTable:
    """一次读表的结果：除了姓名，还带上「从哪张表、哪一列读到的」，页面要显示这个。"""

    names: list[str]
    column: int = 0
    header: str = ""
    sheet: str = ""
    rows: int = 0
    note: str = ""
    skipped: int = 0
    #: 姓名 → 手机号。同名的唯一可核对依据：BOSS 里同名的人长得一样，
    #: 但手机号只有一个。
    phones: dict[str, str] = field(default_factory=dict)


def _xlsx_sheets(path: Path) -> list[tuple[str, list[list[str]]]]:
    """读出 xlsx 里所有工作表（顺序与 Excel 一致）。

    不依赖 openpyxl：xlsx 就是 zip + xml。``sharedStrings`` 是全局索引表，
    ``workbook.xml`` 给出表名与 sheet 文件的对应关系。
    """
    ns = "{http://schemas.openxmlformats.org/spreadsheetml/2006/main}"
    rns = "{http://schemas.openxmlformats.org/officeDocument/2006/relationships}"
    try:
        with zipfile.ZipFile(path) as archive:
            files = archive.namelist()
            shared: list[str] = []
            if "xl/sharedStrings.xml" in files:
                root = ET.fromstring(archive.read("xl/sharedStrings.xml"))
                for node in root.findall(f"{ns}si"):
                    shared.append("".join(text.text or "" for text in node.iter(f"{ns}t")))

            order: list[tuple[str, str]] = []
            if "xl/workbook.xml" in files and "xl/_rels/workbook.xml.rels" in files:
                rels = ET.fromstring(archive.read("xl/_rels/workbook.xml.rels"))
                targets = {
                    rel.get("Id"): (rel.get("Target") or "").lstrip("/")
                    for rel in rels
                }
                book = ET.fromstring(archive.read("xl/workbook.xml"))
                for sheet in book.iter(f"{ns}sheet"):
                    target = targets.get(sheet.get(rns + "id"), "")
                    if not target:
                        continue
                    if not target.startswith("xl/"):
                        target = "xl/" + target
                    order.append((sheet.get("name") or "", target))
            if not order:
                order = [
                    (name, name) for name in sorted(files)
                    if name.startswith("xl/worksheets/sheet") and name.endswith(".xml")
                ]

            result: list[tuple[str, list[list[str]]]] = []
            for sheet_name, target in order:
                if target not in files:
                    continue
                try:
                    sheet = ET.fromstring(archive.read(target))
                except ET.ParseError:
                    continue
                rows: list[list[str]] = []
                for row in sheet.iter(f"{ns}row"):
                    values: list[str] = []
                    for cell in row.findall(f"{ns}c"):
                        kind = cell.get("t")
                        raw = cell.find(f"{ns}v")
                        if kind == "inlineStr":
                            node = cell.find(f"{ns}is")
                            text = (
                                "".join(t.text or "" for t in node.iter(f"{ns}t"))
                                if node is not None else ""
                            )
                        elif raw is None or raw.text is None:
                            text = ""
                        elif kind == "s":
                            position = int(raw.text)
                            text = shared[position] if position < len(shared) else ""
                        else:
                            text = raw.text
                        values.append(text.strip())
                    rows.append(values)
                result.append((sheet_name, rows))
            return result
    except (zipfile.BadZipFile, KeyError, ET.ParseError, ValueError):
        return []


def _read_xlsx_rows(path: Path) -> list[list[str]]:
    """兼容旧调用：返回第一张非空工作表。"""
    sheets = _xlsx_sheets(path)
    for _, rows in sheets:
        if any(any(cell.strip() for cell in row) for row in rows):
            return rows
    return []


def _looks_like_name(text: str) -> bool:
    """判断一个单元格像不像人名。

    放宽一点：2~12 个字符、不是纯数字、不含表头词。中文名多数 2~4 字，但也有人
    写「欧阳·娜娜」或「李四(实习)」，所以不卡得太死。
    """
    value = _WS.sub("", str(text or ""))
    # 「测试己（南京大学）」这种带消歧备注的：只看括号外面的名字本身，
    # 否则「大学」两个字会让人名被当成表头词筛掉。
    base = _HINT.sub("", value).strip() or value
    if len(base) < 2 or len(base) > 12:
        return False
    if _DIGITS.match(base):
        return False
    if any(word in base for word in _NOT_NAME):
        return False
    return True


def _column_by_hints(row: list[str], hints: tuple[str, ...]) -> int:
    """在一行表头里按关键词找列，找同义词（「手机号」「联系电话」）。"""
    best, best_score = -1, 99
    for column, cell in enumerate(row):
        text = str(cell or "").strip().casefold()
        if not text:
            continue
        for hint in hints:
            if hint.casefold() in text:
                score = 0 if text == hint else 1
                if score < best_score:
                    best, best_score = column, score
                break
    return best


def mask_phone(phone: str) -> str:
    """手机号打码：页面上显示全号没必要，核对时认后四位就够。"""
    digits = re.sub(r"\D", "", str(phone or ""))
    if len(digits) < 7:
        return str(phone or "")
    return f"{digits[:3]}****{digits[-4:]}"


def _header_column(rows: list[list[str]]) -> tuple[int, int, str]:
    """在前 5 行里找表头。返回 (行号, 列号, 表头文字)；找不到返回 (-1, -1, "")。"""
    for row_index, row in enumerate(rows[:5]):
        best: tuple[int, str] | None = None
        for column, cell in enumerate(row):
            text = str(cell or "").strip()
            if not text:
                continue
            folded = text.casefold()
            for hint in _NAME_HINTS:
                if hint.casefold() in folded:
                    # 「姓名」优先级最高；「用户名」「候选人姓名」次之。
                    score = 0 if folded == hint else (1 if hint == "姓名" else 2)
                    if best is None or score < best[0]:
                        best = (score, text)
                    break
        if best is not None:
            header = best[1]
            column = next(
                (i for i, c in enumerate(row) if str(c or "").strip() == header), 0
            )
            return row_index, column, header
    return -1, -1, ""


def _guess_column(rows: list[list[str]]) -> tuple[int, float]:
    """没有表头时按内容猜：哪一列「像人名」的比例最高。"""
    width = max((len(row) for row in rows[:50]), default=0)
    best_column, best_ratio = -1, 0.0
    for column in range(width):
        cells = [
            str(row[column]).strip()
            for row in rows[:50]
            if column < len(row) and str(row[column]).strip()
        ]
        if not cells:
            continue
        ratio = sum(1 for cell in cells if _looks_like_name(cell)) / len(cells)
        if ratio > best_ratio:
            best_column, best_ratio = column, ratio
    return best_column, best_ratio


def parse_table(path: Path) -> ParsedTable:
    """读表格并定位姓名列。

    BOSS 导出的「招聘渠道明细」表头是「姓名/用户名」，第一列却是用户ID——按老逻辑
    会把一串数字当成人名，结果一个都对不上。所以这里：先按表头找，找不到再按内容猜，
    任何一步都不假设「姓名在第一列」。
    """
    suffix = path.suffix.lower()
    if suffix == ".xls":
        return ParsedTable(names=[], note=".xls 是老格式，另存为 .xlsx 或 .csv 再试")
    if suffix in (".xlsx", ".xlsm"):
        sheets = _xlsx_sheets(path)
    else:
        sheets = [("", _read_csv_rows(path))]

    for sheet_name, raw_rows in sheets:
        rows = [row for row in raw_rows if any(str(cell).strip() for cell in row)]
        if not rows:
            continue

        header_index, column, header = _header_column(rows)
        if header_index < 0:
            column, ratio = _guess_column(rows)
            if column < 0 or ratio < 0.4:
                continue
            header_index, header = -1, f"第 {column + 1} 列（按内容识别）"
        start = header_index + 1 if header_index >= 0 else 0
        phone_column = _column_by_hints(rows[header_index], _PHONE_HINTS) if header_index >= 0 else -1

        names: list[str] = []
        phones: dict[str, str] = {}
        skipped = 0
        for row in rows[start:]:
            if column >= len(row):
                continue
            value = str(row[column]).strip()
            if not value:
                continue
            if _WS.sub("", value).casefold() in _NOT_PERSON:
                skipped += 1
                continue
            if not _looks_like_name(value):
                continue
            if header_index < 0 and _DIGITS.match(value):
                continue
            names.append(value)
            if 0 <= phone_column < len(row):
                phone = str(row[phone_column]).strip()
                digits = re.sub(r"\D", "", phone)
                if len(digits) >= 7:
                    phones.setdefault(_norm(value), phone)

        if names:
            return ParsedTable(
                names=names,
                column=column,
                header=header,
                sheet=sheet_name,
                rows=len(rows),
                skipped=skipped,
                phones=phones,
            )

    return ParsedTable(names=[], note="没找到姓名列：表头里没有「姓名/用户名」这类字样，按内容也认不出")


def read_names(path: Path) -> list[str]:
    """读表格里的姓名列表。保留旧签名，内部走 :func:`parse_table`。"""
    return parse_table(path).names


#: 找文件时按顺序看的目录。用户拖进来的只有文件名（浏览器不给绝对路径），
#: 所以得自己去常见位置找一遍。
_SEARCH_SUBDIRS = ("", "data")


def search_dirs(root: Path) -> list[Path]:
    home = Path.home()
    dirs: list[Path] = []
    for sub in _SEARCH_SUBDIRS:
        dirs.append(Path(root) / sub if sub else Path(root))
    for name in ("Downloads", "Desktop", "Documents", "下载", "桌面"):
        dirs.append(home / name)
    seen: set[str] = set()
    unique: list[Path] = []
    for item in dirs:
        key = str(item).casefold()
        if key in seen:
            continue
        seen.add(key)
        unique.append(item)
    return unique


def resolve_table(raw: str, root: Path) -> tuple[Path | None, list[Path]]:
    """把用户填的「路径」或「文件名」变成一个真实文件。

    浏览器出于安全不给网页文件的绝对路径，所以用户把文件拖进来、或只写文件名时，
    这里去几个常见目录找一找。找不到就把找过的目录一并返回，页面上直接说明白。
    """
    text = str(raw or "").strip().strip('"').strip("'").strip()
    if not text:
        return None, []

    home = Path.home()
    likely = Path(text).expanduser() if not text.startswith("~") else Path(text).expanduser()
    if "\\" in text or "/" in text:
        for candidate in (likely, Path(root) / text, home / text):
            try:
                if candidate.is_file():
                    return candidate, []
            except OSError:
                continue

    name = Path(text).name.casefold()
    searched = search_dirs(root)
    for folder in searched:
        target = folder / text
        try:
            if target.is_file():
                return target, []
        except OSError:
            continue
        # 只给了文件名：在该目录里按名字精确找（Windows 大小写不敏感）。
        try:
            for item in folder.iterdir():
                if item.is_file() and item.name.casefold() == name:
                    return item, []
        except OSError:
            continue
    return None, searched


def match_names(
    raw_names: Sequence[str],
    index: dict[str, dict[str, Person]],
    phones: dict[str, str] | None = None,
) -> list[MatchResult]:
    """逐条匹配，去重并标出无法唯一定位的人。

    ``phones`` 是「姓名 → 手机号」。同名多个时，手机号是唯一能核对下去的凭据：
    BOSS 里获取过简历就能看到联系方式，拿去比对就知道是哪一个。
    """
    results: list[MatchResult] = []
    seen: set[str] = set()
    phone_map = phones or {}

    for raw in raw_names:
        name, hint = _split_hint(raw)
        key = _norm(name)
        if not key:
            continue
        phone = phone_map.get(key, "")
        if key in seen:
            results.append(
                MatchResult(
                    raw=raw, name=name, status="重复", confidence="—",
                    note="表格里出现多次，已跳过", phone=phone,
                )
            )
            continue
        seen.add(key)

        bucket = index.get(key) or {}
        people = sorted(bucket.values(), key=lambda item: item.last_seen, reverse=True)

        if not people:
            note = "本地库没有记录"
            if _MASKED_SUFFIX.search(key):
                # 脱敏名连搜都难搜准，直接给更靠谱的做法。
                note = "「先生/女士」是脱敏名，按姓名搜不准，建议按手机号找"
            elif phone:
                note += "；去 BOSS 里按姓名搜，再用手机号核对"
            results.append(
                MatchResult(
                    raw=raw, name=name, status="未找到", confidence="—",
                    note=note, phone=phone,
                )
            )
            continue

        if len(people) == 1:
            results.append(
                MatchResult(
                    raw=raw, name=name, status="唯一命中", confidence="高",
                    person=people[0], phone=phone,
                )
            )
            continue

        # 同名多条：先用括号提示、再用学校名消歧。
        picked = None
        if hint:
            narrowed = [
                item for item in people
                if hint and (hint in item.school or hint in item.major or item.school in hint)
            ]
            if len(narrowed) == 1:
                picked = narrowed[0]
        if picked is not None:
            results.append(
                MatchResult(
                    raw=raw, name=name, status="按提示消歧", confidence="中",
                    person=picked, others=[p for p in people if p is not picked],
                    note=f"本地库有 {len(people)} 个同名，按括号里的「{hint}」定位", phone=phone,
                )
            )
            continue

        schools = "、".join(dict.fromkeys(item.school for item in people if item.school)) or "无学校信息"
        note = f"本地库有 {len(people)} 个同名（学校：{schools}）"
        if phone:
            # 同名的人没法靠姓名区分，但手机号只有一个：进简历比对就能定下来。
            note += "；进简历核对手机号即可确认"
        else:
            note += "；表里没有手机号，只能人工判断"
        results.append(
            MatchResult(
                raw=raw, name=name, status="同名多ID", confidence="低",
                others=people, note=note, phone=phone,
            )
        )

    return results


def as_rows(results: Iterable[MatchResult]) -> list[dict[str, str]]:
    """给页面用的行数据：字段名和导出的 CSV 保持一致。"""
    rows: list[dict[str, str]] = []
    for item in results:
        person = item.person
        rows.append(
            {
                "raw": item.raw,
                "name": item.name,
                "status": item.status,
                "confidence": item.confidence,
                "candidate_id": person.candidate_id if person else "",
                "boss_name": person.name if person else "",
                "phone": item.phone,
                "school": person.school if person else "",
                "major": person.major if person else "",
                "degree": person.degree if person else "",
                "last_seen": person.last_seen if person else "",
                "note": item.note,
            }
        )
    return rows


def write_report(results: Iterable[MatchResult], path: Path) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w", encoding="utf-8-sig", newline="") as handle:
        writer = csv.writer(handle)
        writer.writerow(
            ["表格原文", "姓名", "匹配状态", "置信度", "geekId", "BOSS姓名",
             "手机号", "学校", "专业", "学历", "最近记录", "备注"]
        )
        for item in results:
            person = item.person
            writer.writerow([
                item.raw,
                item.name,
                item.status,
                item.confidence,
                person.candidate_id if person else "",
                person.name if person else "",
                item.phone,
                person.school if person else "",
                person.major if person else "",
                person.degree if person else "",
                person.last_seen if person else "",
                item.note,
            ])
    return path


def read_report(path: Path) -> list[dict[str, str]]:
    """把上次写出的对照表读回来。

    页面刷新或程序重启后，进度四格还留着上次的人数；把这张表也读回来，
    两边才对得上，不用为了看一眼名单又去点一次匹配。
    """
    path = Path(path)
    mapping = {
        "raw": "表格原文",
        "name": "姓名",
        "status": "匹配状态",
        "confidence": "置信度",
        "candidate_id": "geekId",
        "boss_name": "BOSS姓名",
        "phone": "手机号",
        "school": "学校",
        "major": "专业",
        "degree": "学历",
        "last_seen": "最近记录",
        "note": "备注",
    }
    rows: list[dict[str, str]] = []
    try:
        with path.open("r", encoding="utf-8-sig", newline="") as handle:
            for raw in csv.DictReader(handle):
                rows.append({key: (raw.get(column) or "").strip() for key, column in mapping.items()})
    except (OSError, csv.Error):
        return []
    return rows


def summarize(results: Sequence[MatchResult]) -> dict[str, int]:
    tally: dict[str, int] = {}
    for item in results:
        tally[item.status] = tally.get(item.status, 0) + 1
    return tally


def main(argv: Sequence[str] | None = None) -> int:
    project_root = Path(__file__).resolve().parents[2]
    parser = argparse.ArgumentParser(description="把姓名表格对到 BOSS 候选人（只读本地数据）")
    parser.add_argument("table", help="姓名表格（.csv / .txt / .xlsx）")
    parser.add_argument("--root", default=str(project_root), help="项目根目录")
    parser.add_argument("--out", default="", help="对照表输出路径")
    args = parser.parse_args(argv)

    root = Path(args.root)
    source = Path(args.table)
    if not source.exists():
        print(f"找不到表格：{source}")
        return 2

    names = read_names(source)
    if not names:
        print("表格里没读到姓名，检查一下列名或内容")
        return 2

    index = load_local_index(root)
    results = match_names(names, index)

    out = Path(args.out) if args.out else root / "data" / "wechat_targets_matched.csv"
    write_report(results, out)

    tally = summarize(results)
    print(f"表格 {len(names)} 行，本地库里有 {len(index)} 个姓名")
    for key in ("唯一命中", "按提示消歧", "同名多ID", "未找到", "重复"):
        if tally.get(key):
            print(f"  {key}: {tally[key]}")
    ready = [item for item in results if item.confidence in ("高", "中") and item.person]
    print(f"\n可以进入下一步的：{len(ready)} 人")
    print(f"对照表已写出：{out}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
