"""跟随交流：在 BOSS 聊天页给名单里的人发话术，并请求交换微信。

入口只有一个：``run_batch``。它按对照表里的顺序取还没发过的人，
一个一个「打开会话 → 发话术 → 换微信」，每做完一个就落盘一次进度，
中途停掉也不会重复发给同一个人。

几条硬规矩（都是被线上教出来的）：
- 只认「已获取简历」这个列表：表里的人拿过简历，才有会话可点。
- 姓名必须**唯一**命中当前可见的会话项才点，同屏两个同名一律跳过。
- 点开后会读聊天顶部的姓名，和名单对不上就不发。
- 输入框里已经有字就绝不发送；发完必须看到输入框清空才算成功。
- 话术没发成功就不申请换微信，避免出现「只发了个请求、话没到」。
"""

from __future__ import annotations

import json
import random
import time
from pathlib import Path
from typing import Any, Callable

from .browser_session import DebugBrowser
from .live_boss import _CdpWebSocket, _page_websocket_url

CHAT_URL = "https://www.zhipin.com/web/chat/index"
TAB_NAME = "已获取简历"
SWAP_MARK = "请求交换微信已发送"

EDITOR = (
    "document.querySelector('#boss-chat-editor-input[contenteditable=\"true\"], "
    "#boss-chat-global-input[contenteditable=\"true\"]')"
)

_TAB_JS = """(() => {
  const tab = [...document.querySelectorAll('.chat-label-item')]
    .find(n => (n.innerText || '').trim() === %s && n.getClientRects().length);
  if (!tab) return {ok: false, reason: 'tab_not_found'};
  tab.click();
  return {ok: true};
})()"""

_VIEW_NAMES_JS = """(() => [...document.querySelectorAll('.geek-item')]
  .map(n => ((n.querySelector('.geek-name') || {}).innerText || '').trim())
  .filter(Boolean))()"""

_SCROLL_TOP_JS = """(() => {
  const box = document.querySelector('.user-list');
  if (!box) return {ok: false};
  box.scrollTop = 0;
  return {ok: true};
})()"""

_SCROLL_NEXT_JS = """(() => {
  const box = document.querySelector('.user-list');
  if (!box) return {moved: false};
  const before = box.scrollTop;
  box.scrollTop = before + Math.max(240, Math.round(box.clientHeight * 0.8));
  return {moved: box.scrollTop > before, top: box.scrollTop, height: box.scrollHeight};
})()"""

_OPEN_JS = """(() => {
  const name = %s;
  const hits = [...document.querySelectorAll('.geek-item')]
    .filter(n => ((n.querySelector('.geek-name') || {}).innerText || '').trim() === name);
  if (hits.length !== 1) return {ok: false, reason: hits.length ? 'duplicate' : 'not_found', count: hits.length};
  hits[0].click();
  return {ok: true};
})()"""

_SEARCH_BTN_JS = """(() => {
  const node = document.querySelector('.chat-search-btn');
  if (!node) return null;
  const r = node.getBoundingClientRect();
  return {x: r.left + r.width / 2, y: r.top + r.height / 2};
})()"""

_SEARCH_CLOSE_JS = """(() => {
  const node = document.querySelector('.search-box .search-close');
  if (!node) return null;
  const r = node.getBoundingClientRect();
  return {x: r.left + r.width / 2, y: r.top + r.height / 2};
})()"""

_SEARCH_RESULTS_JS = """(() => [...document.querySelectorAll('.geek-search-list li')].map(li => {
  const right = li.querySelector('.search-right');
  const text = (right ? right.innerText : li.innerText || '').replace(/\\s+/g, ' ').trim();
  const r = li.getBoundingClientRect();
  return {text: text, name: text.split('_')[0].trim(), x: r.left + 30, y: r.top + r.height / 2};
}).filter(x => x.name))()"""

_HEADER_JS = """(() => {
  const node = document.querySelector('.base-info-item .name-box');
  return node ? (node.innerText || '').trim() : '';
})()"""

_FILL_JS = """(() => {
  const editor = %s;
  if (!editor) return {ok: false, reason: 'editor_not_found'};
  if ((editor.innerText || '').trim()) return {ok: false, reason: 'editor_not_empty'};
  editor.focus();
  const done = document.execCommand('insertText', false, %s);
  if (!done) {
    editor.textContent = %s;
    editor.dispatchEvent(new Event('input', {bubbles: true}));
  }
  const got = (editor.innerText || '').trim();
  const want = %s;
  return {ok: true, match: got === want, length: got.length};
})()"""

