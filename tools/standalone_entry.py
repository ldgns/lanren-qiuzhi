"""独立版入口：打包后双击就能跑，不依赖系统里装的 Python。

和源码版（launcher.pyw）的区别：

- 不再去调 ``pythonw -m resume_assistant``，服务直接跑在自己这个进程里；
- 首次运行时把打包进去的 ``web/ config/ assets/`` 铺到 exe 旁边，
  之后所有路径都按「exe 所在目录」算，换台机器、放桌面都能用。
"""

from __future__ import annotations

import os
from pathlib import Path
import shutil
import sys
import threading
import time
import webbrowser

DEFAULT_PORT = 8770


def app_dir() -> Path:
    """exe 所在目录（源码运行时是项目根）。"""
    if getattr(sys, "frozen", False):
        return Path(sys.executable).resolve().parent
    return Path(__file__).resolve().parents[1]


def bundle_dir() -> Path:
    """打包后资源被解到 _MEIPASS，源码运行时就是项目根。"""
    return Path(getattr(sys, "_MEIPASS", app_dir()))


def seed_files() -> None:
    """把只读资源铺到 exe 旁边；已存在就跳过，不覆盖用户改过的配置。"""
    target = app_dir()
    # 根目录那份浏览器配置也铺一份，第一次打开就有完整默认值。
    root_config = bundle_dir() / "config.json"
    if root_config.exists() and not (target / "config.json").exists():
        try:
            shutil.copy2(root_config, target / "config.json")
        except OSError:
            pass

    for name in ("web", "config", "assets", "prompts"):
        source = bundle_dir() / name
        if not source.exists():
            continue
        destination = target / name
        if destination.exists():
            continue
        try:
            shutil.copytree(source, destination)
        except OSError:
            pass
    (target / "data").mkdir(parents=True, exist_ok=True)


def _serving(port: int) -> bool:
    try:
        import urllib.request

        opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
        with opener.open(f"http://127.0.0.1:{port}/api/ping", timeout=1.5) as response:
            return response.status < 500
    except Exception:  # noqa: BLE001 - 没人应答就是没在跑
        return False


def _message(text: str, title: str = "懒人求职") -> None:
    """没有控制台：唯一能让人看见的提示方式。"""
    try:
        import ctypes

        # MB_ICONINFORMATION(0x40) | MB_SETFOREGROUND(0x10000) | MB_TOPMOST(0x40000)
        ctypes.windll.user32.MessageBoxW(None, text, title, 0x40 | 0x10000 | 0x40000)
    except Exception:  # noqa: BLE001
        pass


def main() -> None:
    seed_files()
    root = app_dir()

    # 让 web_bridge 认这个目录：配置、日志、静态页面都在 exe 旁边。
    sys.path.insert(0, str(bundle_dir() / "src"))
    from resume_assistant import web_bridge

    web_bridge.ROOT = root
    # STATIC_DIR 是导入时算好的常量，不跟着 ROOT 走，这里一起改掉，
    # 否则 /console 会去 _MEIPASS 里找页面（打包后那是一次性临时目录）。
    web_bridge.STATIC_DIR = root / "web" / "dist"

    port = int(os.environ.get("RESUME_ASSISTANT_PORT", str(DEFAULT_PORT)))
    url = f"http://127.0.0.1:{port}/console"

    # 等端口起来再开浏览器，否则会看到「无法访问」。
    def open_later() -> None:
        for _ in range(40):
            time.sleep(0.25)
            try:
                import urllib.request

                opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
                with opener.open(f"http://127.0.0.1:{port}/api/ping", timeout=1):
                    break
            except Exception:  # noqa: BLE001 - 还没起来就再等
                continue
        webbrowser.open(url)

    # 已经有一个服务在跑：不能静默再起一个（端口会冲突，而且用户会以为
    # 自己「重新启动了」，其实还是旧进程）。说清楚，再把控制台打开。
    if _serving(port):
        _message(
            f"懒人求职已经在运行（端口 {port}）。\n\n"
            "这次没有启动新的进程。\n"
            "如果刚刚更新过程序，请先退出旧服务（任务管理器结束 pythonw.exe），再打开这个程序。"
        )
        if not os.environ.get("RESUME_ASSISTANT_NO_BROWSER"):
            webbrowser.open(url)
        return

    if not os.environ.get("RESUME_ASSISTANT_NO_BROWSER"):
        threading.Thread(target=open_later, daemon=True).start()
    web_bridge.serve(port)


if __name__ == "__main__":
    main()
