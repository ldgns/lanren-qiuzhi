"""微信跟进：话术库与发送方式。

一批人（比如从表格里找出来的 20~30 位）需要发同一段话、再申请交换微信。
为了避免「三十个人收到一模一样的一句」，话术支持写多条，两种取法：

- ``random``：每人从 N 条里随机挑一条（N=1 时等价于固定发送）
- ``fixed``：永远发第 K 条（改了话术想先小范围试，用这个）

配置独立存在 ``config/wechat_followup.json``，和简历筛选的配置互不影响——
这两件事用的账号状态、节奏、风控等级都不一样。
"""

from __future__ import annotations

import json
import random
from pathlib import Path
from typing import Any, Sequence

#: 单条话术的长度上限。BOSS 聊天框里太长会被折叠，也更容易被判成营销话术。
MAX_MESSAGE_LENGTH = 300

#: 一次最多准备多少条变体。够轮换了，再多也记不住哪条发给了谁。
MAX_MESSAGES = 12

PICK_RANDOM = "random"
PICK_FIXED = "fixed"

DEFAULTS: dict[str, Any] = {
    "enabled": False,
    "messages": [],
    "pick_mode": PICK_RANDOM,
    "fixed_index": 1,
    # 每人之间随机停多久（秒）。动作就是复制粘贴，3～6 秒已经接近手上速度。
    "gap_seconds": [3, 6],
    # 每天最多处理多少人。超过就停，剩下的明天继续。
    "daily_limit": 25,
}


def progress_path(root: Path) -> Path:
    return Path(root) / "data" / "wechat_progress.json"


#: 进度四件事：总共 / 已完成 / 剩余 / 未完成。加起来等于总共。
#: - 剩余：能发、还没发
#: - 未完成：发不出去的（BOSS 里没查到、同名分不清、发送失败）
DEFAULT_PROGRESS: dict[str, Any] = {
    "file": "",
    "path": "",       # 名单表格的完整路径，页面靠它说清楚数字是从哪张表来的
    "sheet": "",      # 读到姓名的工作表
    "rows": 0,        # 表里有多少数据行
    "matched": 0,     # 表格里一共读到多少人（删人不改这个数）
    "skipped": 0,     # 有多少行不是人名（表头残留、占位名等）
    "total": 0,
    "done": 0,
    "pending": 0,
    "blocked": 0,
    "updated": "",
}


def load_progress(root: Path) -> dict[str, Any]:
    path = progress_path(root)
    if not path.exists():
        return dict(DEFAULT_PROGRESS)
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return dict(DEFAULT_PROGRESS)
    data = dict(DEFAULT_PROGRESS)
    data.update({k: v for k, v in raw.items() if k in DEFAULT_PROGRESS})
    return data


def save_progress(root: Path, payload: dict[str, Any]) -> dict[str, Any]:
    data = dict(DEFAULT_PROGRESS)
    data.update({k: v for k, v in (payload or {}).items() if k in DEFAULT_PROGRESS})
    for key in ("rows", "skipped", "matched", "total", "done", "pending", "blocked"):
        try:
            data[key] = max(0, int(data[key]))
        except (TypeError, ValueError):
            data[key] = 0
    path = progress_path(root)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    return data


def config_path(root: Path) -> Path:
    return Path(root) / "config" / "wechat_followup.json"


def _clean_messages(raw: Any) -> list[str]:
    """去空行、去首尾空白、截断过长内容，保留顺序。"""
    if isinstance(raw, str):
        raw = [raw]
    if not isinstance(raw, (list, tuple)):
        return []
    cleaned: list[str] = []
    for item in raw:
        text = str(item or "").strip()
        if not text:
            continue
        if len(text) > MAX_MESSAGE_LENGTH:
            text = text[:MAX_MESSAGE_LENGTH]
        cleaned.append(text)
        if len(cleaned) >= MAX_MESSAGES:
            break
    return cleaned


def _as_int(value: Any, default: int, low: int, high: int) -> int:
    try:
        number = int(value)
    except (TypeError, ValueError):
        return default
    return max(low, min(high, number))


