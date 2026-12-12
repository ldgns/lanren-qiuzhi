"""打包成 exe 的启动器共用的逻辑（不依赖项目包，冻结后也能跑）。"""

from __future__ import annotations

import ctypes
import os
from pathlib import Path
import shutil
import subprocess
import sys
import time
import urllib.error
import urllib.request
import webbrowser

def _project_root() -> Path:
    """项目目录跟着程序走，不能写死某一台机器的绝对路径。

    - 打包成 exe：就是 exe 所在目录（对方放桌面也能跑）；
    - 源码运行：tools 的上一层。
    """
    if getattr(sys, "frozen", False):
        return Path(sys.executable).resolve().parent
    return Path(__file__).resolve().parents[1]


ROOT = Path(os.environ.get("RESUME_ASSISTANT_ROOT") or _project_root()).resolve()
PORT = 8770
CONSOLE_URL = f"http://127.0.0.1:{PORT}/console"
LOG_PATH = ROOT / "data" / "desktop.log"
PID_PATH = ROOT / "data" / "web.pid"

DETACHED_PROCESS = 0x00000008
CREATE_NO_WINDOW = 0x08000000
CREATE_NEW_PROCESS_GROUP = 0x00000200
CREATE_BREAKAWAY_FROM_JOB = 0x01000000


def message_box(text: str, title: str = "懒人求职", error: bool = True) -> None:
    flags = 0x10 if error else 0x40
    try:
        ctypes.windll.user32.MessageBoxW(None, text, title, flags)
    except Exception:  # noqa: BLE001
        pass


def _probe(url: str, timeout: float) -> bool:
    try:
        with urllib.request.urlopen(url, timeout=timeout) as response:
            return response.status < 500
    except urllib.error.HTTPError:
        # 有 HTTP 响应就说明服务在跑（旧版本没有 /api/ping，会回 404）。
        return True
    except (urllib.error.URLError, OSError, ValueError):
        return False


def is_serving(timeout: float = 1.5) -> bool:
    """先问毫秒级的 /api/ping，老版本退回问首页，避免卡在 /api/state 的端口扫描上。"""
    base = f"http://127.0.0.1:{PORT}"
    return _probe(base + "/api/ping", timeout) or _probe(base + "/console", timeout)


def find_pythonw() -> str | None:
    """找一个能用的 pythonw.exe。冻结成 exe 后 sys.executable 就是自己，不能用。"""
    override = os.environ.get("RESUME_ASSISTANT_PYTHONW")
    if override and Path(override).exists():
        return override

    local = os.environ.get("LOCALAPPDATA", "")
    if local:
        for version in ("Python314", "Python313", "Python312", "Python311", "Python310"):
            candidate = Path(local) / "Programs" / "Python" / version / "pythonw.exe"
            if candidate.exists():
                return str(candidate)

    for base in filter(None, (os.environ.get("ProgramFiles"), os.environ.get("ProgramFiles(x86)"))):
        for version in ("Python314", "Python313", "Python312", "Python311", "Python310"):
            candidate = Path(base) / "Python" / version / "pythonw.exe"
            if candidate.exists():
                return str(candidate)

    found = shutil.which("pythonw")
    return found


def tail_log(lines: int = 25) -> str:
    try:
        text = LOG_PATH.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return ""
    return "\n".join(text.splitlines()[-lines:])


def start(timeout: float = 25.0) -> bool:
    if is_serving():
        webbrowser.open(CONSOLE_URL)
        return True

    pythonw = find_pythonw()
    if not pythonw:
        message_box(
            "没有找到 pythonw.exe，无法启动。\n\n"
            "请确认已安装 Python（安装时勾选 Add to PATH），\n"
            "或设置环境变量 RESUME_ASSISTANT_PYTHONW 指向 pythonw.exe。"
        )
        return False

    LOG_PATH.parent.mkdir(parents=True, exist_ok=True)
    env = dict(os.environ)
    env["PYTHONPATH"] = str(ROOT / "src")
    env["PYTHONIOENCODING"] = "utf-8"

    try:
        log = open(LOG_PATH, "a", encoding="utf-8", buffering=1)
        log.write(f"\n--- {time.strftime('%Y-%m-%d %H:%M:%S')} 由桌面图标启动 ---\n")
        base_flags = DETACHED_PROCESS | CREATE_NO_WINDOW | CREATE_NEW_PROCESS_GROUP
        command = [pythonw, "-m", "resume_assistant", "web", "--web-port", str(PORT)]
        kwargs = dict(
            cwd=str(ROOT),
            env=env,
            stdin=subprocess.DEVNULL,
            stdout=log,
            stderr=log,
            close_fds=True,
        )
        try:
            subprocess.Popen(command, creationflags=base_flags | CREATE_BREAKAWAY_FROM_JOB, **kwargs)
        except OSError:
            subprocess.Popen(command, creationflags=base_flags, **kwargs)
        log.close()
    except OSError as exc:
        message_box(f"启动失败：{exc}\n\n日志：{LOG_PATH}")
        return False

    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if is_serving(timeout=0.8):
            webbrowser.open(CONSOLE_URL)
            return True
        time.sleep(0.4)

    message_box(
        "启动超时：25 秒内服务端口没有响应。\n\n"
        f"最近日志：\n{tail_log() or '（没有日志）'}\n\n完整日志：{LOG_PATH}"
    )
    return False


def _read_pid() -> int | None:
    try:
        value = PID_PATH.read_text(encoding="utf-8").strip()
        return int(value) if value.isdigit() else None
    except (OSError, ValueError):
        return None


def _pid_alive(pid: int) -> bool:
    try:
        out = subprocess.run(
            ["tasklist", "/FI", f"PID eq {pid}", "/NH"],
            capture_output=True, text=True, encoding="utf-8", errors="replace",
            creationflags=CREATE_NO_WINDOW, timeout=10,
        ).stdout
    except (OSError, subprocess.SubprocessError):
        return False
    return str(pid) in (out or "")


def _pid_by_port() -> int | None:
    try:
        out = subprocess.run(
            ["netstat", "-ano", "-p", "tcp"],
            capture_output=True, text=True, encoding="utf-8", errors="replace",
            creationflags=CREATE_NO_WINDOW, timeout=10,
        ).stdout
    except (OSError, subprocess.SubprocessError):
        return None
    for line in (out or "").splitlines():
        parts = line.split()
        if len(parts) >= 5 and parts[1].endswith(f":{PORT}") and parts[3] == "LISTENING":
            if parts[4].isdigit():
                return int(parts[4])
    return None


def stop() -> bool:
    pid = _read_pid()
    if pid is None or not _pid_alive(pid):
        pid = _pid_by_port()
    if pid is None:
        try:
            PID_PATH.unlink()
        except OSError:
            pass
        message_box("服务当前没有在运行。", "懒人求职", error=False)
        return False

    try:
        subprocess.run(
            ["taskkill", "/PID", str(pid), "/F"],
            capture_output=True, creationflags=CREATE_NO_WINDOW, timeout=15,
        )
    except (OSError, subprocess.SubprocessError):
        pass

    for _ in range(20):
        if not is_serving(timeout=0.5):
            try:
                PID_PATH.unlink()
            except OSError:
                pass
            # 成功不弹窗：点一下图标就消失，才像正常软件；失败才需要提示。
            return True
        time.sleep(0.3)

    message_box(f"没能停掉进程 {pid}，可以在任务管理器里结束它。")
    return False
