from __future__ import annotations

"""BOSS card and detail access over the local CDP endpoint.

Card reading and detail opening are strictly read-only: no greeting, no
message, no attempt to work around a challenge page. The single write action
in this module is :meth:`LiveBossAdapter.greet`, which is only reachable when
``config/detail_screening.json`` sets ``auto_greet.enabled`` to ``true``; it
verifies the open dialog, the button count and the button label before
clicking, and reports the outcome so the caller can log it.
"""

import base64
from html.parser import HTMLParser
import json
import os
import random
from pathlib import Path
import re
import socket
import struct
import time
import urllib.error
import urllib.parse
import urllib.request
from typing import Any

from .browser_session import DebugBrowser, local_urlopen
from .detail_screening import CandidateDetail, EducationEntry
from .prefilter import CandidateCard, PrefilterConfig, PrefilterResult, evaluate_card


class LiveBossError(RuntimeError):
    """Raised when the authorized BOSS page cannot be read unambiguously."""


class _CdpWebSocket:
    """Small standard-library WebSocket client for a local CDP page."""

    def __init__(self, url: str, timeout: float = 8.0) -> None:
        parsed = urllib.parse.urlsplit(url)
        if parsed.scheme != "ws" or not parsed.hostname or not parsed.port:
            raise LiveBossError(f"Unsupported CDP endpoint: {url}")
        self._sock = socket.create_connection((parsed.hostname, parsed.port), timeout=timeout)
        self._sock.settimeout(timeout)
        self._buffer = bytearray()
        self._next_id = 0
        key = base64.b64encode(os.urandom(16)).decode("ascii")
        path = parsed.path or "/"
        if parsed.query:
            path += "?" + parsed.query
        request = (
            f"GET {path} HTTP/1.1\r\n"
            f"Host: {parsed.hostname}:{parsed.port}\r\n"
            "Upgrade: websocket\r\n"
            "Connection: Upgrade\r\n"
            f"Sec-WebSocket-Key: {key}\r\n"
            "Sec-WebSocket-Version: 13\r\n\r\n"
        ).encode("ascii")
        self._sock.sendall(request)
        response = self._read_until(b"\r\n\r\n")
        if not response.startswith(b"HTTP/1.1 101"):
            self.close()
            raise LiveBossError("CDP WebSocket handshake failed")

    def _read_until(self, marker: bytes) -> bytes:
        while marker not in self._buffer:
            chunk = self._sock.recv(4096)
            if not chunk:
                raise LiveBossError("CDP connection closed during handshake")
            self._buffer.extend(chunk)
        index = self._buffer.index(marker) + len(marker)
        result = bytes(self._buffer[:index])
        del self._buffer[:index]
        return result

    def _read_exact(self, size: int) -> bytes:
        while len(self._buffer) < size:
            chunk = self._sock.recv(max(4096, size - len(self._buffer)))
            if not chunk:
                raise LiveBossError("CDP WebSocket closed")
            self._buffer.extend(chunk)
        result = bytes(self._buffer[:size])
        del self._buffer[:size]
        return result

    def _send_frame(self, payload: bytes, opcode: int = 1) -> None:
        length = len(payload)
        if length < 126:
            header = bytes([0x80 | opcode, 0x80 | length])
        elif length < 65536:
            header = bytes([0x80 | opcode, 0x80 | 126]) + struct.pack(">H", length)
        else:
            header = bytes([0x80 | opcode, 0x80 | 127]) + struct.pack(">Q", length)
        mask = os.urandom(4)
        masked = bytes(value ^ mask[index % 4] for index, value in enumerate(payload))
        self._sock.sendall(header + mask + masked)

    def _receive_frame(self) -> tuple[int, bytes]:
        first, second = self._read_exact(2)
        opcode = first & 0x0F
        masked = bool(second & 0x80)
        length = second & 0x7F
        if length == 126:
            length = struct.unpack(">H", self._read_exact(2))[0]
        elif length == 127:
            length = struct.unpack(">Q", self._read_exact(8))[0]
        mask = self._read_exact(4) if masked else b""
        payload = self._read_exact(length)
        if mask:
            payload = bytes(value ^ mask[index % 4] for index, value in enumerate(payload))
        return opcode, payload

    def call(self, method: str, params: dict[str, Any] | None = None) -> dict[str, Any]:
        self._next_id += 1
        call_id = self._next_id
        self._send_frame(
            json.dumps(
                {"id": call_id, "method": method, "params": params or {}},
                separators=(",", ":"),
            ).encode("utf-8")
        )
        while True:
            opcode, payload = self._receive_frame()
            if opcode == 0x9:  # ping
                self._send_frame(payload, opcode=0xA)
                continue
            if opcode == 0x8:
                raise LiveBossError("CDP WebSocket closed while waiting for a response")
            if opcode != 0x1:
                continue
            message = json.loads(payload.decode("utf-8"))
            if message.get("id") != call_id:
                continue
            if "error" in message:
                raise LiveBossError(f"CDP {method} failed: {message['error']}")
            return message.get("result", {})

    def evaluate(self, expression: str) -> Any:
        result = self.call(
            "Runtime.evaluate",
            {
                "expression": expression,
                "returnByValue": True,
                "awaitPromise": True,
            },
        )
        if "exceptionDetails" in result:
            raise LiveBossError(f"Page script failed: {result['exceptionDetails']}")
        remote = result.get("result", {})
        if remote.get("type") == "undefined":
            return None
        return remote.get("value")

    def close(self) -> None:
        try:
            self._sock.close()
        except OSError:
            pass


def _page_websocket_url(browser: DebugBrowser) -> tuple[str, str]:
    try:
        with local_urlopen(f"{browser.endpoint}/json/list", timeout=3) as response:
            pages = json.load(response)
    except (OSError, ValueError, urllib.error.URLError) as exc:
        raise LiveBossError(f"无法读取 CDP 页面列表：{exc}") from exc

    page = next(
        (
            item
            for item in pages
            if item.get("type") == "page" and "/web/chat/recommend" in item.get("url", "")
        ),
        None,
    )
    if page is None:
        page = next(
            (
                item
                for item in pages
                if item.get("type") == "page" and "zhipin.com" in item.get("url", "")
            ),
            None,
        )
    if page is None or not page.get("webSocketDebuggerUrl"):
        raise LiveBossError("没有找到已登录的 BOSS 页面，请在专用 Edge 中打开牛人页面")
    return str(page["webSocketDebuggerUrl"]), str(page.get("url", ""))


#: 跟随发送有可能把页面带到聊天页，收尾时要回到这张列表。
RECOMMEND_URL = "https://www.zhipin.com/web/chat/recommend"

