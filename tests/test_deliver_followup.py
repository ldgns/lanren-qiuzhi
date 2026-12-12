"""投递端跟随话术：打完招呼补发一段话。

这块的每一步都不可逆——消息发出去收不回来，发错人更麻烦。所以测试只钉两件事：
该发的时候确实按 填 → 发 → 验 三步走，不该发的时候一步都不走。
浏览器用假的 evaluate 顶替，不碰真页面。
"""

from __future__ import annotations

import importlib.util
import json
import subprocess
import sys
import time
from contextlib import suppress
from pathlib import Path

import pytest

from resume_assistant.browser_session import BrowserSessionError, find_edge_executable

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "tools"))

_spec = importlib.util.spec_from_file_location("deliver_run_under_test", ROOT / "tools" / "deliver_run.py")
dr = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(dr)


def _silent_log(monkeypatch) -> None:
    """别把测试的 warn 写进真的 data/console.log。"""
    monkeypatch.setattr(dr, "log_event", lambda level, message: None)


def test_empty_message_is_never_typed(monkeypatch):
    """空白话术不能落到输入框里——那等于给 HR 发一条空消息。"""
    def boom(ws_url, expression):
        raise AssertionError("空话术不该碰浏览器")

    monkeypatch.setattr(dr.seeker, "evaluate", boom)

    assert dr.send_followup("ws://x", "   ") == {"sent": False, "state": "empty_message"}


def test_followup_goes_fill_then_send_then_verify(monkeypatch):
    seen: list[str] = []

    def fake_evaluate(ws_url, expression):
        seen.append(expression)
        if "data-ra-filled" in expression:
            return {"ok": True}
        if "button.click()" in expression:
            return {"ok": True}
        if "marker" in expression:
            return {"cleared": True, "via": "editor_cleared"}
        return {}

    monkeypatch.setattr(dr.seeker, "evaluate", fake_evaluate)

    result = dr.send_followup("ws://x", "您好，简历已投，方便时看下")

    assert result == {"sent": True, "state": "editor_cleared"}
    assert len(seen) == 3


def test_failed_fill_never_clicks_send(monkeypatch):
    """输入框里已经有字就别硬塞，更别接着点发送。"""
    seen: list[str] = []

    def fake_evaluate(ws_url, expression):
        seen.append(expression)
        return {"ok": False, "reason": "editor_not_empty"}

    monkeypatch.setattr(dr.seeker, "evaluate", fake_evaluate)

    result = dr.send_followup("ws://x", "您好")

    assert result == {"sent": False, "state": "editor_not_empty"}
    assert not any("button.click()" in item for item in seen)


def test_unconfirmed_send_is_reported_as_not_sent(monkeypatch):
    """点了发送但没看到输入框清空：算没发出去，不能报成功。"""
    def fake_evaluate(ws_url, expression):
        if "data-ra-filled" in expression:
            return {"ok": True}
        if "button.click()" in expression:
            return {"ok": True}
        return {"cleared": False}

    monkeypatch.setattr(dr.seeker, "evaluate", fake_evaluate)

    # 验证窗口压到最短，别让测试真的等 8 秒。
    result = dr.send_followup("ws://x", "您好", verify_seconds=2.0)

    assert result == {"sent": False, "state": "not_confirmed"}


def test_open_chat_reuses_an_open_drawer(monkeypatch):
    """聊天抽屉已经开着就别再点一次「继续沟通」。"""
    calls: list[str] = []

    def fake_evaluate(ws_url, expression):
        calls.append(expression)
        return {"ready": True}

    monkeypatch.setattr(dr.seeker, "evaluate", fake_evaluate)

    assert dr.open_chat("ws://x") == {"ok": True, "state": "already_open"}
    assert len(calls) == 1


def test_followup_failure_does_not_raise(monkeypatch):
    """话术发不出去只是少一条消息，不能把整轮投递搞崩。"""
    _silent_log(monkeypatch)
    monkeypatch.setattr(dr, "open_chat", lambda ws_url, timeout=8.0: {"ok": False, "state": "editor_not_found"})

    note = dr.followup_after_greet("ws://x", "您好", "大模型工程师")

    assert "跟随话术没发出去" in note
    assert "editor_not_found" in note


