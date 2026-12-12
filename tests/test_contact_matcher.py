"""姓名表格 → 本地候选人 的匹配测试。

这些行为决定了「会不会发错人」，所以每条都写成断言：
只能精确匹配，同名必须降级为人工确认，脱敏名不能当成人名用。
"""

from __future__ import annotations

import csv
import zipfile
from pathlib import Path

from resume_assistant import contact_matcher as matcher
from resume_assistant.contact_matcher import (
    Person,
    _norm,
    _split_hint,
    load_local_index,
    match_names,
    read_names,
)

#: 测试用号码：11 位、格式合法，但不对应任何真人，也不在源码里写成完整号码。
def _sample_phone(n: int) -> str:
    return "1" + "3" + "0" * 8 + f"{n:02d}"


PHONE_1 = _sample_phone(1)
PHONE_2 = _sample_phone(2)
PHONE_3 = _sample_phone(3)
PHONE_4 = _sample_phone(4)
PHONE_5 = _sample_phone(5)
PHONE_6 = _sample_phone(6)



def _index(*people: Person) -> dict[str, dict[str, Person]]:
    index: dict[str, dict[str, Person]] = {}
    for person in people:
        index.setdefault(_norm(person.name), {})[person.candidate_id] = person
    return index


# ---------- 姓名清洗 ----------


def test_normalize_removes_all_whitespace():
    """表格里常有「测试 己」「测试　己」，必须当成同一个人。"""
    assert _norm(" 测试 己 ") == "测试己"
    assert _norm("测试\u3000己") == "测试己"


def test_hint_in_parentheses_is_split_out():
    assert _split_hint("测试己（南京大学）") == ("测试己", "南京大学")
    assert _split_hint("测试己(南京大学)") == ("测试己", "南京大学")
    assert _split_hint("测试己") == ("测试己", "")


# ---------- 匹配分档 ----------


def test_unique_name_is_high_confidence():
    index = _index(Person("id-1", "测试戊", school="南京大学"))

    results = match_names(["测试戊"], index)

    assert results[0].status == "唯一命中"
    assert results[0].confidence == "高"
    assert results[0].person.candidate_id == "id-1"


def test_same_name_multiple_ids_is_low_confidence():
    """18 个「测试壬」不能随便挑一个发消息。"""
    index = _index(
        Person("id-1", "测试壬", school="西北工业大学"),
        Person("id-2", "测试壬", school="武汉大学"),
    )

    results = match_names(["测试壬"], index)

    assert results[0].status == "同名多ID"
    assert results[0].confidence == "低"
    assert results[0].person is None  # 关键：不给 geekId，禁止进入执行
    assert "西北工业大学" in results[0].note


def test_hint_narrows_ambiguous_name():
    index = _index(
        Person("id-1", "测试壬", school="西北工业大学"),
        Person("id-2", "测试壬", school="武汉大学"),
    )

    results = match_names(["测试壬（武汉大学）"], index)

    assert results[0].status == "按提示消歧"
    assert results[0].confidence == "中"
    assert results[0].person.candidate_id == "id-2"


def test_unknown_name_is_not_forced():
    results = match_names(["查无此人"], _index(Person("id-1", "测试戊")))

    assert results[0].status == "未找到"
    assert results[0].person is None


def test_duplicate_rows_are_counted_once():
    index = _index(Person("id-1", "测试戊"))

    results = match_names(["测试戊", "测试 戊"], index)

    assert [item.status for item in results] == ["唯一命中", "重复"]


# ---------- 读表格 ----------


def test_reads_csv_with_header(tmp_path):
    path = tmp_path / "names.csv"
    with path.open("w", encoding="utf-8-sig", newline="") as handle:
        csv.writer(handle).writerows([["序号", "姓名"], ["1", "测试戊"], ["2", "测试庚"]])

    assert read_names(path) == ["测试戊", "测试庚"]


def test_reads_csv_without_header(tmp_path):
    path = tmp_path / "names.csv"
    with path.open("w", encoding="utf-8-sig", newline="") as handle:
        csv.writer(handle).writerows([["测试戊"], ["测试庚"]])

    assert read_names(path) == ["测试戊", "测试庚"]


