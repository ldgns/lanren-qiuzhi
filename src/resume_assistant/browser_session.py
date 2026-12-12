from __future__ import annotations

import json
import os
import re
from dataclasses import dataclass
from pathlib import Path
import socket
import subprocess
import time
import urllib.request
from typing import Any, Callable


START_URL = "https://www.zhipin.com/"


#: 访问 127.0.0.1 时绝不能走系统代理：环境里一旦有 HTTP_PROXY，
#: urllib 会拿它去请求本机端口，探活失败，页面就会误报「浏览器掉线」。
_LOCAL_OPENER = urllib.request.build_opener(urllib.request.ProxyHandler({}))


def local_urlopen(url: str, timeout: float = 3.0):
    """只用于本机地址：强制直连，忽略 HTTP_PROXY / HTTPS_PROXY。"""
    return _LOCAL_OPENER.open(url, timeout=timeout)


class BrowserSessionError(RuntimeError):
    """Raised when the dedicated browser session cannot be prepared."""


@dataclass(frozen=True)
class DebugBrowser:
    host: str
    port: int

    @property
    def endpoint(self) -> str:
        return f"http://{self.host}:{self.port}"


#: 环境变量缺失时的默认位置：计划任务 / 精简环境里 ProgramFiles 可能没有。
_FALLBACK_ENV = {
    "ProgramFiles": r"C://Program Files",
    "ProgramFiles(x86)": r"C://Program Files (x86)",
}


def expand_path(value: str | Path) -> str:
    """展开 ``%VAR%``；变量不存在时用 Windows 默认位置兜底。

    之前直接用 ``os.path.expandvars``：进程环境里没有 ``ProgramFiles(x86)``
    时它会原样留下 ``%ProgramFiles(x86)%``，于是「找不到 Edge」。
    """
    text = str(value)
    for key, fallback in _FALLBACK_ENV.items():
        token = f"%{key}%"
        if token.lower() in text.lower():
            replacement = os.environ.get(key) or fallback
            text = re.sub(re.escape(token), lambda _m, r=replacement: r, text, flags=re.IGNORECASE)
    if "%localappdata%" in text.lower():
        local = os.environ.get("LOCALAPPDATA") or str(Path.home() / "AppData" / "Local")
        text = re.sub(re.escape("%LOCALAPPDATA%"), lambda _m, r=local: r, text, flags=re.IGNORECASE)
    return os.path.expandvars(text)


def find_edge_executable() -> str:
    roots = [
        os.environ.get("ProgramFiles(x86)"),
        os.environ.get("ProgramFiles"),
        os.environ.get("LOCALAPPDATA"),
        r"C://Program Files (x86)",
        r"C://Program Files",
        str(Path.home() / "AppData" / "Local"),
    ]
    for root in roots:
        if not root:
            continue
        candidate = Path(root) / "Microsoft" / "Edge" / "Application" / "msedge.exe"
        if candidate.is_file():
            return str(candidate)
    raise BrowserSessionError("Microsoft Edge executable was not found")


def find_existing_debug_browser(
    host: str = "127.0.0.1",
    ports: range = range(9222, 9251),
    timeout: float = 0.15,
) -> DebugBrowser | None:
    """Find an Edge/Chromium process that already exposes local CDP."""
    for port in ports:
        try:
            with socket.create_connection((host, port), timeout=timeout):
                with local_urlopen(f"http://{host}:{port}/json/version", timeout=timeout) as response:
                    if response.status == 200:
                        return DebugBrowser(host, port)
        except (OSError, ValueError, urllib.error.URLError):
            continue
    return None


