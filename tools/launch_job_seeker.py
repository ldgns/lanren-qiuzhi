#!/usr/bin/env python
"""起一个**应聘专用**的 Edge：独立 profile、独立调试端口，和招聘端完全隔开。

为什么分开：BOSS 招聘端和求职端是同一个域名，同一个 profile 里
两个账号的登录态会互相顶掉。分 profile 之后各登各的，互不影响。

用法：
    python tools/launch_job_seeker.py          # 起浏览器（已在跑就只报告状态）
    python tools/launch_job_seeker.py --status # 只查状态
    python tools/launch_job_seeker.py --stop   # 关掉这个专用实例

起来之后：
    1. 在弹出的窗口里扫码登录 BOSS（求职者身份）
    2. python tools/job_seeker.py tabs     确认页面能被看到
    3. python tools/job_seeker.py probe    看页面结构
"""

from __future__ import annotations

import argparse
import json
import subprocess
import sys
import time
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from resume_assistant.browser_session import find_edge_executable, launch_edge  # noqa: E402

PORT = 9238
PROFILE = ROOT / "data" / "edge-job-seeker"
START_URL = "https://www.zhipin.com/web/geek/job"
_OPENER = urllib.request.build_opener(urllib.request.ProxyHandler({}))


def running() -> bool:
    try:
        with _OPENER.open(f"http://127.0.0.1:{PORT}/json/version", timeout=1.5) as resp:
            json.load(resp)
        return True
    except (OSError, ValueError):
        return False


#: DETACHED_PROCESS | CREATE_NEW_PROCESS_GROUP：浏览器必须脱离启动它的进程，
#: 否则脚本一退出，Edge 会被一起带走，端口随即消失。
_DETACHED = 0x00000008 | 0x00000200


def _spawn(args, **kwargs):
    return subprocess.Popen(args, creationflags=_DETACHED, close_fds=True, **kwargs)


def pages() -> list[dict]:
    try:
        with _OPENER.open(f"http://127.0.0.1:{PORT}/json/list", timeout=3) as resp:
            return json.load(resp)
    except (OSError, ValueError):
        return []


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--status", action="store_true")
    ap.add_argument("--stop", action="store_true")
    #: 首次打开落在哪一页。控制台「打开应聘页」只选了前程/猎聘时传进来，
    #: 免得先冒出个 BOSS 首页，用户以为选错了。
    ap.add_argument("--url", default="", help="首次打开的地址，默认 BOSS 求职页")
    args = ap.parse_args()
    start_url = (args.url or "").strip() or START_URL

    if args.status:
        if not running():
            print(f"应聘专用浏览器未运行（端口 {PORT}）")
            return 0
        for p in pages():
            if p.get("type") == "page":
                print(f"{p.get('title', '')[:30]:<30} {p.get('url', '')[:70]}")
        return 0

    if args.stop:
        if not running():
            print("本来就没在跑")
            return 0
        # 只关这个 profile 的进程，不碰招聘端那个实例。
        script = (
            "Get-CimInstance Win32_Process -Filter \"Name='msedge.exe'\" | "
            f"Where-Object {{ $_.CommandLine -like '*{PROFILE.name}*' }} | "
            "ForEach-Object { Stop-Process -Id $_.ProcessId -Force }"
        )
        subprocess.run(["powershell", "-NoProfile", "-Command", script], check=False)
        time.sleep(1.5)
        print("已尝试关闭应聘专用浏览器" if not running() else "没能关掉，请手动关闭")
        return 0

    if running():
        print(f"已经在跑（端口 {PORT}），直接复用。")
        for p in pages():
            if p.get("type") == "page":
                print(f"  {p.get('url', '')[:80]}")
        return 0

    edge = find_edge_executable()
    if not edge:
        print("没找到 Edge，可在 config 里指定 edge_path")
        return 1

    PROFILE.mkdir(parents=True, exist_ok=True)
    launch_edge(edge, PORT, PROFILE, start_url=start_url, start=_spawn)
    for _ in range(40):
        time.sleep(0.25)
        if running():
            print(f"已启动：端口 {PORT}   profile {PROFILE}")
            print(f"打开的是 {start_url}")
            print("下一步：在这个窗口里扫码登录（求职者身份），然后跑 job_seeker.py tabs")
            return 0
    print("浏览器起来了但调试端口没响应，可能被安全软件拦了")
    return 1


if __name__ == "__main__":
    sys.exit(main())