def test_followup_success_leaves_no_note(monkeypatch):
    _silent_log(monkeypatch)
    monkeypatch.setattr(dr, "open_chat", lambda ws_url, timeout=8.0: {"ok": True, "state": "opened"})
    monkeypatch.setattr(dr, "send_followup", lambda ws_url, message: {"sent": True, "state": "editor_cleared"})

    assert dr.followup_after_greet("ws://x", "您好", "大模型工程师") == ""


@pytest.fixture(scope="module")
def offline_edge(tmp_path_factory):
    try:
        edge = find_edge_executable()
    except BrowserSessionError:
        pytest.skip("需要本机 Edge 运行离线页面测试")
    profile = tmp_path_factory.mktemp("followup-edge")
    process = subprocess.Popen([
        edge, "--headless=new", "--no-first-run", "--disable-background-networking",
        "--remote-debugging-address=127.0.0.1", "--remote-debugging-port=0",
        f"--user-data-dir={profile}", "about:blank",
    ], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    try:
        deadline = time.monotonic() + 15
        while time.monotonic() < deadline and process.poll() is None:
            with suppress(OSError, IndexError):
                port = (profile / "DevToolsActivePort").read_text().splitlines()[0]
                pages = dr.seeker.list_pages(f"http://127.0.0.1:{port}")
                page = next((p for p in pages if p.get("url") == "about:blank" and p.get("type") == "page"), None)
                if page:
                    break
            time.sleep(0.1)
        else:
            pytest.fail("测试浏览器未打开空白页")
        yield page["webSocketDebuggerUrl"]
    finally:
        process.terminate()
        process.wait(timeout=10)


@pytest.mark.parametrize("receipt_link,followup", [(True, True), (False, True), (True, False)])
def test_confirmed_greeting_with_stale_detail_button(offline_edge, monkeypatch, receipt_link, followup):
    _silent_log(monkeypatch)
    ws = offline_edge
    html = """
        <section class="job-detail-op"><button class="op-btn-chat">立即沟通</button></section>
        <div class="greet-boss-dialog" hidden><button id="stay">留在此页</button></div>
        <div class="chat-room" hidden><textarea id="chat-input"></textarea><button>发送</button></div>
    """
    dr.seeker.evaluate(ws, "document.body.innerHTML = " + json.dumps(html))
    dr.seeker.evaluate(ws, """(() => {
      const detail = document.querySelector('.op-btn-chat'), dlg = document.querySelector('.greet-boss-dialog');
      const room = document.querySelector('.chat-room'), editor = room.querySelector('textarea');
      window.sent = []; window.greetings = 0;
      function enter() { dlg.hidden = true; room.hidden = false; }
      detail.onclick = () => {
        if (detail.textContent === '继续沟通') { enter(); return; }
        window.greetings++; dlg.hidden = false;
      };
      document.querySelector('#stay').onclick = () => {
        dlg.hidden = true;
        setTimeout(() => { detail.textContent = '继续沟通'; }, 200);
      };
      room.querySelector('button').onclick = () => { window.sent.push(editor.value); editor.value = ''; };
      if (""" + json.dumps(receipt_link) + """) {
        const entry = document.createElement('button');
        entry.textContent = '继续沟通'; entry.onclick = enter; dlg.append(entry);
      }
    })()""")

    assert dr.click_chat(ws, keep_greet_dialog=followup)["confirmed"]
    if followup:
        assert dr.followup_after_greet(ws, "测试话术", "模拟岗位") == ""
    assert dr.seeker.evaluate(ws, "window.greetings") == 1
    assert dr.seeker.evaluate(ws, "window.sent") == (["测试话术"] if followup else [])
    assert dr.seeker.evaluate(ws, "document.querySelector('.greet-boss-dialog').hidden")