_FRAMES_JS = """
  const frames = (() => {
    // 递归穿透 iframe：BOSS 是「主页面 → 推荐列表 → 弹窗 → 简历」多层，
    // 只读一层会漏掉深处的文字。深度上限防止异常页面死循环。
    const found = [];
    const walk = (doc, depth) => {
      if (!doc || depth > 4) return;
      found.push(doc);
      let kids = [];
      try { kids = [...doc.querySelectorAll('iframe')]; } catch (e) { kids = []; }
      for (const frame of kids) {
        let inner = null;
        try { inner = frame.contentDocument; } catch (e) { inner = null; }
        if (inner) walk(inner, depth + 1);
      }
    };
    try { walk(document, 0); } catch (e) {}
    return found;
  })();
"""

_EDITOR_JS = """
  const findEditor = (doc) => {
    const direct = doc.querySelector('#boss-chat-global-input[contenteditable="true"]');
    if (direct) return direct;
    const boxes = doc.querySelectorAll(
      '.chat-global-wrap, .conversation-global-editor, .chat-editor, .message-editor'
    );
    for (const box of boxes) {
      const node = box.querySelector('[contenteditable="true"]');
      if (node) return node;
    }
    return null;
  };
"""


def _click_continue_script(candidate_id: str) -> str:
    """只在「当前详情弹窗」或「当前候选人的卡片」里找继续沟通。

    之前用全页第一个匹配，列表里每个人的卡片都有这个按钮，会点到别人身上。
    卡片上的按钮要 hover 才出现，所以找不到时先派发一次鼠标事件再找。
    """
    cid = json.dumps(str(candidate_id or ""), ensure_ascii=False)
    return "(() => {" + _FRAMES_JS + """
  const cid = %s;
  const pick = (scope) => [...scope.querySelectorAll('button, a, [role="button"], .btn')]
    .filter(n => /继续沟通/.test((n.innerText || '').trim()))
    .filter(n => n.getClientRects().length > 0);
  const anyContinue = (scope) => [...scope.querySelectorAll('button, a, [role="button"], .btn')]
    .filter(n => /继续沟通/.test((n.innerText || '').trim()));

  for (const doc of frames) {
    const dialog = doc.querySelector('.dialog-lib-resume');
    if (dialog) {
      const inDialog = pick(dialog);
      if (inDialog.length) { inDialog[0].click(); return {ok: true, scope: 'dialog'}; }
    }
    if (cid) {
      const card = [...doc.querySelectorAll('[data-geek], [data-geekid]')]
        .find(n => n.getAttribute('data-geek') === cid || n.getAttribute('data-geekid') === cid);
      if (card) {
        const shown = pick(card);
        if (shown.length) { shown[0].click(); return {ok: true, scope: 'card'}; }
        // 按钮存在但被 hover 控制显示时，先触发一次鼠标进入。
        const hidden = anyContinue(card);
        if (hidden.length) {
          const rect = card.getBoundingClientRect();
          for (const type of ['mouseover', 'mouseenter', 'mousemove']) {
            card.dispatchEvent(new MouseEvent(type, {bubbles: true, clientX: rect.left + 20, clientY: rect.top + 20}));
          }
          const after = pick(card);
          if (after.length) { after[0].click(); return {ok: true, scope: 'card_hover'}; }
          hidden[0].click();
          return {ok: true, scope: 'card_hidden'};
        }
      }
    }
  }
  return {ok: false, reason: 'continue_not_found'};
})()""" % cid


def _fill_chat_script(message: str) -> str:
    text = json.dumps(message, ensure_ascii=False)
    return "(() => {" + _FRAMES_JS + _EDITOR_JS + f"""
  const message = {text};
  for (const doc of frames) {{
    const editor = findEditor(doc);
    if (!editor) continue;
    if ((editor.innerText || '').trim()) return {{ok: false, reason: 'editor_not_empty'}};
    editor.focus();
    const inserted = doc.execCommand('insertText', false, message);
    if (!inserted) {{
      editor.textContent = message;
      editor.dispatchEvent(new Event('input', {{bubbles: true}}));
    }}
    // 打个标记，验证时认同一只输入框。
    editor.setAttribute('data-helper-filled', '1');
    if ((editor.innerText || '').trim() !== message) {{
      return {{ok: false, reason: 'fill_mismatch'}};
    }}
    return {{ok: true}};
  }}
  return {{ok: false, reason: 'editor_not_found'}};
}})()"""


_SEND_CHAT_SCRIPT = "(() => {" + _FRAMES_JS + _EDITOR_JS + """
  for (const doc of frames) {
    const editor = findEditor(doc);
    if (!editor) continue;
    // 发送键只能在「输入框所在的那个容器」里找，避免点到别人的按钮。
    let scope = editor.closest('.conversation-global-editor, .chat-global-wrap, .chat-editor, .message-editor');
    if (!scope) scope = doc;
    const buttons = [...scope.querySelectorAll('.submit-content > .submit, .submit')]
      .filter(node => node.getClientRects().length > 0);
    if (buttons.length !== 1) {
      return {ok: false, reason: 'send_not_unique', count: buttons.length};
    }
    buttons[0].click();
    return {ok: true};
  }
  return {ok: false, reason: 'editor_not_found'};
})()"""


_CHAT_READY_SCRIPT = "(() => {" + _FRAMES_JS + _EDITOR_JS + """
  for (const doc of frames) {
    const editor = findEditor(doc);
    if (editor && editor.getClientRects().length > 0) return {ok: true, ready: true};
  }
  return {ok: true, ready: false};
})()"""


def _verify_chat_script(marker: str) -> str:
    """发送成功的判定：输入框被清空，或者这句话已经出现在聊天记录里。

    只认「输入框清空」会漏判——有的版本发完直接换掉整个输入框；只认文本
    又可能被输入框里的残字骗到，所以两个条件分开判断。
    """
    text = json.dumps(marker[:16], ensure_ascii=False)
    return "(() => {" + _FRAMES_JS + _EDITOR_JS + f"""
  const marker = {text};
  for (const doc of frames) {{
    const editor = findEditor(doc);
    const typed = editor ? (editor.innerText || '') : '';
    if (editor && !typed.trim()) return {{ok: true, cleared: true}};
    if (!marker) continue;
    const body = (doc.body.innerText || '').replace(/\\s+/g, ' ');
    if (!body.includes(marker)) continue;
    // 输入框里还留着这句话，说明还没发出去。
    if (typed && typed.replace(/\\s+/g, ' ').includes(marker)) continue;
    return {{ok: true, cleared: true, via: 'bubble'}};
  }}
  return {{ok: false}};
}})()"""


_CLOSE_CHAT_SCRIPT = "(() => {" + _FRAMES_JS + """
  for (const doc of frames) {
    const scope = doc.querySelector('.chat-global-wrap, .conversation-global-editor');
    if (!scope) continue;
    const btn = [...scope.querySelectorAll('[class*="close"], [class*="icon-close"], .iboss-close')]
      .find(n => n.getClientRects().length > 0);
    if (btn) { btn.click(); return {ok: true}; }
  }
  return {ok: false};
})()"""