_SEND_JS = """(() => {
  const box = document.querySelector('.conversation-editor');
  if (!box) return {ok: false, reason: 'editor_box_missing'};
  const buttons = [...box.querySelectorAll('.submit-content > .submit, .submit')]
    .filter(n => n.getClientRects().length);
  if (buttons.length !== 1) return {ok: false, reason: 'send_not_unique', count: buttons.length};
  buttons[0].click();
  return {ok: true};
})()"""

_VERIFY_SENT_JS = """(() => {
  const editor = %s;
  const typed = editor ? (editor.innerText || '').trim() : '';
  return {ok: true, cleared: !typed};
})()"""

_SWAP_RECT_JS = """(() => {
  const node = [...document.querySelectorAll('.operate-exchange-left .operate-icon-item')]
    .find(n => (n.innerText || '').trim() === '换微信' && n.getClientRects().length);
  if (!node) return null;
  const r = node.getBoundingClientRect();
  return {x: r.left + r.width / 2, y: r.top + r.height / 2};
})()"""

_CONFIRM_RECT_JS = """(() => {
  const tip = [...document.querySelectorAll('.exchange-tooltip')]
    .find(n => n.getClientRects().length);
  if (!tip) return null;
  const ok = [...tip.querySelectorAll('button, .btn, span, div')]
    .find(n => (n.innerText || '').trim() === '确定' && n.getClientRects().length);
  if (!ok) return null;
  const r = ok.getBoundingClientRect();
  return {x: r.left + r.width / 2, y: r.top + r.height / 2};
})()"""

_COUNT_JS = """(() => {
  const text = document.body.innerText || '';
  return text.split(%s).length - 1;
})()"""


#: 每位之间随机停这么久（取自 config 的 gap_seconds，默认 6–12 秒）。
#: 单人发送完到点「换微信」之间也停一下，别像机器一样一次点完。
PACING_ENABLED = True
SEND_TO_SWAP_RANGE = (0.8, 1.8)


def _gap_range(config: dict[str, Any]) -> tuple[float, float]:
    raw = config.get("gap_seconds")
    try:
        low, high = float(raw[0]), float(raw[1])  # type: ignore[index]
    except (TypeError, ValueError, IndexError, KeyError):
        # 和 wechat_followup.DEFAULTS 保持一致：3～6 秒，接近手上复制粘贴的速度。
        low, high = 3.0, 6.0
    low, high = max(0.5, low), max(0.5, high)
    return (min(low, high), max(low, high))


def _sleep(seconds: float) -> None:
    if PACING_ENABLED and seconds > 0:
        time.sleep(seconds)


def _hold_while_paused(should_pause, should_stop) -> bool:
    """暂停期间原地等待，直到恢复或外部喊停。

    返回 False 表示等待期间收到了停止请求，调用方应当收尾退出。
    只在两次动作之间调用——不切断正在发送的那一条消息。
    """
    while should_pause and should_pause():
        if should_stop and should_stop():
            return False
        time.sleep(0.3)
    return True


def _sleep_pausable(seconds: float, should_pause, should_stop) -> bool:
    """分段睡眠，期间响应暂停与停止。返回 False 表示应中止。"""
    if not PACING_ENABLED or seconds <= 0:
        return True
    remaining = float(seconds)
    while remaining > 0:
        if should_stop and should_stop():
            return False
        if should_pause and should_pause():
            if not _hold_while_paused(should_pause, should_stop):
                return False
            continue
        step = min(0.25, remaining)
        time.sleep(step)
        remaining -= step
    return True



class WechatRunError(RuntimeError):
    """跟随交流跑不下去时抛这个，调用方把原因写进日志。"""