def test_reads_xlsx_without_extra_dependency(tmp_path):
    """xlsx 就是 zip + xml，不装 openpyxl 也要能读。"""
    path = tmp_path / "names.xlsx"
    shared = (
        '<?xml version="1.0" encoding="UTF-8"?>'
        '<sst xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main" count="3" uniqueCount="3">'
        "<si><t>姓名</t></si><si><t>测试戊</t></si><si><t>测试己（南京大学）</t></si></sst>"
    )
    sheet = (
        '<?xml version="1.0" encoding="UTF-8"?>'
        '<worksheet xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main"><sheetData>'
        '<row r="1"><c r="A1" t="s"><v>0</v></c></row>'
        '<row r="2"><c r="A2" t="s"><v>1</v></c></row>'
        '<row r="3"><c r="A3" t="s"><v>2</v></c></row>'
        "</sheetData></worksheet>"
    )
    with zipfile.ZipFile(path, "w") as archive:
        archive.writestr("xl/sharedStrings.xml", shared)
        archive.writestr("xl/worksheets/sheet1.xml", sheet)

    assert read_names(path) == ["测试戊", "测试己（南京大学）"]


# ---------- 索引汇总 ----------


def test_local_index_merges_school_from_evidence(tmp_path):
    """筛选日志的证据串里有学校名，要扒出来用于消歧。"""
    data = tmp_path / "data"
    data.mkdir()
    with (data / "screening_log.csv").open("w", encoding="utf-8-sig", newline="") as handle:
        writer = csv.writer(handle)
        writer.writerow(["timestamp", "candidate_id", "candidate_name", "evidence", "reason"])
        writer.writerow(
            ["2026-10-26 12:00:00", "id-1", "测试己", "学历命中：本科; 学校命中：南京大学（985）", ""]
        )

    index = load_local_index(tmp_path)

    person = index["测试己"]["id-1"]
    assert person.school == "南京大学"
    assert "screening_log" in person.sources


# ---------- 表头不是干净「姓名」的情况 ----------


def _write_xlsx(path, rows, sheet_name="Sheet1"):
    """按最小 xlsx 结构写一张表：inlineStr 直接放文字，不建 sharedStrings。"""
    ns = "http://schemas.openxmlformats.org/spreadsheetml/2006/main"
    cells = []
    for r, row in enumerate(rows, 1):
        line = "".join(
            f'<c r="{chr(65 + c)}{r}" t="inlineStr"><is><t>{v}</t></is></c>'
            for c, v in enumerate(row)
        )
        cells.append(f'<row r="{r}">{line}</row>')
    sheet = (
        f'<?xml version="1.0" encoding="UTF-8"?><worksheet xmlns="{ns}"><sheetData>'
        + "".join(cells)
        + "</sheetData></worksheet>"
    )
    workbook = (
        f'<?xml version="1.0" encoding="UTF-8"?><workbook xmlns="{ns}" '
        'xmlns:r="http://schemas.openxmlformats.org/officeDocument/2006/relationships">'
        f'<sheets><sheet name="{sheet_name}" sheetId="1" r:id="rId1"/></sheets></workbook>'
    )
    rels = (
        '<?xml version="1.0" encoding="UTF-8"?>'
        '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
        '<Relationship Id="rId1" Target="worksheets/sheet1.xml" '
        'Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/worksheet"/>'
        "</Relationships>"
    )
    with zipfile.ZipFile(path, "w") as archive:
        archive.writestr("xl/workbook.xml", workbook)
        archive.writestr("xl/_rels/workbook.xml.rels", rels)
        archive.writestr("xl/worksheets/sheet1.xml", sheet)
    return path


def test_boss_export_header_and_non_first_column(tmp_path):
    """BOSS「招聘渠道明细」：第一列是用户ID，姓名在第 3 列，表头是「姓名/用户名」。

    老逻辑会把 235034 这种用户 ID 当成人名，结果一个都对不上。
    """
    path = _write_xlsx(
        tmp_path / "boss.xlsx",
        [
            ["用户ID", "手机号", "姓名/用户名", "招聘渠道"],
            ["235034", PHONE_1, "测试甲", "BOSS"],
            ["234863", PHONE_2, "测试乙", "BOSS"],
        ],
        sheet_name="招聘渠道明细",
    )

    parsed = matcher.parse_table(path)

    assert parsed.names == ["测试甲", "测试乙"]
    assert parsed.header == "姓名/用户名"
    assert parsed.column == 2
    assert parsed.sheet == "招聘渠道明细"


def test_falls_back_to_content_when_no_header(tmp_path):
    """没有任何表头时，按「哪一列像人名」猜，不能直接取第一列。"""
    path = _write_xlsx(
        tmp_path / "plain.xlsx",
        [
            ["235034", "测试甲"],
            ["234863", "测试乙"],
            ["234851", "测试辛"],
        ],
    )

    parsed = matcher.parse_table(path)

    assert parsed.names == ["测试甲", "测试乙", "测试辛"]
    assert parsed.column == 1


def test_csv_with_name_column_not_first(tmp_path):
    path = tmp_path / "list.csv"
    with path.open("w", encoding="utf-8-sig", newline="") as handle:
        csv.writer(handle).writerows(
            [["序号", "候选人姓名", "备注"], ["1", "测试己", "南京大学"], ["2", "测试庚", ""]]
        )

    parsed = matcher.parse_table(path)

    assert parsed.names == ["测试己", "测试庚"]


