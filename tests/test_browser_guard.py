"""浏览器启动守卫的测试。

背景：同类工具（BOSS 招聘自动化 3.8）也会扫 9222-9250 起 Edge。两边撞到同一个端口时，
旧代码会「以为没有浏览器 → 再启动一次」，Chromium 只能往已有实例塞一个新窗口，
表现就是点一下多一个窗口、而且永远连不上。这两条规则必须钉死。
"""

from __future__ import annotations

import pytest

from resume_assistant import browser_session as bs


def _config(port: int = 9260) -> dict:
    return {
        "start_url": "https://www.zhipin.com/",
        "browser": {
            "host": "127.0.0.1",
            "port_scan_start": 9259,
            "port_scan_end": 9265,
            "launch_port": port,
            "persistent_profile": "test-profile",
        },
    }


def test_refuses_to_launch_when_port_is_taken(monkeypatch):
    launched = []
    monkeypatch.setattr(bs, "find_existing_debug_browser", lambda *a, **k: None)
    monkeypatch.setattr(bs, "port_in_use", lambda *a, **k: True)
    monkeypatch.setattr(bs, "find_edge_executable", lambda: "msedge.exe")
    monkeypatch.setattr(bs, "launch_edge", lambda *a, **k: launched.append(a))

    with pytest.raises(bs.BrowserSessionError) as excinfo:
        bs.prepare_session(_config())

    # 关键：不许启动浏览器，否则每点一次就多一个窗口
    assert launched == []
    assert "被其他程序占用" in str(excinfo.value)


def test_launches_when_port_is_free(monkeypatch):
    launched = []
    monkeypatch.setattr(bs, "find_existing_debug_browser", lambda *a, **k: None)
    monkeypatch.setattr(bs, "port_in_use", lambda *a, **k: False)
    monkeypatch.setattr(bs, "find_edge_executable", lambda: "msedge.exe")
    monkeypatch.setattr(bs, "launch_edge", lambda *a, **k: launched.append(a))
    monkeypatch.setattr(bs, "wait_for_cdp", lambda host, port, timeout=15.0: bs.DebugBrowser(host, port))

    browser, mode = bs.prepare_session(_config())

    assert mode == "launched"
    assert browser.port == 9260
    assert len(launched) == 1


def test_reuses_existing_browser_without_launching(monkeypatch):
    existing = bs.DebugBrowser("127.0.0.1", 9260)
    launched = []
    monkeypatch.setattr(bs, "find_existing_debug_browser", lambda *a, **k: existing)
    monkeypatch.setattr(bs, "launch_edge", lambda *a, **k: launched.append(a))

    browser, mode = bs.prepare_session(_config())

    assert mode == "reused"
    assert browser is existing
    assert launched == []


def test_launch_args_bind_ipv4(monkeypatch):
    """不显式绑 IPv4 时，新版 Edge 可能只监听 [::1]，而所有探测都走 127.0.0.1。"""
    captured = {}

    def fake_start(args, **kwargs):
        captured["args"] = args
        return None

    bs.launch_edge("msedge.exe", 9260, "test-profile", start_url="https://example.com", start=fake_start)

    assert "--remote-debugging-address=127.0.0.1" in captured["args"]
    assert "--remote-debugging-port=9260" in captured["args"]