class WechatRunner:
    """一个连接 + 一串动作。用完记得 :meth:`close`。"""

    def __init__(self, browser: DebugBrowser) -> None:
        url, _ = _page_websocket_url(browser)
        self._cdp = _CdpWebSocket(url, timeout=20.0)

    def close(self) -> None:
        self._cdp.close()

    # ---------- 基础动作 ----------

    def _eval(self, script: str) -> Any:
        return self._cdp.evaluate(script)

    def _click_at(self, box: dict[str, float]) -> None:
        """真鼠标点击：工具栏那几个按钮只认可信事件，.click() 没反应。"""
        for kind in ("mousePressed", "mouseReleased"):
            self._cdp.call(
                "Input.dispatchMouseEvent",
                {"type": kind, "x": box["x"], "y": box["y"], "button": "left", "clickCount": 1},
            )

    def _count(self, text: str) -> int:
        return int(self._eval(_COUNT_JS % json.dumps(text, ensure_ascii=False)) or 0)

    # ---------- 会话列表 ----------

    def ensure_list(self) -> dict[str, Any]:
        url = str(self._eval("location.href") or "")
        if "/web/chat/index" not in url:
            self._cdp.call("Page.navigate", {"url": CHAT_URL})
            time.sleep(3.0)
        clicked = self._eval(_TAB_JS % json.dumps(TAB_NAME, ensure_ascii=False))
        time.sleep(1.2)
        for _ in range(20):
            names = self._eval(_VIEW_NAMES_JS) or []
            if names:
                return {"ok": True, "tab": clicked, "visible": len(names)}
            time.sleep(0.5)
        return {"ok": False, "error": "会话列表没出来，可能没登录或页面被风控"}

    def view_names(self) -> list[str]:
        return list(self._eval(_VIEW_NAMES_JS) or [])

    def open_by_name(self, name: str) -> dict[str, Any]:
        """只走搜索，搜不到就当场标记跳过。

        以前搜不到会退回翻列表，一个人要滚二十多屏、二十几秒，名字多的时候
        整批都在翻页。现在不翻了：搜不到直接返回 not_found，由调用方记成
        「未完成」跳过，需要时人工去微信里确认即可。
        """
        if not self._open_search():
            return {"ok": False, "state": "search_unavailable"}
        found = self._search_and_open(name)
        self._close_search()
        if found.get("ok"):
            return found
        if found.get("state") == "search_empty":
            return {"ok": False, "state": "not_found"}
        return found

    def _open_search(self) -> bool:
        if self._eval("!!document.querySelector('.search-input')"):
            return True
        box = self._eval(_SEARCH_BTN_JS)
        if not box:
            return False
        self._click_at(box)
        for _ in range(10):
            time.sleep(0.2)
            if self._eval("!!document.querySelector('.search-input')"):
                return True
        return False

    def _close_search(self) -> None:
        box = self._eval(_SEARCH_CLOSE_JS)
        if box:
            self._click_at(box)
            time.sleep(0.2)

    def _search_and_open(self, name: str) -> dict[str, Any]:
        typed = self._eval(
            "(() => {"
            "  const i = document.querySelector('.search-input');"
            "  if (!i) return {ok: false};"
            "  i.focus(); i.select();"
            "  const setter = Object.getOwnPropertyDescriptor(window.HTMLInputElement.prototype, 'value').set;"
            "  setter.call(i, '');"
            "  i.dispatchEvent(new Event('input', {bubbles: true}));"
            "  return {ok: true};"
            "})()"
        )
        if not typed or not typed.get("ok"):
            return {"ok": False, "state": "search_input_missing"}
        self._cdp.call("Input.insertText", {"text": name})

        hits: list[dict[str, Any]] = []
        loose: list[dict[str, Any]] = []
        for _ in range(12):
            time.sleep(0.25)
            results = self._eval(_SEARCH_RESULTS_JS) or []
            hits = [item for item in results if item.get("name") == name]
            if hits:
                break
            # 微信备注常带后缀（“张三-产品”“张三(面试)”），精确匹配会落空，
            # 一落空就要退回翻列表，几十屏几分钟。这里退一步做包含匹配，
            # 但必须唯一命中才敢点：多命中宁可报重复，也不猜。
            loose = [
                item for item in results
                if name and (name in str(item.get("name") or "") or str(item.get("name") or "") in name)
            ]
        if not hits and loose:
            if len(loose) > 1:
                return {"ok": False, "state": "duplicate_in_search", "detail": len(loose)}
            hits = loose
        if not hits:
            return {"ok": False, "state": "search_empty"}
        if len(hits) > 1:
            return {"ok": False, "state": "duplicate_in_search", "detail": len(hits)}
        # 点的是搜索结果里那一行，所以用它的名字校验标题，而不是名单里的名字。
        label = str(hits[0].get("name") or name)
        self._click_at({"x": hits[0]["x"], "y": hits[0]["y"]})
        for _ in range(12):
            time.sleep(0.4)
            header = str(self._eval(_HEADER_JS) or "").strip()
            if header == label:
                state = "opened_by_search" if label == name else "opened_by_search_loose"
                return {"ok": True, "state": state, "matched": label}
        return {"ok": False, "state": "header_mismatch", "detail": str(self._eval(_HEADER_JS) or "")}

    def _scroll_and_open(self, name: str) -> dict[str, Any]:
        """从列表顶部往下翻，找到唯一同名的人并点开。

        注意：现在**不在自动流程里**。搜不到的人直接标记跳过，不再翻列表。
        这个方法留着只为排查问题（比如确认某人到底在不在会话列表里），
        不要接回 run_one，否则又回到一个人几十秒的老路上。
        """
        self._eval(_SCROLL_TOP_JS)
        time.sleep(0.8)
        for _ in range(40):
            names = self.view_names()
            hits = names.count(name)
            if hits > 1:
                return {"ok": False, "state": "duplicate_in_view", "detail": hits}
            if hits == 1:
                opened = self._eval(_OPEN_JS % json.dumps(name, ensure_ascii=False))
                if not opened or not opened.get("ok"):
                    return {"ok": False, "state": "open_failed", "detail": opened}
                for _ in range(12):
                    time.sleep(0.4)
                    if str(self._eval(_HEADER_JS) or "").strip() == name:
                        return {"ok": True, "state": "opened"}
                return {"ok": False, "state": "header_mismatch", "detail": str(self._eval(_HEADER_JS) or "")}
            moved = self._eval(_SCROLL_NEXT_JS) or {}
            time.sleep(0.6)
            if not moved.get("moved"):
                break
        return {"ok": False, "state": "not_in_list"}

    # ---------- 发话术 ----------

    def send_message(self, message: str) -> dict[str, Any]:
        text = json.dumps(message, ensure_ascii=False)
        filled = self._eval(_FILL_JS % (EDITOR, text, text, json.dumps(message.strip(), ensure_ascii=False)))
        if not filled or not filled.get("ok"):
            return {"ok": False, "state": str((filled or {}).get("reason") or "fill_failed")}
        time.sleep(0.4)
        clicked = self._eval(_SEND_JS)
        if not clicked or not clicked.get("ok"):
            return {"ok": False, "state": str((clicked or {}).get("reason") or "send_failed")}
        for _ in range(12):
            time.sleep(0.5)
            state = self._eval(_VERIFY_SENT_JS % EDITOR)
            if isinstance(state, dict) and state.get("cleared"):
                return {"ok": True, "state": "sent"}
        return {"ok": False, "state": "not_confirmed"}

    # ---------- 换微信 ----------

    def request_wechat(self) -> dict[str, Any]:
        before = self._count(SWAP_MARK)
        box = self._eval(_SWAP_RECT_JS)
        if not box:
            return {"ok": False, "state": "button_not_found"}
        self._click_at(box)
        confirm = None
        for _ in range(10):
            time.sleep(0.3)
            confirm = self._eval(_CONFIRM_RECT_JS)
            if confirm:
                break
        if not confirm:
            return {"ok": False, "state": "confirm_not_found"}
        self._click_at(confirm)
        for _ in range(15):
            time.sleep(0.4)
            if self._count(SWAP_MARK) > before:
                return {"ok": True, "state": "requested"}
        return {"ok": False, "state": "not_confirmed"}

    # ---------- 单个 + 批量 ----------

    def run_one(self, name: str, message: str) -> dict[str, Any]:
        opened = self.open_by_name(name)
        if not opened.get("ok"):
            return {"name": name, "sent": False, "swapped": False, "state": opened.get("state"), "detail": opened.get("detail")}
        sent = self.send_message(message)
        if not sent.get("ok"):
            return {"name": name, "sent": False, "swapped": False, "state": sent.get("state")}
        # 话术发完先「看一会儿」，再点换微信；真人不会两秒内连点两个按钮。
        _sleep(random.uniform(*SEND_TO_SWAP_RANGE))
        swapped = self.request_wechat()
        return {
            "name": name,
            "sent": True,
            "swapped": bool(swapped.get("ok")),
            "state": swapped.get("state") if not swapped.get("ok") else "sent_and_requested",
        }


