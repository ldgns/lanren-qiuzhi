"""人工审核开关：收简历、发简历各存一个，互不影响。

只回答一个问题：遇到「不确定」的候选人 / 岗位时，是停下来等你点一下，
还是直接跳过。

两种做法**都不会发出去 / 不会投出去**，区别只在「有没有弹窗」：
- 开：弹窗报名字、依据和倒计时，等你点「跳过此人」或「停止本轮」。
- 关：不打断你，直接记成「未发送·待你判断」，继续看下一个。

为什么单独一个文件：收简历的参数在 ``config/detail_screening.json``，
发简历的在 ``config/job_seeker.json``，把开关塞进其中任意一份，
另一个板块都要跨文件读，改起来容易漏。两个审核开关分别生效，
各自控制对应板块。
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

CONFIG_NAME = "manual_review.json"

#: 两个板块。收简历 = 招聘端，发简历 = 求职端。
BOARDS = ("recruit", "deliver")
BOARD_LABELS = {"recruit": "收取简历", "deliver": "简历投递"}

#: 默认开：不确定的人先问一句，避免「没看见就被跳过」。
DEFAULTS: dict[str, bool] = {"recruit": True, "deliver": True}

_TRUE = {"1", "true", "on", "yes", "y", "是", "开"}
_FALSE = {"0", "false", "off", "no", "n", "否", "关"}


def config_path(root: Path) -> Path:
    return Path(root) / "config" / CONFIG_NAME


def _as_bool(value: Any, default: bool) -> bool:
    if isinstance(value, bool):
        return value
    if isinstance(value, (int, float)):
        return bool(value)
    if isinstance(value, str):
        text = value.strip().lower()
        if text in _TRUE:
            return True
        if text in _FALSE:
            return False
    return default


def normalize(raw: Any, base: dict[str, bool] | None = None) -> dict[str, bool]:
    """把任意输入收敛成两个布尔值；没收到的字段沿用 base。"""
    seed = dict(base if base is not None else DEFAULTS)
    if isinstance(raw, dict):
        for board in BOARDS:
            if board in raw:
                seed[board] = _as_bool(raw[board], DEFAULTS[board])
    return {board: bool(seed.get(board, DEFAULTS[board])) for board in BOARDS}


def load(root: Path) -> dict[str, bool]:
    """读开关；文件缺失或写坏了都退回默认值，不让页面因此打不开。"""
    try:
        raw = json.loads(config_path(root).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return normalize({})
    return normalize(raw)


def save(root: Path, patch: dict[str, Any]) -> dict[str, bool]:
    """合并保存并返回最终结果。只传一个板块时，另一个保持原样。"""
    config = normalize(patch, base=load(root))
    path = config_path(root)
    path.parent.mkdir(parents=True, exist_ok=True)
    # 先写临时文件再替换：中途断电不会留下半截 JSON。
    tmp = path.with_suffix(".tmp")
    tmp.write_text(
        json.dumps(config, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
    )
    tmp.replace(path)
    return config


def should_wait(
    mode: str, settings: dict[str, Any] | None = None, board: str = "recruit"
) -> bool:
    """遇到不确定的对象时，这一轮要不要停下来等人。

    - 简易模式只看关键词，不会产出「需要你判断」的结论，所以收简历侧恒为 False，
      和开关无关——这是产品口径，不是配置。
    - 其余情况看对应板块的开关；未登记的板块一律不问。
    """
    if board not in BOARDS:
        return False
    if board == "recruit" and str(mode or "").strip().lower() == "simple":
        return False
    source = settings if isinstance(settings, dict) else {}
    return _as_bool(source.get(board, DEFAULTS[board]), DEFAULTS[board])
