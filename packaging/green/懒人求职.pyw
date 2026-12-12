"""双击启动，不弹黑窗口：用包里自带的 pythonw 起服务，再打开控制台。

- 有 .pyw 关联的机器（装过 Python）双击就是纯后台，任务栏不会有黑窗口；
- 没关联时双击会弹「选择应用」，那就改用同目录的 `懒人求职.cmd`。

服务已经在跑、但代码比那个进程新的时候（更新过包、或改过程序），先停掉再起一个。
不然会出现很坑的现象：页面是新的（HTML/JS 每次请求都读盘），点下去执行的是旧进程。
"""

from __future__ import annotations

import ctypes
import json
import os
import socket
import subprocess
import sys
import time
import urllib.request
import webbrowser
from pathlib import Path

PORT = int(os.environ.get("RESUME_ASSISTANT_PORT") or 8770)
ROOT = Path(__file__).resolve().parent
PYTHONW = ROOT / "python" / "pythonw.exe"
CONSOLE_URL = f"http://127.0.0.1:{PORT}/console"
_OPENER = urllib.request.build_opener(urllib.request.ProxyHandler({}))
_CREATE_NO_WINDOW = 0x08000000


def _message(text: str) -> None:
    try:
        # MB_ICONERROR(0x10) | MB_SETFOREGROUND(0x10000) | MB_TOPMOST(0x40000)
        ctypes.windll.user32.MessageBoxW(None, text, "懒人求职", 0x10 | 0x10000 | 0x40000)
    except Exception:  # noqa: BLE001
        pass


def _serving(timeout: float = 0.5) -> bool:
    with socket.socket() as sock:
        sock.settimeout(timeout)
        return sock.connect_ex(("127.0.0.1", PORT)) == 0


def _ping() -> dict:
    try:
        with _OPENER.open(f"http://127.0.0.1:{PORT}/api/ping", timeout=2) as resp:
            return json.load(resp)
    except Exception:  # noqa: BLE001 - 老服务没有 /api/ping 就当读不到
        return {}


def _code_mtime() -> float:
    """src/ 和 prompts/ 里最新的修改时间，用来判断进程是不是比代码旧。"""
    newest = 0.0
    for folder in ("src", "prompts"):
        for path in (ROOT / folder).rglob("*"):
            if path.is_file():
                try:
                    newest = max(newest, path.stat().st_mtime)
                except OSError:
                    continue
    return newest


def _stop(pid: int) -> None:
    subprocess.run(
        ["taskkill", "/PID", str(pid), "/F"],
        capture_output=True,
        creationflags=_CREATE_NO_WINDOW,
    )
    deadline = time.monotonic() + 10
    while time.monotonic() < deadline:
        if not _serving():
            return
        time.sleep(0.3)


def _start() -> bool:
    subprocess.Popen(
        [str(PYTHONW), "-m", "resume_assistant", "web", "--web-port", str(PORT)],
        cwd=str(ROOT),
        close_fds=True,
    )
    deadline = time.monotonic() + 30
    while time.monotonic() < deadline:
        if _serving():
            return True
        time.sleep(0.3)
    return False


def main() -> int:
    if not PYTHONW.exists():
        _message("缺少 python\\pythonw.exe，压缩包可能没解压完整。\n\n改用同目录的「懒人求职.cmd」试试。")
        return 1

    if _serving():
        state = _ping()
        started = float(state.get("started") or 0)
        pid = int(state.get("pid") or 0)
        # 代码比进程新 = 装的是旧版本，重启一次，别让人对着旧逻辑反复试。
        if pid and started and _code_mtime() > started + 1:
            _stop(pid)
            if not _start():
                _message("旧服务停掉了，但新服务没起来。\n\n再双击一次这个文件；还不行就用「懒人求职.cmd」看报错。")
                return 1
        webbrowser.open(CONSOLE_URL)
        return 0

    if not _start():
        _message("启动超时：30 秒内服务没有就绪。\n\n改用「懒人求职.cmd」能看到具体报错。")
        return 1
    webbrowser.open(CONSOLE_URL)
    return 0


if __name__ == "__main__":
    sys.exit(main())