# ---------- 落盘 ----------


def log_path(root: Path) -> Path:
    return Path(root) / "data" / "wechat_run_log.json"


def load_log(root: Path) -> dict[str, Any]:
    path = log_path(root)
    if not path.exists():
        return {"items": []}
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {"items": []}
    items = raw.get("items")
    return {"items": items if isinstance(items, list) else []}


def save_log(root: Path, items: list[dict[str, Any]]) -> None:
    path = log_path(root)
    path.parent.mkdir(parents=True, exist_ok=True)
    payload = {"items": items, "updated": time.strftime("%Y-%m-%d %H:%M")}
    path.write_text(json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")


#: 这些状态说明是「临时的岔子」，下次还值得再试一次；
#: 其余失败（列表里根本没有这个人、名字重名）重试也是白跑，直接跳过。
RETRY_STATES = {
    # 「列表里没有」是旧版翻列表的假阴性，留在这里兼容历史日志。
    "not_in_list",
    # 搜索框临时打不开（页面还在加载），下次值得再试。
    "search_unavailable",
    "not_confirmed",
    "editor_not_empty",
    "editor_not_found",
    "fill_failed",
    "send_failed",
    "button_not_found",
    "confirm_not_found",
}


def rows_path(root: Path) -> Path:
    return Path(root) / "data" / "wechat_rows.json"


def load_rows(root: Path) -> dict[str, Any]:
    """上次从表格读出来的名单（姓名 + 手机号），页面刷新靠它还原。"""
    path = rows_path(root)
    if not path.exists():
        return {"file": "", "path": "", "sheet": "", "rows": []}
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {"file": "", "path": "", "sheet": "", "rows": []}
    rows = raw.get("rows")
    return {
        "file": str(raw.get("file") or ""),
        "path": str(raw.get("path") or ""),
        "sheet": str(raw.get("sheet") or ""),
        "rows": [row for row in rows if isinstance(row, dict)] if isinstance(rows, list) else [],
    }


def save_rows(root: Path, payload: dict[str, Any]) -> dict[str, Any]:
    data = {
        "file": str(payload.get("file") or ""),
        "path": str(payload.get("path") or ""),
        "sheet": str(payload.get("sheet") or ""),
        "rows": [row for row in (payload.get("rows") or []) if isinstance(row, dict)],
        "updated": time.strftime("%Y-%m-%d %H:%M"),
    }
    path = rows_path(root)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    return data


def skip_path(root: Path) -> Path:
    return Path(root) / "data" / "wechat_skipped.json"


def load_skipped(root: Path) -> list[str]:
    """被手动删掉的人：不从表格里删，只是记下来不再发。"""
    path = skip_path(root)
    if not path.exists():
        return []
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return []
    names = raw.get("names")
    return [str(item) for item in names] if isinstance(names, list) else []


def save_skipped(root: Path, names: list[str]) -> list[str]:
    path = skip_path(root)
    path.parent.mkdir(parents=True, exist_ok=True)
    unique = list(dict.fromkeys(str(name).strip() for name in names if str(name).strip()))
    path.write_text(json.dumps({"names": unique}, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    return unique


#: 同一个人最多试几次。超过就不再自动重试，免得每批都白占名额。
MAX_ATTEMPTS = 2


def clear_all(root: Path) -> dict[str, Any]:
    """清空名单：表格缓存、删除标记、运行日志、进度全部归零。

    只清这些派生文件，话术配置不动——下次读表就是干净的一轮。
    """
    from . import wechat_followup

    root = Path(root)
    removed: list[str] = []
    for path in (rows_path(root), skip_path(root), log_path(root)):
        try:
            if path.exists():
                path.unlink()
                removed.append(path.name)
        except OSError:
            continue
    progress = wechat_followup.save_progress(
        root,
        {
            "matched": 0,
            "total": 0,
            "done": 0,
            "blocked": 0,
            "pending": 0,
            "file": "",
            "updated": time.strftime("%Y-%m-%d %H:%M"),
        },
    )
    return {"ok": True, "removed": removed, "progress": progress}


def _tries(items: list[dict[str, Any]]) -> dict[str, int]:
    counts: dict[str, int] = {}
    for item in items:
        name = str(item.get("name") or "")
        counts[name] = counts.get(name, 0) + 1
    return counts


def settle(root: Path) -> tuple[set[str], int, int]:
    """把日志收敛成：不再处理的人、已完成数、真发不出去的人数。"""
    items = load_log(root)["items"]
    skipped = set(load_skipped(root))
    tries = _tries(items)
    closed: set[str] = set()
    done: set[str] = set()
    blocked: set[str] = set()
    for item in items:
        name = str(item.get("name") or "")
        if not name:
            continue
        if item.get("sent"):
            done.add(name)
            closed.add(name)
            continue
        state = str(item.get("state") or "")
        if state in RETRY_STATES and tries.get(name, 0) < MAX_ATTEMPTS:
            continue  # 还能再试
        if state in RETRY_STATES:
            closed.add(name)      # 试够次数了，算「发不出去」
            blocked.add(name)
        else:
            closed.add(name)      # 永久失败（重名、找不到入口）
            blocked.add(name)
    return closed, len(done - skipped), len(blocked - skipped)


def pending_names(root: Path) -> list[str]:
    """名单缓存里有、但还没发过的人（按表格里的顺序）。"""
    rows = load_rows(root)["rows"]
    done, _done_count, _blocked = settle(root)
    done = set(done)
    skipped = set(load_skipped(root))
    names: list[str] = []
    for row in rows:
        name = (row.get("raw") or "").strip()
        if not name or name in done or name in skipped or name in names:
            continue
        names.append(name)
    return names


def run_batch(
    root: Path,
    browser: DebugBrowser,
    limit: int,
    on_step: Callable[[dict[str, Any]], None] | None = None,
    names: list[str] | None = None,
    should_pause: Callable[[], bool] | None = None,
    should_stop: Callable[[], bool] | None = None,
) -> dict[str, Any]:
    """跑一批，最多 limit 个人。每跑完一个就写日志 + 更新进度。

    ``names`` 只在手工指定对象时用（例如打样前 5 个）；平时留空，
    按对照表顺序取还没发过的人。

    ``should_pause`` / ``should_stop`` 只在两次动作之间检查：正在发送的
    那一条不会被打断，避免半句话发出去。
    """
    from . import wechat_followup

    config = wechat_followup.load_config(Path(root))
    index, message = wechat_followup.pick_message(config)
    if not message:
        raise WechatRunError("还没有话术，先在页面上写一条")

    picked = names if names else pending_names(root)
    names = picked[: max(1, int(limit))]
    if not names:
        return {"ok": True, "ran": 0, "items": [], "note": "名单都发过了"}

    gap_low, gap_high = _gap_range(config)
    runner = WechatRunner(browser)
    items = list(load_log(root)["items"])
    try:
        ready = runner.ensure_list()
        if not ready.get("ok"):
            raise WechatRunError(str(ready.get("error") or "聊天列表打不开"))
        results = []
        stopped = False
        for position, name in enumerate(names):
            if not _hold_while_paused(should_pause, should_stop):
                stopped = True
                break
            result = runner.run_one(name, message)
            result["message_index"] = index
            result["at"] = time.strftime("%Y-%m-%d %H:%M:%S")
            if position < len(names) - 1:
                result["next_gap"] = round(random.uniform(gap_low, gap_high), 1)
            items.append(result)
            save_log(root, items)
            _refresh_progress(root, items)
            results.append(result)
            if on_step:
                on_step(result)
            if result.get("next_gap"):
                if not _sleep_pausable(result["next_gap"], should_pause, should_stop):
                    stopped = True
                    break
        return {"ok": True, "ran": len(results), "items": results, "stopped": stopped}
    finally:
        runner.close()


def _refresh_progress(root: Path, items: list[dict[str, Any]]) -> None:
    from . import wechat_followup

    progress = wechat_followup.load_progress(root)
    total = int(progress.get("total") or 0)
    _closed, done, blocked = settle(root)
    wechat_followup.save_progress(
        root,
        {
            **progress,
            "done": done,
            "blocked": blocked,
            "pending": max(0, total - done - blocked),
            "updated": time.strftime("%Y-%m-%d %H:%M"),
        },
    )