def launch_edge(
    edge_path: str,
    port: int,
    profile_dir: str | Path,
    start_url: str = START_URL,
    start: Callable[..., Any] = subprocess.Popen,
) -> Any:
    """Start a dedicated Edge data directory with a local CDP endpoint."""
    profile_path = Path(expand_path(profile_dir)).resolve()
    profile_path.mkdir(parents=True, exist_ok=True)
    return start(
        [
            edge_path,
            f"--remote-debugging-port={port}",
            # 不显式指定时，新版 Edge 可能只绑 [::1]，而所有探测都走 127.0.0.1，
            # 结果就是「浏览器明明开着却连不上」，然后反复启动新窗口。
            "--remote-debugging-address=127.0.0.1",
            f"--user-data-dir={profile_path}",
            "--remote-allow-origins=*",
            # 招聘站都在国内。系统代理（Clash 之类）开着时，Edge 默认跟着走，
            # 猎聘/BOSS 会看到境外 IP，直接判「账号异常访问」并要求短信验证。
            # 这个 profile 专供自动化，固定直连，不受系统代理和梯子影响。
            "--no-proxy-server",
            "--no-first-run",
            start_url,
        ],
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )


def port_in_use(host: str = "127.0.0.1", port: int = 0, timeout: float = 0.3) -> bool:
    """端口上有没有程序在听。

    要连 IPv6 一起看：新版 Edge 有时只绑 ``[::1]``，只测 127.0.0.1 会漏判，
    结果就是「端口其实被占了，却以为空着」，然后反复启动浏览器开新窗口。
    """
    targets = [host]
    if host in ("127.0.0.1", "localhost"):
        targets.append("::1")
    for target in targets:
        try:
            with socket.create_connection((target, port), timeout=timeout):
                return True
        except (OSError, ValueError):
            continue
    return False


def wait_for_cdp(host: str, port: int, timeout: float = 15.0) -> DebugBrowser:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        browser = find_existing_debug_browser(host, range(port, port + 1), timeout=0.25)
        if browser:
            return browser
        time.sleep(0.1)
    raise BrowserSessionError(f"CDP did not become ready on {host}:{port}")


#: 配置文件缺失时用的默认值：新机器上第一次打开不能因为少个文件就 500。
_DEFAULT_CONFIG: dict[str, Any] = {
    "start_url": "https://www.zhipin.com/",
    "browser": {
        "host": "127.0.0.1",
        # 只扫自己这一小段：9222-9250 是和同类工具（会扫全段的）最容易撞车的区间。
        "port_scan_start": 9259,
        "port_scan_end": 9265,
        "launch_port": 9260,
        "persistent_profile": "%LOCALAPPDATA%\\ResumeAssistant\\EdgeProfile",
    },
}


def load_config(path: str | Path) -> dict[str, Any]:
    config_path = Path(path)
    try:
        return json.loads(config_path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return dict(_DEFAULT_CONFIG)


def prepare_session(config: dict[str, Any]) -> tuple[DebugBrowser, str]:
    browser_config = config["browser"]
    host = str(browser_config.get("host", "127.0.0.1"))
    scan_start = int(browser_config.get("port_scan_start", 9222))
    scan_end = int(browser_config.get("port_scan_end", 9250))
    existing = find_existing_debug_browser(host, range(scan_start, scan_end + 1))
    if existing:
        return existing, "reused"

    edge_path = browser_config.get("edge_path") or find_edge_executable()
    port = int(browser_config.get("launch_port", 9260))

    # 端口被占、但探不到 CDP：几乎都是别的工具（同类脚本）占了同一个端口。
    # 这时候再启动一次 Edge，Chromium 只会往那个已有实例塞一个新窗口，
    # 表现就是「点一次多一个窗口」，而且永远连不上。直接报错，别开。
    if port_in_use(host, port):
        raise BrowserSessionError(
            f"调试端口 {port} 被其他程序占用（能连上但不是本工具的浏览器）。"
            "请先关闭占用它的程序，或把 config.json 里的 launch_port 改成别的端口。"
        )

    launch_edge(
        edge_path,
        port,
        str(browser_config.get("persistent_profile", "%LOCALAPPDATA%\\ResumeAssistant\\EdgeProfile")),
        str(config.get("start_url", START_URL)),
    )
    return wait_for_cdp(host, port), "launched"
