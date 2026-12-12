"""人工审核开关的测试。

这个开关决定「遇到不确定的人时，弹窗问你，还是直接跳过」——
两种做法都不发出去，区别只在打不打扰人。所以三件事必须钉住：
默认值、坏数据不能让流程停住、简易模式恒不问人。
"""

from __future__ import annotations

import json
from pathlib import Path

from resume_assistant import review_config as rc


def test_missing_file_defaults_to_on(tmp_path: Path):
    """没配过就问一句：宁可多弹一次，也别让人不知道自己被跳过了。"""
    settings = rc.load(tmp_path)

    assert settings == {"recruit": True, "deliver": True}


def test_broken_json_falls_back_to_defaults(tmp_path: Path):
    path = rc.config_path(tmp_path)
    path.parent.mkdir(parents=True)
    path.write_text("{ 不是合法 JSON", encoding="utf-8")

    assert rc.load(tmp_path) == rc.DEFAULTS


def test_save_merges_one_board_without_touching_the_other(tmp_path: Path):
    """两个板块各存一个，关掉发简历不能顺手把收简历也关了。"""
    rc.save(tmp_path, {"recruit": False})

    settings = rc.save(tmp_path, {"deliver": False})

    assert settings == {"recruit": False, "deliver": False}
    assert rc.load(tmp_path) == {"recruit": False, "deliver": False}


def test_save_accepts_string_and_number_forms(tmp_path: Path):
    """接口传过来可能是 "off" / 0，别当成 True。"""
    settings = rc.save(tmp_path, {"recruit": "off", "deliver": 0})

    assert settings == {"recruit": False, "deliver": False}
    assert rc.load(tmp_path) == {"recruit": False, "deliver": False}


def test_unknown_keys_are_ignored(tmp_path: Path):
    settings = rc.save(tmp_path, {"recruit": True, "whatever": "x"})

    assert settings == {"recruit": True, "deliver": True}


def test_simple_mode_never_waits_for_humans():
    """简易模式只看关键词，不产出「需要你判断」的结论——开关对它无效。"""
    assert rc.should_wait("simple", {"recruit": True}, "recruit") is False
    assert rc.should_wait("SIMPLE", {"recruit": True}, "recruit") is False


def test_ai_mode_follows_the_switch():
    assert rc.should_wait("ai", {"recruit": True}, "recruit") is True
    assert rc.should_wait("ai", {"recruit": False}, "recruit") is False


def test_deliver_board_is_independent_of_recruit_and_mode():
    """发简历没有「简易模式」这一说，只看自己的开关。"""
    assert rc.should_wait("simple", {"recruit": True, "deliver": True}, "deliver") is True
    assert rc.should_wait("ai", {"recruit": True, "deliver": False}, "deliver") is False


def test_unknown_board_never_waits():
    assert rc.should_wait("ai", {"recruit": True}, "nope") is False


def test_file_is_plain_json_so_it_can_be_hand_edited(tmp_path: Path):
    rc.save(tmp_path, {"recruit": False, "deliver": True})

    raw = json.loads(rc.config_path(tmp_path).read_text(encoding="utf-8"))

    assert raw == {"recruit": False, "deliver": True}
