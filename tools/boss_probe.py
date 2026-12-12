"""在已连接的 BOSS 页面上做只读探查：看页面、执行一小段 JS、截图。

用法（默认连 9222-9250 里第一个开着的 CDP 端口）：
    python tools/boss_probe.py info
    python tools/boss_probe.py eval "document.title"
    python tools/boss_probe.py nav "https://www.zhipin.com/web/chat/index"
    python tools/boss_probe.py shot C:/tmp/a.png

只用于开发时看结构，不发送任何消息。
"""

from __future__ import annotations

import argparse
import base64
import json
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from resume_assistant.browser_session import find_existing_debug_browser  # noqa: E402
from resume_assistant.live_boss import _CdpWebSocket, _page_websocket_url  # noqa: E402


def connect() -> _CdpWebSocket:
    browser = find_existing_debug_browser()
    if browser is None:
        raise SystemExit("没有找到已连接的专用浏览器（CDP 端口 9222-9250 都不通）")
    url, _ = _page_websocket_url(browser)
    return _CdpWebSocket(url, timeout=20.0)


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("action", choices=["info", "eval", "nav", "shot"])
    parser.add_argument("value", nargs="?", default="")
    parser.add_argument("--wait", type=float, default=2.0)
    args = parser.parse_args()

    cdp = connect()
    try:
        if args.action == "info":
            print(json.dumps(cdp.evaluate("({url: location.href, title: document.title})"), ensure_ascii=False))
        elif args.action == "eval":
            print(json.dumps(cdp.evaluate(args.value), ensure_ascii=False, indent=1))
        elif args.action == "nav":
            cdp.call("Page.navigate", {"url": args.value})
            time.sleep(args.wait)
            print(json.dumps(cdp.evaluate("({url: location.href, title: document.title})"), ensure_ascii=False))
        elif args.action == "shot":
            data = cdp.call("Page.captureScreenshot", {"format": "png"})["data"]
            Path(args.value).write_bytes(base64.b64decode(data))
            print("saved", args.value)
    finally:
        cdp.close()


if __name__ == "__main__":
    main()
