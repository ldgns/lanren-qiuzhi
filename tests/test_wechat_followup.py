"""话术库与发送方式的测试。

这层决定「下一个人收到哪句话」，所以两个行为必须钉死：
固定模式不能越界，随机模式不能永远只抽到第一条。
"""

from __future__ import annotations

import json
import random

from resume_assistant import wechat_followup as wf


def test_empty_messages_are_dropped():
    data = wf.normalize({"messages": ["第一句", "   ", "", "第二句"]})

    assert data["messages"] == ["第一句", "第二句"]


def test_overlong_message_is_truncated():
    data = wf.normalize({"messages": ["字" * 500]})

    assert len(data["messages"][0]) == wf.MAX_MESSAGE_LENGTH


def test_message_count_is_capped():
    data = wf.normalize({"messages": [f"第{i}条" for i in range(40)]})

    assert len(data["messages"]) == wf.MAX_MESSAGES


def test_fixed_index_is_clamped_into_range():
    data = wf.normalize({"messages": ["a", "b"], "pick_mode": "fixed", "fixed_index": 99})

    assert data["fixed_index"] == 2


def test_unknown_mode_falls_back_to_random():
    data = wf.normalize({"messages": ["a"], "pick_mode": "乱写"})

    assert data["pick_mode"] == wf.PICK_RANDOM


# ---------- 取话术 ----------


def test_fixed_mode_always_returns_same_message():
    config = wf.normalize({"messages": ["甲", "乙", "丙"], "pick_mode": "fixed", "fixed_index": 2})

    picks = {wf.pick_message(config) for _ in range(20)}

    assert picks == {(2, "乙")}


def test_random_mode_can_reach_every_message():
    config = wf.normalize({"messages": ["甲", "乙", "丙"], "pick_mode": "random"})
    rng = random.Random(20261026)

    seen = {wf.pick_message(config, rng)[1] for _ in range(80)}

    assert seen == {"甲", "乙", "丙"}


def test_single_message_random_is_effectively_fixed():
    config = wf.normalize({"messages": ["只有这一句"], "pick_mode": "random"})

    assert wf.pick_message(config) == (1, "只有这一句")


def test_no_message_returns_empty_and_must_not_send():
    """一条话术都没写时必须返回空，调用方据此放弃发送。"""
    config = wf.normalize({"messages": []})

    assert wf.pick_message(config) == (0, "")
    assert "没有配置话术" in wf.describe_pick(config)


# ---------- 存取 ----------


def test_save_and_load_roundtrip(tmp_path):
    (tmp_path / "config").mkdir()

    saved = wf.save_config(
        tmp_path,
        {"messages": ["一", "二"], "pick_mode": "fixed", "fixed_index": 2, "daily_limit": 30},
    )
    loaded = wf.load_config(tmp_path)

    assert saved == loaded
    assert loaded["messages"] == ["一", "二"]
    assert loaded["pick_mode"] == "fixed"
    assert loaded["daily_limit"] == 30
    assert json.loads((tmp_path / "config" / "wechat_followup.json").read_text(encoding="utf-8"))["fixed_index"] == 2


def test_partial_save_keeps_other_fields(tmp_path):
    """页面只提交话术时，别把每天上限重置成默认值。"""
    (tmp_path / "config").mkdir()
    wf.save_config(tmp_path, {"messages": ["一"], "daily_limit": 40})

    wf.save_config(tmp_path, {"messages": ["一", "二"]})

    assert wf.load_config(tmp_path)["daily_limit"] == 40


def test_broken_config_file_falls_back_to_defaults(tmp_path):
    config_dir = tmp_path / "config"
    config_dir.mkdir()
    (config_dir / "wechat_followup.json").write_text("{ 这不是 json", encoding="utf-8")

    data = wf.load_config(tmp_path)

    assert data["messages"] == []
    assert data["pick_mode"] == wf.PICK_RANDOM


# ---------- 进度四格 ----------


def test_progress_roundtrip(tmp_path):
    """总共 = 已完成 + 剩余 + 未完成，页面上就是这么算的。"""
    (tmp_path / "data").mkdir()

    saved = wf.save_progress(
        tmp_path, {"file": "名单.xlsx", "total": 66, "done": 0, "pending": 18, "blocked": 48}
    )
    loaded = wf.load_progress(tmp_path)

    assert saved == loaded
    assert loaded["total"] == loaded["done"] + loaded["pending"] + loaded["blocked"]


def test_progress_defaults_when_missing(tmp_path):
    data = wf.load_progress(tmp_path)

    assert data["total"] == 0
    assert data["file"] == ""


def test_progress_survives_broken_file(tmp_path):
    data_dir = tmp_path / "data"
    data_dir.mkdir()
    (data_dir / "wechat_progress.json").write_text("{ 坏掉了", encoding="utf-8")

    assert wf.load_progress(tmp_path)["total"] == 0


def test_progress_rejects_negative_and_garbage(tmp_path):
    (tmp_path / "data").mkdir()

    data = wf.save_progress(tmp_path, {"total": -5, "pending": "很多"})

    assert data["total"] == 0
    assert data["pending"] == 0


def test_progress_keeps_where_the_numbers_came_from(tmp_path):
    """页面上要写清楚 66 是从哪张表读出来的，这几个字段不能丢。"""
    (tmp_path / "data").mkdir()

    data = wf.save_progress(
        tmp_path,
        {"file": "名单.xlsx", "path": "C:/下载/名单.xlsx", "sheet": "招聘渠道明细", "rows": 68, "skipped": 1},
    )

    assert data["path"] == "C:/下载/名单.xlsx"
    assert data["sheet"] == "招聘渠道明细"
    assert data["rows"] == 68
    assert data["skipped"] == 1
    assert wf.load_progress(tmp_path)["path"] == "C:/下载/名单.xlsx"