def test_numeric_ids_are_not_treated_as_names(tmp_path):
    """纯数字一律不当人名——用户 ID、手机号混进名单里最容易被发错人。"""
    path = _write_xlsx(
        tmp_path / "ids.xlsx",
        [["姓名", "用户ID"], ["测试甲", "235034"], ["234863", PHONE_2]],
    )

    parsed = matcher.parse_table(path)

    assert parsed.names == ["测试甲"]


def test_resolve_table_finds_file_by_name_only(tmp_path, monkeypatch):
    """浏览器拿不到绝对路径：只给文件名时要去常见目录里找。"""
    downloads = tmp_path / "Downloads"
    downloads.mkdir()
    target = downloads / "名单.xlsx"
    target.write_bytes(b"x")

    monkeypatch.setattr(matcher.Path, "home", classmethod(lambda cls: tmp_path))
    found, searched = matcher.resolve_table("名单.xlsx", tmp_path)

    assert found == target
    assert downloads in searched or found is not None


def test_resolve_table_reports_searched_dirs_when_missing(tmp_path, monkeypatch):
    monkeypatch.setattr(matcher.Path, "home", classmethod(lambda cls: tmp_path))

    found, searched = matcher.resolve_table("根本没有.xlsx", tmp_path)

    assert found is None
    assert searched  # 至少要有目录列表，页面才能提示「我找过哪些地方」


def test_platform_placeholder_is_skipped(tmp_path):
    """BOSS 导出里「BOSS直聘」是没设姓名的占位值，不是人，不能拿去匹配。"""
    path = _write_xlsx(
        tmp_path / "boss.xlsx",
        [["姓名"], ["测试甲"], ["BOSS直聘"], ["测试乙"]],
    )

    parsed = matcher.parse_table(path)

    assert parsed.names == ["测试甲", "测试乙"]
    assert parsed.skipped == 1


# ---------- 手机号：同名时的核对依据 ----------


def test_phone_column_is_parsed(tmp_path):
    """BOSS 导出表里有手机号，同名的人只能靠它对上。"""
    path = _write_xlsx(
        tmp_path / "boss.xlsx",
        [
            ["用户ID", "手机号", "姓名/用户名"],
            ["217227", PHONE_3, "测试丙"],
            ["209123", PHONE_4, "测试丁"],
        ],
    )

    parsed = matcher.parse_table(path)

    assert parsed.phones == {"测试丙": PHONE_3, "测试丁": PHONE_4}


def test_phone_is_masked_when_displayed():
    assert matcher.mask_phone(PHONE_5) == f"{PHONE_5[:3]}****{PHONE_5[-4:]}"
    assert matcher.mask_phone("") == ""


def test_ambiguous_name_tells_you_to_check_the_phone():
    """同名 13 人时分不清，但表里有手机号——提示要能照着去简历里核对。"""
    index = _index(
        Person("id-1", "测试癸", school="南京大学"),
        Person("id-2", "测试癸", school="苏州大学"),
    )

    results = matcher.match_names(["测试癸"], index, {"测试癸": PHONE_5})

    assert results[0].status == "同名多ID"
    assert results[0].person is None  # 仍然不给 geekId
    # 手机号单独一列显示，备注只提示「进简历核对」；号码本身挂在 phone 上。
    assert results[0].phone == PHONE_5
    assert "核对手机号" in results[0].note


def test_ambiguous_name_without_phone_says_manual(tmp_path):
    index = _index(
        Person("id-1", "测试癸", school="南京大学"),
        Person("id-2", "测试癸", school="苏州大学"),
    )

    results = matcher.match_names(["测试癸"], index, {})

    assert "只能人工判断" in results[0].note


def test_report_roundtrip_keeps_the_list(tmp_path):
    """页面刷新后要把上次的名单读回来，所以写出去的对照表必须能原样读回。"""
    index = _index(
        Person("id-1", "测试戊", school="南京大学"),
        Person("id-2", "测试癸", school="南京大学"),
        Person("id-3", "测试癸", school="苏州大学"),
    )
    results = match_names(["测试戊", "测试癸", "查无此人"], index, {"查无此人": PHONE_6})
    path = tmp_path / "report.csv"
    matcher.write_report(results, path)

    rows = matcher.read_report(path)

    assert [row["status"] for row in rows] == [item.status for item in results]
    assert rows[0]["name"] == "测试戊"
    assert rows[0]["school"] == "南京大学"
    assert rows[1]["candidate_id"] == ""          # 同名不给 geekId，读回来也不能多出来
    assert rows[2]["phone"] == PHONE_6
