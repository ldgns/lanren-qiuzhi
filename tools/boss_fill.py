"""开发用：在当前打开的会话里填话术（默认不发送）。

    python tools/boss_fill.py            # 只填，截图后自己看
    python tools/boss_fill.py --send     # 填完立刻发送并验证
    python tools/boss_fill.py --clear    # 清空输入框
"""

from __future__ import annotations

import json
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from resume_assistant.browser_session import find_existing_debug_browser  # noqa: E402
from resume_assistant.live_boss import _CdpWebSocket, _page_websocket_url  # noqa: E402

EDITOR = "document.querySelector('#boss-chat-editor-input[contenteditable=\"true\"], #boss-chat-global-input[contenteditable=\"true\"]')"

CLEAR_JS = "(() => { const e = " + EDITOR + "; if (!e) return {ok:false, reason:'editor_not_found'}; e.focus(); document.execCommand('selectAll'); document.execCommand('delete'); return {ok:true, left: (e.innerText||'').trim()}; })()"

FILL_JS = "(() => { const e = " + EDITOR + "; if (!e) return {ok:false, reason:'editor_not_found'}; if ((e.innerText||'').trim()) return {ok:false, reason:'editor_not_empty'}; e.focus(); const ok = document.execCommand('insertText', false, MESSAGE); if (!ok) { e.textContent = MESSAGE; e.dispatchEvent(new Event('input', {bubbles:true})); } const got = (e.innerText||''); return {ok:true, match: got.trim() === MESSAGE.trim(), length: got.length, html: e.innerHTML.slice(0,80)}; })()"

SEND_JS = "(() => { const box = document.querySelector('.conversation-editor'); if (!box) return {ok:false, reason:'editor_box_missing'}; const btns = [...box.querySelectorAll('.submit-content > .submit, .submit')].filter(n => n.getClientRects().length); if (btns.length !== 1) return {ok:false, reason:'send_not_unique', count: btns.length}; btns[0].click(); return {ok:true}; })()"

VERIFY_JS = "(() => { const e = " + EDITOR + "; const typed = e ? (e.innerText||'').trim() : ''; return {ok:true, cleared: !typed, typed: typed.slice(0,30)}; })()"


def main() -> None:
    send = "--send" in sys.argv
    clear = "--clear" in sys.argv
    config = json.loads((ROOT / "config" / "wechat_followup.json").read_text(encoding="utf-8"))
    message = config["messages"][0]

    browser = find_existing_debug_browser()
    url, _ = _page_websocket_url(browser)
    cdp = _CdpWebSocket(url, timeout=20)
    try:
        if clear:
            print("clear", json.dumps(cdp.evaluate(CLEAR_JS), ensure_ascii=False))
            return
        print("fill ", json.dumps(cdp.evaluate(FILL_JS.replace("MESSAGE", json.dumps(message, ensure_ascii=False))), ensure_ascii=False))
        if not send:
            return
        time.sleep(0.5)
        print("send ", json.dumps(cdp.evaluate(SEND_JS), ensure_ascii=False))
        for _ in range(10):
            time.sleep(0.6)
            state = cdp.evaluate(VERIFY_JS)
            if isinstance(state, dict) and state.get("cleared"):
                print("verify", json.dumps(state, ensure_ascii=False))
                return
        print("verify", "not_confirmed")
    finally:
        cdp.close()


if __name__ == "__main__":
    main()