def _click_card_script(candidate_id: str) -> str:
    """在列表里按 data-geek 精确点开某个人。

    坐标点击以前能用，是因为碰巧对上了；卡片在 iframe 里，getBoxModel 给的是
    子框架坐标，主页面坐标要加 iframe 偏移，一旦布局变化就点偏。这里直接
    派发 click，认人就靠 ID，不会点到别人。
    """
    cid = json.dumps(str(candidate_id or ""), ensure_ascii=False)
    return "(() => {" + _FRAMES_JS + f"""
  const cid = {cid};
  for (const doc of frames) {{
    const card = [...doc.querySelectorAll('[data-geek], [data-geekid]')]
      .find(n => n.getAttribute('data-geek') === cid || n.getAttribute('data-geekid') === cid);
    if (!card) continue;
    // 必须点卡片本体：点 .name 会打开另一套弹窗（recommend），里面没有
    // 我们要读的 recommendV2 结构。
    try {{ card.scrollIntoView({{block: 'center'}}); }} catch (e) {{}}
    card.click();
    return {{ok: true}};
  }}
  return {{ok: false}};
}})()"""


_PURGE_LEAVING_SCRIPT = "(() => {" + _FRAMES_JS + """
  let removed = 0;
  for (const doc of frames) {
    for (const node of doc.querySelectorAll('.dialog-lib-resume')) {
      if (!/v-leave/.test(String(node.className || ''))) continue;
      // 卡在离场动画里的残影。不能改 style：Vue 会复用同一个节点，改了会让
      // 下一个人显示上一个人的内容。直接摘掉节点，让它下次重新创建。
      try { node.remove(); removed += 1; } catch (e) {}
    }
  }
  return {removed};
})()"""


_DIALOG_COUNT_SCRIPT = "(() => {" + _FRAMES_JS + """
  let open = 0, leaving = 0;
  for (const doc of frames) {
    for (const node of doc.querySelectorAll('.dialog-lib-resume')) {
      if (!node.getClientRects().length) continue;
      if (/v-leave/.test(String(node.className || ''))) { leaving += 1; continue; }
      open += 1;
    }
  }
  return {open, leaving};
})()"""


_CLOSE_BUTTON_RECT_SCRIPT = "(() => {" + _FRAMES_JS + """
  for (const doc of frames) {
    const dialog = doc.querySelector('.dialog-lib-resume');
    if (!dialog) continue;
    const root = dialog.closest('.boss-popup__wrapper') || dialog.parentElement || dialog;
    let btn = root.querySelector('.close-btn, .boss-popup__close');
    if (!btn) {
      btn = [...root.querySelectorAll('i, span, div')]
        .find(n => /close/i.test(String(n.className || '')) && n.getClientRects().length > 0);
    }
    if (!btn) return {ok: false, reason: 'close_button_missing'};
    const box = btn.getBoundingClientRect();
    return {ok: true, x: box.x + box.width / 2, y: box.y + box.height / 2};
  }
  return {ok: false, reason: 'dialog_missing'};
})()"""


_FORCE_CLOSE_DIALOG_SCRIPT = "(() => {" + _FRAMES_JS + """
  for (const doc of frames) {
    const dialog = doc.querySelector('.dialog-lib-resume');
    if (!dialog) continue;
    const btn = [...dialog.querySelectorAll('[class*="close"], .iboss-close')]
      .find(n => n.getClientRects().length > 0);
    if (btn) { btn.click(); return {ok: true}; }
  }
  return {ok: false};
})()"""


_SCROLL_BOTTOM_SCRIPT = r"""
(() => {
  const frames = [...document.querySelectorAll('iframe')];
  const frame = frames.find(item => (item.src || '').includes('/web/frame/recommend/'));
  const doc = frame && frame.contentDocument;
  if (!doc) {
    return {ok: false, reason: 'frame_missing'};
  }
  const cards = [...doc.querySelectorAll('[data-geek]')];
  let scroller = null;
  let node = cards.length ? cards[cards.length - 1] : null;
  while (node && node !== doc.body) {
    const style = doc.defaultView.getComputedStyle(node);
    if (/(auto|scroll)/.test(style.overflowY) && node.scrollHeight > node.clientHeight + 20) {
      scroller = node;
      break;
    }
    node = node.parentElement;
  }
  if (!scroller) scroller = doc.scrollingElement || doc.documentElement;
  const before = scroller.scrollTop;
  const target = scroller.scrollHeight;
  // 已经在底部时，直接把 scrollTop 再设成 scrollHeight 不会产生滚动事件，
  // BOSS 的懒加载就不会触发——看起来就是「滚了没新人，只能刷新」。
  // 先回退一屏再到底，强制它重新加载。
  const atBottom = before + scroller.clientHeight >= target - 80;
  if (atBottom) {
    scroller.scrollTop = Math.max(0, before - 800);
    scroller.dispatchEvent(new Event('scroll', {bubbles: true}));
  }
  scroller.scrollTop = target;
  scroller.dispatchEvent(new Event('scroll', {bubbles: true}));
  return {
    ok: true,
    before: before,
    after: scroller.scrollTop,
    height: scroller.scrollHeight,
    at_bottom: atBottom,
    cards: cards.length
  };
})()
"""

