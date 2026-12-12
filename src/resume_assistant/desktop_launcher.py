"""桌面式启动：双击图标就把服务跑起来，不弹黑窗口。

这里只做三件事：

- **start**：如果 8770 已经在服务，且代码没更新，直接打开控制台；
  代码比服务新时先问一句「要不要重启」，否则用 ``pythonw`` 把
  ``python -m resume_assistant web`` 作为**独立进程**拉起（脱离父进程，关掉
  启动器也不会把服务带走），等端口真正可访问后再开浏览器；
- **stop**：按 ``data/web.pid`` 找到进程，找不到就按端口反查，然后结束它；
- **出错时**：写 ``data/desktop.log``，并弹一个 Windows 原生错误框——没有
  控制台的时候，静默失败最要命。

所有逻辑只用标准库，3.13 / 3.14 都能跑。
"""

from __future__ import annotations

import ctypes
import json
import os
from pathlib import Path
import subprocess
import sys
import time
import urllib.error
import urllib.request
import webbrowser

ROOT = Path(__file__).resolve().parents[2]
LOG_PATH = ROOT / "data" / "desktop.log"
PID_PATH = ROOT / "data" / "web.pid"

DEFAULT_PORT = 8770
CONSOLE_PATH = "/console"

#: 让子进程完全脱离控制台，也不会因为启动器退出而被带走。
_DETACHED_PROCESS = 0x00000008
_CREATE_NO_WINDOW = 0x08000000
_CREATE_NEW_PROCESS_GROUP = 0x00000200
_CREATE_BREAKAWAY_FROM_JOB = 0x01000000


def console_url(port: int = DEFAULT_PORT) -> str:
    return f"http://127.0.0.1:{port}{CONSOLE_PATH}"


#: 本机地址不能被系统代理劫走，否则启动器会以为服务没起来。
_LOCAL_OPENER = urllib.request.build_opener(urllib.request.ProxyHandler({}))


def _probe(url: str, timeout: float) -> bool:
    try:
        with _LOCAL_OPENER.open(url, timeout=timeout) as response:
            return response.status < 500
    except urllib.error.HTTPError:
        # 有 HTTP 响应就说明服务在跑（旧版本没有 /api/ping，会回 404）。
        return True
    except (urllib.error.URLError, OSError, ValueError):
        return False


def is_serving(port: int = DEFAULT_PORT, timeout: float = 1.5) -> bool:
    """端口上是不是我们自己的服务。

    先问 /api/ping（不碰浏览器，毫秒级）；老版本没有这个接口，退回问首页。
    不能用 /api/state —— 浏览器没开时它要扫 29 个 CDP 端口，一次四秒多。
    """
    base = f"http://127.0.0.1:{port}"
    return _probe(base + "/api/ping", timeout) or _probe(base + "/console", timeout)