def normalize(raw: dict[str, Any] | None) -> dict[str, Any]:
    """把任意输入收成一份可用的配置，坏值一律退回默认。"""
    data = dict(DEFAULTS)
    if isinstance(raw, dict):
        data.update({key: value for key, value in raw.items() if key in DEFAULTS})

    data["messages"] = _clean_messages(data.get("messages"))
    mode = str(data.get("pick_mode") or PICK_RANDOM).strip().lower()
    data["pick_mode"] = PICK_FIXED if mode == PICK_FIXED else PICK_RANDOM
    data["fixed_index"] = _as_int(data.get("fixed_index"), 1, 1, max(1, len(data["messages"])))
    data["daily_limit"] = _as_int(data.get("daily_limit"), DEFAULTS["daily_limit"], 1, 100)

    gap = data.get("gap_seconds")
    if isinstance(gap, (list, tuple)) and len(gap) == 2:
        low = _as_int(gap[0], 3, 1, 600)
        high = _as_int(gap[1], 6, 1, 600)
        data["gap_seconds"] = [min(low, high), max(low, high)]
    else:
        data["gap_seconds"] = list(DEFAULTS["gap_seconds"])

    data["enabled"] = bool(data.get("enabled"))
    return data


def load_config(root: Path) -> dict[str, Any]:
    path = config_path(root)
    if not path.exists():
        return normalize({})
    try:
        return normalize(json.loads(path.read_text(encoding="utf-8")))
    except (OSError, ValueError):
        return normalize({})


def save_config(root: Path, payload: dict[str, Any]) -> dict[str, Any]:
    current = load_config(root)
    merged = dict(current)
    merged.update({key: value for key, value in (payload or {}).items() if key in DEFAULTS})
    data = normalize(merged)

    path = config_path(root)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    return data


def pick_message(
    config: dict[str, Any], rng: random.Random | None = None
) -> tuple[int, str]:
    """按配置取一条话术，返回 (从 1 开始的序号, 内容)。

    没有配置任何话术时返回 ``(0, "")``，调用方据此放弃发送——绝不能退化成
    「发一句空话」或者「随便发一条」。
    """
    messages = _clean_messages(config.get("messages"))
    if not messages:
        return 0, ""

    if str(config.get("pick_mode") or PICK_RANDOM).lower() == PICK_FIXED:
        index = _as_int(config.get("fixed_index"), 1, 1, len(messages))
        return index, messages[index - 1]

    chooser = rng or random
    index = chooser.randrange(len(messages))
    return index + 1, messages[index]


def describe_pick(config: dict[str, Any]) -> str:
    """给日志用的一句话，说明这一次用的是哪条、为什么。"""
    messages = _clean_messages(config.get("messages"))
    if not messages:
        return "没有配置话术"
    if str(config.get("pick_mode") or PICK_RANDOM).lower() == PICK_FIXED:
        index = _as_int(config.get("fixed_index"), 1, 1, len(messages))
        return f"固定第 {index} 条（共 {len(messages)} 条）"
    if len(messages) == 1:
        return "只有一条话术，等于固定发送"
    return f"随机（共 {len(messages)} 条）"


def preview_picks(config: dict[str, Any], count: int = 10, seed: int | None = None) -> list[int]:
    """预览随机效果：返回接下来 count 次会取到的序号，方便在页面上展示。"""
    messages = _clean_messages(config.get("messages"))
    if not messages:
        return []
    if str(config.get("pick_mode") or PICK_RANDOM).lower() == PICK_FIXED:
        index = _as_int(config.get("fixed_index"), 1, 1, len(messages))
        return [index] * max(0, count)
    chooser = random.Random(seed)
    return [chooser.randrange(len(messages)) + 1 for _ in range(max(0, count))]


def cycle_report(picks: Sequence[int]) -> str:
    """把一串序号压成「1、3、2、1、3…」这样的短句，页面提示用。"""
    if not picks:
        return ""
    return "、".join(str(item) for item in picks)