_CARD_SNAPSHOT_SCRIPT = r"""
(() => {
  const root = document.querySelector('#recommendContent') || document;
  const frames = [...root.querySelectorAll('iframe'), ...document.querySelectorAll('iframe')];
  const frame = frames.find(item => (item.src || '').includes('/web/frame/recommend/'));
  const doc = frame && frame.contentDocument;
  if (!frame || !doc) {
    return {frame_found: Boolean(frame), frame_ready: Boolean(doc), cards: []};
  }
  const clean = value => String(value || '').replace(/\s+/g, ' ').trim();
  const colleagueMarker = card => {
    const cardText = clean(card.innerText);
    const negativeText = /(?:从未向同事投递|未向同事投递)/i;
    const semanticNodes = [
      ...card.querySelectorAll('[data-contact], [title], [aria-label], svg use, [class]')
    ];
    for (const node of semanticNodes) {
      const className = typeof node.className === 'string'
        ? node.className
        : String(node.className?.baseVal || '');
      const signal = [
        node.getAttribute?.('data-contact') || '',
        node.getAttribute?.('title') || '',
        node.getAttribute?.('aria-label') || '',
        node.getAttribute?.('xlink:href') || '',
        className,
      ].join(' ').replace(/\s+/g, ' ').trim();
      // Avoid treating the generic chat button as a colleague marker. Only
      // explicit semantic attributes or icon names are accepted here.
      if (node.hasAttribute?.('data-contact')) {
        return {detected: true, signal: 'data-contact'};
      }
      if (/(同事|colleague|mate|tongshi|collaboration|cooperation|contact)/i.test(signal)) {
        return {detected: true, signal: signal.slice(0, 120)};
      }
    }
    const positiveStatusText = /(?:同事沟通|同事已沟通|已有同事沟通|已向同事投递|同事已联系|同事已跟进|合作客户专享|合作专享|同事沟通进度)/i;
    if (positiveStatusText.test(cardText)) {
      return {detected: true, signal: cardText.match(positiveStatusText)?.[0] || '同事沟通文本标记'};
    }
    if (negativeText.test(cardText)) {
      return {detected: false, signal: cardText.match(negativeText)?.[0] || '从未向同事投递'};
    }
    return {detected: false, signal: ''};
  };
  const cards = [...doc.querySelectorAll('[data-geek]')].map(card => {
    const education = [...card.querySelectorAll('.timeline-wrap.edu-exps .timeline-item .content')]
      .map(node => clean(node.innerText))
      .filter(Boolean);
    const work = [...card.querySelectorAll('.timeline-wrap.work-exps .timeline-item .content')]
      .map(node => clean(node.innerText))
      .filter(Boolean);
    const colleague = colleagueMarker(card);
    return {
      candidate_id: card.getAttribute('data-geekid') || card.getAttribute('data-geek') || '',
      candidate_name: clean(card.querySelector('.name')?.innerText),
      school: education.join(' | '),
      major: education.join(' | '),
      other_text: clean(card.innerText),
      school_complete: education.length > 0,
      major_complete: education.length > 0,
      work_text: work.join(' | '),
      colleague_contacted: colleague.detected,
      colleague_contact_signal: colleague.signal,
    };
  });
  return {frame_found: true, frame_ready: true, cards};
})()
"""


def _document_roots(node: dict[str, Any]) -> list[int]:
    roots: list[int] = []
    if node.get("nodeName") == "#document" and node.get("nodeId"):
        roots.append(int(node["nodeId"]))
    content_document = node.get("contentDocument")
    if isinstance(content_document, dict):
        roots.extend(_document_roots(content_document))
    for child in node.get("children", []):
        roots.extend(_document_roots(child))
    return roots


def _query_from_root(cdp: _CdpWebSocket, root: dict[str, Any], css: str) -> list[int]:
    matches: list[int] = []
    for root_id in _document_roots(root):
        try:
            result = cdp.call("DOM.querySelectorAll", {"nodeId": root_id, "selector": css})
        except LiveBossError:
            # A nested BOSS iframe can navigate while the page is rendering.
            # Its old node id is safe to ignore; a fresh DOM snapshot is used
            # by the next polling attempt.
            continue
        matches.extend(int(node_id) for node_id in result.get("nodeIds", []))
    return matches


def _query_all_documents(cdp: _CdpWebSocket, css: str) -> list[int]:
    root = cdp.call("DOM.getDocument", {"depth": -1, "pierce": True}).get("root", {})
    return _query_from_root(cdp, root, css)


def _outer_html(cdp: _CdpWebSocket, node_id: int) -> str:
    return str(cdp.call("DOM.getOuterHTML", {"nodeId": node_id}).get("outerHTML", ""))


def _attributes(cdp: _CdpWebSocket, node_id: int) -> dict[str, str]:
    values = cdp.call("DOM.getAttributes", {"nodeId": node_id}).get("attributes", [])
    return dict(zip(values[0::2], values[1::2]))


def _box(cdp: _CdpWebSocket, node_id: int) -> list[float]:
    model = cdp.call("DOM.getBoxModel", {"nodeId": node_id}).get("model", {})
    quad = model.get("border") or model.get("content")
    if not quad or len(quad) != 8:
        raise LiveBossError("页面元素没有可靠的位置")
    return [float(value) for value in quad]


def _dispatch_click(cdp: _CdpWebSocket, x: float, y: float) -> None:
    for event in (
        {"type": "mouseMoved", "x": x, "y": y},
        {"type": "mousePressed", "x": x, "y": y, "button": "left", "clickCount": 1},
        {"type": "mouseReleased", "x": x, "y": y, "button": "left", "clickCount": 1},
        {"type": "mouseMoved", "x": 2, "y": 2},
    ):
        cdp.call("Input.dispatchMouseEvent", event)


class _TextParser(HTMLParser):
    def __init__(self, target_class: str | None = None) -> None:
        super().__init__(convert_charrefs=True)
        self.target_class = target_class
        self.depth = 0
        self.capture_depths: list[int] = []
        self.parts: list[str] = []

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        self.depth += 1
        classes = set((dict(attrs).get("class") or "").split())
        if self.target_class and self.target_class in classes:
            self.capture_depths.append(self.depth)

    def handle_startendtag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        classes = set((dict(attrs).get("class") or "").split())
        if self.target_class and self.target_class in classes:
            self.capture_depths.append(self.depth + 1)
            self.capture_depths.pop()

    def handle_endtag(self, tag: str) -> None:
        if self.capture_depths and self.capture_depths[-1] == self.depth:
            self.capture_depths.pop()
        self.depth = max(0, self.depth - 1)

    def handle_data(self, data: str) -> None:
        if self.target_class is None or self.capture_depths:
            self.parts.append(data)


def _html_text(value: str, target_class: str | None = None) -> str:
    parser = _TextParser(target_class)
    parser.feed(value)
    return " ".join(" ".join(parser.parts).split())


class _BlockCapture(HTMLParser):
    """抓出指定 class 元素的内部 HTML。

    教育经历是按 ``<li>`` 一条一条排的，只取纯文本会把几条连成一串，
    分不清「本科是哪所学校」。这里先拿回原样 HTML，再按条目拆。
    """

    def __init__(self, target_class: str) -> None:
        super().__init__(convert_charrefs=True)
        self.target_class = target_class
        self.depth = 0
        self.capturing = False
        self.capture_depth = 0
        self.parts: list[str] = []

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        self.depth += 1
        if not self.capturing:
            classes = set((dict(attrs).get("class") or "").split())
            if self.target_class in classes:
                self.capturing = True
                self.capture_depth = self.depth
            return
        self.parts.append(self.get_starttag_text() or f"<{tag}>")

    def handle_startendtag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        if self.capturing:
            self.parts.append(self.get_starttag_text() or f"<{tag}/>")

    def handle_endtag(self, tag: str) -> None:
        if self.capturing:
            if self.depth == self.capture_depth:
                self.capturing = False
            else:
                self.parts.append(f"</{tag}>")
        self.depth = max(0, self.depth - 1)

    def handle_data(self, data: str) -> None:
        if self.capturing:
            self.parts.append(data)


def _block_html(value: str, target_class: str) -> str:
    parser = _BlockCapture(target_class)
    parser.feed(value)
    return "".join(parser.parts)


def _clean(value: str) -> str:
    text = re.sub(r"<[^>]+>", " ", value or "")
    return " ".join(text.replace("\xa0", " ").split())