def service_info(port: int = DEFAULT_PORT, timeout: float = 1.5) -> dict[str, object]:
    """问 /api/ping 要 pid 和启动时间。老版本没有这两个字段，返回空字典。"""
    try:
        with _LOCAL_OPENER.open(f"http://127.0.0.1:{port}/api/ping", timeout=timeout) as response:
            data = json.loads(response.read().decode("utf-8"))
    except (urllib.error.URLError, OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def newest_code_mtime(root: Path = ROOT) -> float:
    """项目里最新的程序文件时间：用来判断服务是不是在跑旧代码。"""
    newest = 0.0
    for sub in ("src", "web/dist"):
        base = Path(root) / sub
        if not base.exists():
            continue
        for path in base.rglob("*"):
            if path.suffix.lower() not in {".py", ".js", ".html", ".css"}:
                continue
            try:
                newest = max(newest, path.stat().st_mtime)
            except OSError:
                continue
    return newest


def _pid_file_mtime() -> float:
    try:
        return PID_PATH.stat().st_mtime
    except OSError:
        return 0.0


def _ask_restart(started_at: str, stale_minutes: int) -> bool:
    """服务在跑但代码更新过：必须问一句，不能默默复用旧进程。"""
    # MB_YESNO(4) | MB_ICONWARNING(0x30) | MB_SETFOREGROUND(0x10000) | MB_TOPMOST(0x40000)
    flags = 0x4 | 0x30 | 0x10000 | 0x40000
    text = (
        f"服务已经在运行（启动于 {started_at}），但程序文件比它新"
        f"（{stale_minutes} 分钟前更新过）。\n\n"
        "继续用它，新代码不会生效。\n\n"
        "现在重启服务吗？\n"
        "  「是」：结束旧服务并启动新版本（正在跑的一轮会中断）\n"
        "  「否」：只打开控制台，继续用旧版本"
    )
    try:
        return ctypes.windll.user32.MessageBoxW(None, text, "懒人求职 · 需要重启", flags) == 6
    except Exception:  # noqa: BLE001 - 弹不出对话框就当不重启
        return False


def _log_tail(lines: int = 30) -> str:
    try:
        text = LOG_PATH.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return ""
    return "\n".join(text.splitlines()[-lines:])


def _notify(title: str, message: str) -> None:
    try:
        from .desktop_notify import notify

        notify(title, message)
    except Exception:  # noqa: BLE001 - 提醒失败不能影响启动
        pass


def message_box(text: str, title: str = "懒人求职", error: bool = True) -> None:
    """没有控制台时的可见反馈。"""
    flags = 0x10 if error else 0x40  # MB_ICONERROR / MB_ICONINFORMATION
    try:
        ctypes.windll.user32.MessageBoxW(None, text, title, flags)
    except Exception:  # noqa: BLE001
        pass


def _pythonw() -> str:
    """优先用带 pythonw 的解释器，避免出现控制台窗口。"""
    candidate = Path(sys.executable)
    if candidate.name.lower() == "pythonw.exe" and candidate.exists():
        return str(candidate)
    sibling = candidate.with_name("pythonw.exe")
    if sibling.exists():
        return str(sibling)
    return str(candidate)


def start(
    port: int = DEFAULT_PORT,
    *,
    open_browser: bool = True,
    timeout: float = 25.0,
    quiet: bool = False,
) -> bool:
    """确保服务在跑，然后打开控制台。返回是否成功。"""
    if is_serving(port):
        info = service_info(port)
        started = float(info.get("started") or 0) or _pid_file_mtime()
        newest = newest_code_mtime()
        # 代码比服务新 = 正在跑的是旧代码。以前这里直接开浏览器，
        # 看起来「重新启动了」，其实一行新代码都没加载。
        if started and newest > started + 1:
            minutes = max(1, int((newest - started) / 60))
            label = str(info.get("started_at") or time.strftime("%m-%d %H:%M", time.localtime(started)))
            if _ask_restart(label, minutes):
                LOG_PATH.parent.mkdir(parents=True, exist_ok=True)
                with LOG_PATH.open("a", encoding="utf-8") as log:
                    log.write(
                        f"\n--- {time.strftime('%Y-%m-%d %H:%M:%S')} 重启服务（代码比服务新 {minutes} 分钟）---\n"
                    )
                if not stop(port, quiet=True):
                    message_box(
                        "旧服务没能停掉，新版本没有启动。\n\n"
                        "请到任务管理器结束 pythonw.exe 后再试。"
                    )
                    return False
                for _ in range(20):
                    if not is_serving(port, timeout=0.5):
                        break
                    time.sleep(0.3)
            else:
                if open_browser:
                    webbrowser.open(console_url(port))
                return True
        else:
            if open_browser:
                webbrowser.open(console_url(port))
            if not quiet:
                _notify("懒人求职已在运行", "已为你打开控制台")
            return True

    LOG_PATH.parent.mkdir(parents=True, exist_ok=True)
    env = dict(os.environ)
    env["PYTHONPATH"] = str(ROOT / "src")
    env["PYTHONIOENCODING"] = "utf-8"
    log = open(LOG_PATH, "a", encoding="utf-8", buffering=1)
    log.write(f"\n--- {time.strftime('%Y-%m-%d %H:%M:%S')} 启动服务 ---\n")
    try:
        base_flags = _DETACHED_PROCESS | _CREATE_NO_WINDOW | _CREATE_NEW_PROCESS_GROUP
        command = [_pythonw(), "-m", "resume_assistant", "web", "--web-port", str(port)]
        kwargs = dict(
            cwd=str(ROOT),
            env=env,
            stdin=subprocess.DEVNULL,
            stdout=log,
            stderr=log,
            close_fds=True,
        )
        try:
            # 脱离父进程所在的作业对象：某些启动方式（脚本、任务计划）会把子进程
            # 一起放在一个作业里，作业一关服务就被连带杀掉。作业不允许时再退回。
            subprocess.Popen(command, creationflags=base_flags | _CREATE_BREAKAWAY_FROM_JOB, **kwargs)
        except OSError:
            subprocess.Popen(command, creationflags=base_flags, **kwargs)
    except OSError as exc:
        log.write(f"启动失败：{type(exc).__name__}: {exc}\n")
        log.close()
        message_box(f"服务没能启动。\n\n{exc}\n\n日志：{LOG_PATH}")
        return False
    finally:
        try:
            log.close()
        except OSError:
            pass

    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if is_serving(port, timeout=0.8):
            if open_browser:
                webbrowser.open(console_url(port))
            if not quiet:
                _notify("懒人求职已启动", "控制台已在浏览器里打开")
            return True
        time.sleep(0.4)

    tail = _log_tail()
    message_box(
        "服务启动超时（25 秒内端口没有响应）。\n\n"
        f"最近日志：\n{tail or '（没有日志）'}\n\n"
        f"完整日志：{LOG_PATH}"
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
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            creationflags=_CREATE_NO_WINDOW,
            timeout=10,
        ).stdout
    except (OSError, subprocess.SubprocessError):
        return False
    return str(pid) in (out or "")


def _pid_by_port(port: int) -> int | None:
    try:
        out = subprocess.run(
            ["netstat", "-ano", "-p", "tcp"],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            creationflags=_CREATE_NO_WINDOW,
            timeout=10,
        ).stdout
    except (OSError, subprocess.SubprocessError):
        return None
    for line in (out or "").splitlines():
        parts = line.split()
        if len(parts) >= 5 and parts[1].endswith(f":{port}") and parts[3] == "LISTENING":
            if parts[4].isdigit():
                return int(parts[4])
    return None


def stop(port: int = DEFAULT_PORT, *, quiet: bool = False) -> bool:
    """结束服务进程。返回是否真的停掉了。"""
    pid = _read_pid()
    if pid is None or not _pid_alive(pid):
        pid = _pid_by_port(port)
    if pid is None:
        try:
            PID_PATH.unlink()
        except OSError:
            pass
        if not quiet:
            message_box("服务当前没有在运行。", "懒人求职", error=False)
        return False

    try:
        subprocess.run(
            ["taskkill", "/PID", str(pid), "/F"],
            capture_output=True,
            creationflags=_CREATE_NO_WINDOW,
            timeout=15,
        )
    except (OSError, subprocess.SubprocessError):
        pass

    for _ in range(20):
        if not is_serving(port, timeout=0.5):
            try:
                PID_PATH.unlink()
            except OSError:
                pass
            if not quiet:
                _notify("懒人求职已停止", "服务进程已经结束")
            return True
        time.sleep(0.3)

    if not quiet:
        message_box(f"没能停掉进程 {pid}。可以在任务管理器里结束它。", "懒人求职")
    return False


def status(port: int = DEFAULT_PORT) -> dict[str, object]:
    return {
        "serving": is_serving(port),
        "port": port,
        "pid": _read_pid(),
        "url": console_url(port),
        "log": str(LOG_PATH),
    }
