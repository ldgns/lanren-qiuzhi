"""跟随交流执行器的纯逻辑测试（不碰浏览器）。"""

from __future__ import annotations

import json
from pathlib import Path

from resume_assistant import wechat_run


def test_gap_range_falls_back_to_default():
    assert wechat_run._gap_range({}) == (3.0, 6.0)
    assert wechat_run._gap_range({"gap_seconds": "坏值"}) == (3.0, 6.0)


def test_gap_range_sorts_and_clamps():
    assert wechat_run._gap_range({"gap_seconds": [12, 6]}) == (6.0, 12.0)
    assert wechat_run._gap_range({"gap_seconds": [0, 0]}) == (0.5, 0.5)


def _write_rows(root: Path, names: list[str]) -> None:
    wechat_run.save_rows(
        root,
        {"file": "名单.xlsx", "path": "C:/x/名单.xlsx", "sheet": "Sheet1",
         "rows": [{"raw": name, "name": name, "phone": "", "note": ""} for name in names]},
    )


def test_pending_names_skips_already_sent(tmp_path):
    _write_rows(tmp_path, ["甲", "乙", "丙"])
    wechat_run.save_log(tmp_path, [{"name": "乙", "sent": True}])

    assert wechat_run.pending_names(tmp_path) == ["甲", "丙"]


def test_pending_names_skips_permanent_failures(tmp_path):
    """重名、找不到入口这种，再试也是白跑，跳过。"""
    _write_rows(tmp_path, ["甲", "乙"])
    wechat_run.save_log(tmp_path, [{"name": "甲", "sent": False, "state": "duplicate_in_search"}])

    assert wechat_run.pending_names(tmp_path) == ["乙"]


def test_not_in_list_is_retried_once(tmp_path):
    """翻列表找不到可能只是假阴性，换了搜索之后值得再试一次。"""
    _write_rows(tmp_path, ["甲", "乙"])
    wechat_run.save_log(tmp_path, [{"name": "甲", "sent": False, "state": "not_in_list"}])

    assert wechat_run.pending_names(tmp_path) == ["甲", "乙"]


def test_pending_names_keeps_transient_failures(tmp_path):
    """发送没确认这种是临时岔子，下次还该再试一次。"""
    _write_rows(tmp_path, ["甲", "乙"])
    wechat_run.save_log(tmp_path, [{"name": "甲", "sent": False, "state": "not_confirmed"}])

    assert wechat_run.pending_names(tmp_path) == ["甲", "乙"]


def test_skipped_people_are_not_pending(tmp_path):
    """页面上删掉的人不该再出现在待发名单里，但表格本身不动。"""
    _write_rows(tmp_path, ["甲", "乙", "丙"])
    wechat_run.save_skipped(tmp_path, ["乙"])

    assert wechat_run.load_skipped(tmp_path) == ["乙"]
    assert wechat_run.pending_names(tmp_path) == ["甲", "丙"]


def test_skip_list_dedupes_and_clears(tmp_path):
    wechat_run.save_skipped(tmp_path, ["甲", "甲", " 乙 ", ""])

    assert wechat_run.load_skipped(tmp_path) == ["甲", "乙"]
    assert wechat_run.save_skipped(tmp_path, []) == []
    assert wechat_run.load_skipped(tmp_path) == []


def test_log_roundtrip(tmp_path):
    wechat_run.save_log(tmp_path, [{"name": "甲", "sent": True}])

    data = json.loads((tmp_path / "data" / "wechat_run_log.json").read_text(encoding="utf-8"))

    assert data["items"][0]["name"] == "甲"
    assert data["updated"]


def test_retry_stops_after_two_attempts(tmp_path):
    """试过两次还不行就当发不出去，别每批都占名额。"""
    _write_rows(tmp_path, ["甲", "乙"])
    wechat_run.save_log(
        tmp_path,
        [
            {"name": "甲", "sent": False, "state": "not_in_list"},
            {"name": "甲", "sent": False, "state": "not_in_list"},
        ],
    )

    assert wechat_run.pending_names(tmp_path) == ["乙"]
    _closed, done, blocked = wechat_run.settle(tmp_path)
    assert done == 0
    assert blocked == 1


def test_rows_cache_roundtrip(tmp_path):
    """名单只存表格里读出来的东西，不再带本地库的字段。"""
    _write_rows(tmp_path, ["甲", "乙"])

    cached = wechat_run.load_rows(tmp_path)

    assert cached["file"] == "名单.xlsx"
    assert [row["raw"] for row in cached["rows"]] == ["甲", "乙"]
    assert "school" not in cached["rows"][0]