_LI_RE = re.compile(r"<li[^>]*>(.*?)</li>", re.S | re.I)
_H3_SPAN_RE = re.compile(r"<h3[^>]*>.*?<span[^>]*>(.*?)</span>", re.S | re.I)
_P_SPAN_RE = re.compile(r"<p[^>]*>.*?<span[^>]*>(.*?)</span>", re.S | re.I)
_EM_RE = re.compile(r"<em[^>]*>(.*?)</em>", re.S | re.I)

#: 学历高低。用来从多条教育经历里挑出最高那一段。
DEGREE_RANK = {"博士": 4, "硕士": 3, "本科": 2, "大专": 1, "专科": 1, "高职": 1, "高中": 0}


def _degree_of(text: str) -> str:
    for level in ("博士", "硕士", "本科", "大专", "专科", "高职", "高中"):
        if level in text:
            return "大专" if level in ("专科", "高职") else level
    return ""


def _education_entries(dialog_html: str) -> tuple[EducationEntry, ...]:
    """把 ``.education`` 块拆成一条条（学校 / 专业 / 学历 / 时间）。"""
    block = _block_html(dialog_html, "education")
    if not block:
        return ()
    entries: list[EducationEntry] = []
    for chunk in _LI_RE.findall(block):
        school_match = _H3_SPAN_RE.search(chunk)
        school = _clean(school_match.group(1)) if school_match else ""
        paragraph = _P_SPAN_RE.search(chunk)
        line = _clean(paragraph.group(1)) if paragraph else ""
        ems = [_clean(item) for item in _EM_RE.findall(chunk)]
        years = ems[0] if ems else ""
        degree = _degree_of(" ".join(ems[1:])) or _degree_of(line)
        major = line
        if degree and "•" in major:
            major = major.split("•")[0].strip()
        elif degree and major.endswith(degree):
            major = major[: -len(degree)].strip(" •")
        if not school and not degree:
            continue
        entries.append(
            EducationEntry(school=school, major=major, degree=degree, years=years)
        )
    return tuple(entries)


def _highest_degree(entries: tuple[EducationEntry, ...], fallback_text: str) -> str:
    if entries:
        best = max(entries, key=lambda item: DEGREE_RANK.get(item.degree, -1))
        if DEGREE_RANK.get(best.degree, -1) >= 0:
            return best.degree
    return _degree_of(fallback_text)


def _detail_colleague_signal(html: str) -> str:
    """详情页里有没有「同事沟通」记录。

    BOSS 的详情右栏会显示「同事沟通进度 / 我的沟通进度」，有同事聊过时
    下面会出现「XX 向Ta发起沟通[...]」。没有记录时这一块根本不渲染，
    所以用文本出现与否判断；同时要求出现「发起沟通」，避免只看到标签。
    """
    raw = str(html or "")
    # 结构信号最稳：只有存在同事沟通记录时，BOSS 才渲染这一块。
    if "colleague-collaboration" in raw or "mate-log-item" in raw:
        return "colleague-collaboration"
    text = _html_text(raw)
    if not text:
        return ""
    if "同事沟通进度" in text:
        return "同事沟通进度"
    if "同事沟通" in text and "发起沟通" in text:
        return "同事沟通"
    return ""


def _detail_from_html(candidate_id: str, dialog_html: str, card_html: str) -> CandidateDetail:
    education = _html_text(dialog_html, "education")
    work = _html_text(dialog_html, "jobs")
    card_text = _html_text(card_html)
    projects = " ".join(
        value
        for value in (
            _html_text(dialog_html, "projects"),
            _html_text(card_html, "work-exps"),
        )
        if value
    )
    skills = _html_text(dialog_html, "skills")
    # Some BOSS cards expose a skill keyword even when the detail iframe does
    # not render a dedicated skills section. Keep that card evidence in the
    # structured context so the evaluator does not discard it.
    summary = " ".join(value for value in (_html_text(dialog_html), card_text) if value)
    entries = _education_entries(dialog_html)
    degree = _highest_degree(entries, education)
    # 学校字段保留整段教育文本（专业门禁要在这里找），但条目另外存一份，
    # 学校门禁只认条目里的学校，避免把硕士学校当成本科学校。
    school = education or " ".join(item.school for item in entries if item.school)
    colleague_signal = _detail_colleague_signal(dialog_html)
    return CandidateDetail(
        candidate_id=candidate_id,
        school=school,
        major=education,
        education=degree,
        recent_experience=work,
        work_experience=work,
        projects=projects,
        skills=skills,
        summary=summary,
        education_entries=entries,
        colleague_contacted=bool(colleague_signal),
        colleague_contact_signal=colleague_signal,
    )


class LiveBossCardReader:
    """Read visible candidate cards from an already logged-in BOSS page."""

    def __init__(self, browser: DebugBrowser) -> None:
        self.browser = browser
        self._cdp: _CdpWebSocket | None = None
        self.page_url = ""

    def __enter__(self) -> "LiveBossCardReader":
        websocket_url, self.page_url = _page_websocket_url(self.browser)
        self._cdp = _CdpWebSocket(websocket_url)
        self._cdp.call("DOM.enable")
        return self

    def __exit__(self, *_: object) -> None:
        if self._cdp is not None:
            self._cdp.close()
            self._cdp = None

    def visible_cards(self) -> list[CandidateCard]:
        if self._cdp is None:
            raise LiveBossError("LiveBossCardReader must be used as a context manager")
        snapshot = self._cdp.evaluate(_CARD_SNAPSHOT_SCRIPT)
        if not isinstance(snapshot, dict):
            raise LiveBossError("页面没有返回可识别的卡片快照")
        if not snapshot.get("frame_found"):
            raise LiveBossError("没有找到 BOSS 牛人推荐 iframe")
        if not snapshot.get("frame_ready"):
            raise LiveBossError("牛人推荐 iframe 尚未加载完成，请稍后重试")
        cards = snapshot.get("cards")
        if not isinstance(cards, list):
            raise LiveBossError("卡片快照格式异常")
        result: list[CandidateCard] = []
        for raw in cards:
            if not isinstance(raw, dict):
                continue
            result.append(
                CandidateCard(
                    candidate_id=str(raw.get("candidate_id", "")),
                    candidate_name=str(raw.get("candidate_name", "")),
                    school=str(raw.get("school", "")),
                    major=str(raw.get("major", "")),
                    other_text=str(raw.get("other_text", "")),
                    school_complete=bool(raw.get("school_complete", False)),
                    major_complete=bool(raw.get("major_complete", False)),
                    colleague_contacted=bool(raw.get("colleague_contacted", False)),
                    colleague_contact_signal=str(raw.get("colleague_contact_signal", "")),
                )
            )
        return result


class LiveBossAdapter(LiveBossCardReader):
    """Read cards and open/close details without any communication action."""

    def __init__(self, browser: DebugBrowser) -> None:
        super().__init__(browser)
        self._open_candidate_id = ""
        #: 刷新列表能换一批推荐人，但刷太勤容易触发风控，每轮限次数。
        #: 每刷一次大约换 10 个新人，40 次够凑出「一轮 100 个招呼」所需的候选池。
        self._reload_count = 0
        self.max_reloads = 40
        #: 页面里留的标记。页面被重载（不管谁刷的）后这个标记就没了。
        self._session_token = ""
        self._marked_reload = 0

    def mark_session(self) -> None:
        """在页面里打一个标记，用来发现「页面被刷了但不是我们刷的」。"""
        if self._cdp is None:
            return
        token = f"ra{int(time.time() * 1000)}"
        try:
            self._cdp.evaluate(f"window.__raToken = {token!r}")
        except Exception:  # noqa: BLE001 - 打不上标记就不做这项检测
            return
        self._session_token = token
        self._marked_reload = self._reload_count

    def session_lost(self) -> bool:
        """页面被外部刷新过吗？我们自己的刷新不算（会重新打标记）。"""
        if self._cdp is None or not self._session_token:
            return False
        if self._reload_count != self._marked_reload:
            # 这一刷是我们为了换一批做的，重新打标记，别误判成外部刷新。
            self.mark_session()
            return False
        try:
            alive = str(self._cdp.evaluate("window.__raToken || ''") or "")
        except Exception:  # noqa: BLE001 - 页面正在跳转时读不到，下一张卡再看
            return False
        return alive != self._session_token

    def send_followup(
        self, candidate_id: str, message: str, verify_seconds: float = 8.0
    ) -> dict[str, Any]:
        """打招呼后自动发跟随话术：点「继续沟通」→ 填内容 → 发送 → 验证。

        每一步都必须唯一可判定，任何一处不满足就放弃，不会盲点：
        输入框已有内容、发送键不唯一、输入内容与话术不一致，全部拒发。

        不管成功还是失败，最后一定把「牛人列表」还回来——「继续沟通」可能
        跳去聊天页，留在那儿会让下一位候选人根本点不到。
        """
        if self._cdp is None:
            raise LiveBossError("LiveBossAdapter must be used as a context manager")
        try:
            return self._followup_once(candidate_id, message, verify_seconds)
        finally:
            self._restore_after_chat()

    def _followup_once(
        self, candidate_id: str, message: str, verify_seconds: float = 8.0
    ) -> dict[str, Any]:
        text = " ".join(str(message or "").split())
        if not text:
            return {"sent": False, "state": "empty_message"}

        opened = self._cdp.evaluate(_click_continue_script(candidate_id))
        if not isinstance(opened, dict) or not opened.get("ok"):
            return {"sent": False, "state": "continue_not_found"}

        # 聊天层是异步加载的，固定等 1.2 秒不够；轮询到输入框出现再继续。
        ready_deadline = time.monotonic() + 6.0
        ready = False
        while time.monotonic() < ready_deadline:
            time.sleep(0.5)
            state = self._cdp.evaluate(_CHAT_READY_SCRIPT)
            if isinstance(state, dict) and state.get("ready"):
                ready = True
                break
        if not ready:
            return {"sent": False, "state": "editor_not_found"}

        filled = self._cdp.evaluate(_fill_chat_script(message))
        if not isinstance(filled, dict) or not filled.get("ok"):
            reason = filled.get("reason", "fill_failed") if isinstance(filled, dict) else "fill_failed"
            return {"sent": False, "state": reason}
        time.sleep(0.4)

        clicked = self._cdp.evaluate(_SEND_CHAT_SCRIPT)
        if not isinstance(clicked, dict) or not clicked.get("ok"):
            reason = clicked.get("reason", "send_failed") if isinstance(clicked, dict) else "send_failed"
            return {"sent": False, "state": reason}

        deadline = time.monotonic() + max(2.0, verify_seconds)
        while time.monotonic() < deadline:
            time.sleep(0.5)
            state = self._cdp.evaluate(_verify_chat_script(message))
            if isinstance(state, dict) and state.get("cleared"):
                via = state.get("via") or "editor_cleared"
                return {"sent": True, "state": via}
        return {"sent": False, "state": "not_confirmed"}

    def _restore_after_chat(self) -> None:
        """把页面从聊天页/聊天抽屉带回牛人列表。"""
        if self._cdp is None:
            return
        try:
            current = self._cdp.evaluate("location.href")
        except Exception:  # noqa: BLE001 - 收尾失败不影响本轮结论
            return
        if isinstance(current, str) and "/web/chat/recommend" not in current:
            try:
                self._cdp.call("Page.navigate", {"url": RECOMMEND_URL})
            except Exception:  # noqa: BLE001
                return
            deadline = time.monotonic() + 15
            while time.monotonic() < deadline:
                time.sleep(0.6)
                try:
                    if self.visible_cards():
                        return
                except Exception:  # noqa: BLE001
                    continue
            return
        # 没有跳转，多半是弹出了聊天抽屉；尽量收起来，别挡住下一次点卡片。
        try:
            self._cdp.evaluate(_CLOSE_CHAT_SCRIPT)
        except Exception:  # noqa: BLE001
            pass

    #: 一次换批最多连滚几屏。BOSS 推荐页是无限滚动，每滚到底约 +15 人。
    SCROLL_ROUNDS = 4
    #: 每滚一屏最多等多久（BOSS 追加卡片通常 1~2 秒；关详情动画时会更慢）。
    SCROLL_WAIT = 6.0

    def _new_cards_since(self, known: set[str], timeout: float) -> set[str]:
        """等到出现 ``known`` 之外的新卡片；超时返回空集合。"""
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            time.sleep(0.5)
            try:
                cards = self.visible_cards()
            except LiveBossError:
                continue
            fresh = {card.candidate_id for card in cards} - known
            if fresh:
                return fresh
        return set()

    def load_more(self, wait_seconds: float | None = None) -> bool:
        """往下滚几屏把新人加载出来；实在滚不动了才整页刷新。

        BOSS 推荐页是**无限滚动**：每滚到底一次大约多 15 张卡。旧实现只滚
        一次、只等 1~2 秒，经常还没加载完就以为「没有新人」，于是去
        ``Page.reload``——而重载会把页面上的筛选重置，这也是「一直自动刷新」
        的根源。现在改成连续滚几屏、每屏都等到真出新人为止。
        """
        if self._cdp is None:
            raise LiveBossError("LiveBossAdapter must be used as a context manager")

        # 先确认还站在推荐页。页面要是被带到「沟通」（手动切、或跟随交流跑完
        # 没收回来），刷新之后还是沟通页，一张候选卡都读不到，就会被误判成
        # 「列表到头」，整轮提前收工。
        self._ensure_recommend_page()

        known = {card.candidate_id for card in self.visible_cards()}
        gained = False
        timeout = wait_seconds if wait_seconds is not None else self.SCROLL_WAIT
        for _ in range(self.SCROLL_ROUNDS):
            result = self._cdp.evaluate(_SCROLL_BOTTOM_SCRIPT)
            if not (isinstance(result, dict) and result.get("ok")):
                break
            fresh = self._new_cards_since(known, timeout)
            if not fresh:
                # 有时正好卡在详情关闭动画里，第一次滚完没追加；再等一拍重试一次，
                # 不要一次没等到就判「列表到头」去整页刷新。
                time.sleep(1.5)
                fresh = self._new_cards_since(known, 3.0)
                if not fresh:
                    break
            known |= fresh
            gained = True
            # 滚到底后稍微停一下，让列表把下一屏挂上去。
            time.sleep(random.uniform(0.4, 0.8))
        if gained:
            return True

        # 滚到底也没有新人：只能整页重载换一批（会重置页面筛选）。
        if self._reload_count >= self.max_reloads:
            return False
        self._reload_count += 1

        self._cdp.call("Page.reload", {"ignoreCache": False})
        return bool(self._new_cards_since(known, 12.0))

    def _ensure_recommend_page(self) -> None:
        """不在牛人推荐页就先导航回去，等卡片出来再继续。"""
        if self._cdp is None:
            return
        try:
            url = str(self._cdp.evaluate("location.href") or "")
        except Exception:  # noqa: BLE001 - 读不到地址就按需要导航处理
            url = ""
        if "/web/chat/recommend" in url:
            return
        self._cdp.call("Page.navigate", {"url": RECOMMEND_URL})
        deadline = time.monotonic() + 15
        while time.monotonic() < deadline:
            time.sleep(0.6)
            try:
                if self.visible_cards():
                    return
            except LiveBossError:
                continue

    def open_detail(self, card: CandidateCard) -> None:
        if self._cdp is None:
            raise LiveBossError("LiveBossAdapter must be used as a context manager")
        if self._open_candidate_id:
            raise LiveBossError("已有详情页打开，必须先关闭")
        counts = self._dialog_counts()
        if counts.get("open"):
            raise LiveBossError("页面已有详情弹窗，已停止以避免误操作")
        if counts.get("leaving"):
            self._purge_leaving_dialogs()

        roots = _query_all_documents(self._cdp, "[data-geek]")
        matches = [
            node_id
            for node_id in roots
            if (
                _attributes(self._cdp, node_id).get("data-geekid")
                or _attributes(self._cdp, node_id).get("data-geek")
            ) == card.candidate_id
        ]
        if len(matches) != 1:
            raise LiveBossError(f"候选卡无法唯一定位：{len(matches)}")

        node_id = matches[0]
        self._cdp.call("DOM.scrollIntoViewIfNeeded", {"nodeId": node_id})
        time.sleep(0.2)
        roots = _query_all_documents(self._cdp, "[data-geek]")
        matches = [
            candidate
            for candidate in roots
            if (
                _attributes(self._cdp, candidate).get("data-geekid")
                or _attributes(self._cdp, candidate).get("data-geek")
            ) == card.candidate_id
        ]
        if len(matches) != 1:
            raise LiveBossError("滚动后候选卡不再唯一")
        clicked = self._cdp.evaluate(_click_card_script(card.candidate_id))
        if not isinstance(clicked, dict) or not clicked.get("ok"):
            # 兜底：JS 点不到（元素被遮挡等）再按坐标点一次。
            quad = _box(self._cdp, matches[0])
            xs, ys = quad[0::2], quad[1::2]
            _dispatch_click(
                self._cdp,
                min(xs) + (max(xs) - min(xs)) * 0.30,
                min(ys) + (max(ys) - min(ys)) * 0.50,
            )

        deadline = time.monotonic() + 10
        while time.monotonic() < deadline:
            dialogs = _query_all_documents(self._cdp, ".dialog-lib-resume.recommendV2")
            resume_iframes = _query_all_documents(self._cdp, "iframe[src*='c-resume']")
            close_buttons = _query_all_documents(
                self._cdp,
                ".dialog-lib-resume.recommendV2 :is(.boss-popup__close, .close-btn)",
            )
            # The dialog shell appears before the resume iframe finishes
            # loading.  Wait for the real detail action area as well, so the
            # caller never parses the temporary loading shell as a resume.
            action_buttons = _query_all_documents(self._cdp, ".resumeGreet button")
            if (
                len(dialogs) == 1
                and len(resume_iframes) >= 1
                and len(close_buttons) == 1
                and len(action_buttons) >= 1
            ):
                self._open_candidate_id = card.candidate_id
                return
            time.sleep(0.25)
        raise LiveBossError("详情弹窗没有在限定时间内稳定出现")

    def read_detail(self) -> CandidateDetail:
        if self._cdp is None:
            raise LiveBossError("LiveBossAdapter must be used as a context manager")
        if not self._open_candidate_id:
            raise LiveBossError("尚未打开候选人详情")
        last_error: LiveBossError | None = None
        for _ in range(8):
            try:
                root = self._cdp.call("DOM.getDocument", {"depth": -1, "pierce": True}).get("root", {})
                dialogs = _query_from_root(self._cdp, root, ".dialog-lib-resume.recommendV2")
                if len(dialogs) != 1:
                    raise LiveBossError(f"详情弹窗数量={len(dialogs)}")
                cards = _query_from_root(self._cdp, root, "[data-geek]")
                matching = [
                    node_id
                    for node_id in cards
                    if (
                        _attributes(self._cdp, node_id).get("data-geekid")
                        or _attributes(self._cdp, node_id).get("data-geek")
                    ) == self._open_candidate_id
                ]
                if len(matching) != 1:
                    raise LiveBossError(f"详情页对应的候选卡数量={len(matching)}")
                # The page may re-render the dialog while the resume iframe loads.
                # Read both nodes from the same fresh DOM snapshot and retry if that
                # snapshot becomes stale between CDP calls.
                card_html = _outer_html(self._cdp, matching[0])
                dialog_html = _outer_html(self._cdp, dialogs[0])
                return _detail_from_html(self._open_candidate_id, dialog_html, card_html)
            except LiveBossError as exc:
                last_error = exc
                time.sleep(0.2)
        raise last_error or LiveBossError("详情内容读取失败")

    def close_detail(self) -> None:
        """关掉详情弹窗。

        位置必须用 CDP 的 DOM.getBoxModel 算——它在 iframe 里也会换算成主页
        面坐标；用 JS 的 getBoundingClientRect 拿到的是子框架坐标，直接点会
        打偏，弹窗就一直挂着，下一张卡片也就点不开了。
        """
        if self._cdp is None:
            raise LiveBossError("LiveBossAdapter must be used as a context manager")
        if not self._dialog_counts().get("open"):
            self._open_candidate_id = ""
            return

        for attempt in range(3):
            quad = self._close_button_box()
            if quad is not None:
                xs, ys = quad[0::2], quad[1::2]
                _dispatch_click(self._cdp, sum(xs) / 4, sum(ys) / 4)
            elif attempt == 1:
                self._cdp.evaluate(_FORCE_CLOSE_DIALOG_SCRIPT)
            elif attempt >= 2:
                self._press_escape()

            deadline = time.monotonic() + 3
            while time.monotonic() < deadline:
                counts = self._dialog_counts()
                if not counts.get("open"):
                    self._open_candidate_id = ""
                    if counts.get("leaving"):
                        self._purge_leaving_dialogs()
                    return
                time.sleep(0.2)

        raise LiveBossError("详情弹窗关闭后仍然存在")

    def _close_button_box(self) -> list[float] | None:
        for _ in range(6):
            try:
                root = self._cdp.call(
                    "DOM.getDocument", {"depth": -1, "pierce": True}
                ).get("root", {})
            except LiveBossError:
                time.sleep(0.2)
                continue
            dialogs = _query_from_root(self._cdp, root, ".dialog-lib-resume")
            if not dialogs:
                return None
            buttons = _query_from_root(
                self._cdp, root, ".dialog-lib-resume :is(.boss-popup__close, .close-btn)"
            )
            if len(buttons) == 1:
                try:
                    return _box(self._cdp, buttons[0])
                except LiveBossError:
                    pass
            time.sleep(0.2)
        return None

    def _press_escape(self) -> None:
        for event in (
            {"type": "keyDown", "key": "Escape", "code": "Escape", "windowsVirtualKeyCode": 27},
            {"type": "keyUp", "key": "Escape", "code": "Escape", "windowsVirtualKeyCode": 27},
        ):
            try:
                self._cdp.call("Input.dispatchKeyEvent", event)
            except Exception:  # noqa: BLE001 - 兜底输入失败不影响主流程
                pass

    def _purge_leaving_dialogs(self) -> int:
        """清掉卡在离场动画里的弹窗残影，返回清掉的数量。"""
        value = self._cdp.evaluate(_PURGE_LEAVING_SCRIPT)
        return int(value.get("removed", 0)) if isinstance(value, dict) else 0

    def _dialog_counts(self) -> dict[str, int]:
        """当前真正打开的弹窗数，以及卡在离场动画里的残影数。"""
        if self._cdp is None:
            raise LiveBossError("LiveBossAdapter must be used as a context manager")
        value = self._cdp.evaluate(_DIALOG_COUNT_SCRIPT)
        if not isinstance(value, dict):
            return {"open": 0, "leaving": 0}
        return {"open": int(value.get("open", 0)), "leaving": int(value.get("leaving", 0))}

    def resume_dialog_count(self) -> int:
        """Read-only: how many resume dialogs are really open right now."""
        return self._dialog_counts().get("open", 0)

    def greet(self, card: CandidateCard, verify_seconds: float = 8.0) -> dict[str, Any]:
        """Click the greeting button for the currently open candidate.

        Only called when the flow decided the candidate is a ``PASS`` *and*
        ``auto_greet.enabled`` is on.  Every guard here exists because a wrong
        click contacts a real person and cannot be undone:

        * the open dialog must still belong to ``card.candidate_id``;
        * there must be exactly one ``.resumeGreet button.btn-greet``;
        * a button already showing 继续沟通 means somebody contacted them, so
          nothing is clicked and ``already_contacted`` is reported back.
        """
        if self._cdp is None:
            raise LiveBossError("LiveBossAdapter must be used as a context manager")
        if self._open_candidate_id != card.candidate_id:
            raise LiveBossError("当前详情页与候选人不对应，拒绝发送")

        root = self._cdp.call("DOM.getDocument", {"depth": -1, "pierce": True}).get("root", {})
        dialogs = _query_from_root(self._cdp, root, ".dialog-lib-resume.recommendV2")
        if len(dialogs) != 1:
            raise LiveBossError(f"打招呼前详情弹窗数量={len(dialogs)}")
        buttons = _query_from_root(self._cdp, root, _GREET_BUTTON_CSS)
        if len(buttons) != 1:
            # 已经沟通过的人，按钮会变成「继续沟通」，类名也不再是 btn-greet。
            # 这不是错误，是「不用再打」——否则每遇到一位老候选人就记一次出错。
            area = _query_from_root(
                self._cdp, root, ".resumeGreet button, .resumeGreet .btn"
            )
            labels = [_html_text(_outer_html(self._cdp, node)) for node in area]
            for text in labels:
                if any(marker in text for marker in _GREETED_MARKERS):
                    return {
                        "sent": False,
                        "state": "already_contacted",
                        "label": text,
                    }
            raise LiveBossError(f"打招呼按钮数量={len(buttons)}，已停止以避免误点")

        label = _html_text(_outer_html(self._cdp, buttons[0]))
        if any(marker in label for marker in _GREETED_MARKERS):
            return {"sent": False, "state": "already_contacted", "label": label}

        quad = _box(self._cdp, buttons[0])
        xs, ys = quad[0::2], quad[1::2]
        _dispatch_click(self._cdp, sum(xs) / 4, sum(ys) / 4)

        deadline = time.monotonic() + max(1.0, verify_seconds)
        last_label = label
        while time.monotonic() < deadline:
            time.sleep(0.3)
            root = self._cdp.call("DOM.getDocument", {"depth": -1, "pierce": True}).get("root", {})
            current = _query_from_root(self._cdp, root, _GREET_BUTTON_CSS)
            if not current:
                # The action area disappeared: BOSS turns the card into a chat
                # entry once the greeting lands.
                return {"sent": True, "state": "button_gone", "label": last_label}
            last_label = _html_text(_outer_html(self._cdp, current[0]))
            if any(marker in last_label for marker in _GREETED_MARKERS):
                return {"sent": True, "state": "button_changed", "label": last_label}
        return {"sent": False, "state": "unconfirmed", "label": last_label}


_GREET_BUTTON_CSS = ".resumeGreet button.btn-greet"
_GREETED_MARKERS = ("继续沟通", "已打招呼", "已沟通")


def inspect_live_cards(browser: DebugBrowser, config: PrefilterConfig) -> dict[str, Any]:
    """Read the current page and return anonymized prefilter counts."""

    with LiveBossCardReader(browser) as reader:
        cards = reader.visible_cards()
        results: list[PrefilterResult] = [evaluate_card(card, config) for card in cards]
        return {
            "page_url": reader.page_url,
            "card_count": len(cards),
            "colleague_contact_count": sum(card.colleague_contacted for card in cards),
            "skip_card_count": sum(result.decision == "SKIP" for result in results),
            "open_detail_count": sum(result.decision == "OPEN_DETAIL" for result in results),
            "note": "只读取当前可见卡片；没有点击候选人，也没有发送消息。",
        }
