from types import SimpleNamespace

from resume_assistant import desktop_notify


def test_notify_does_not_fall_back_to_custom_window(monkeypatch):
    """系统 Toast 失败时返回失败状态，不再另起 Tk 自绘悬浮窗。"""
    calls = []
    monkeypatch.setattr(desktop_notify, "sys", SimpleNamespace(platform="win32"))
    monkeypatch.setattr(desktop_notify, "_notify_windows", lambda *args: False)
    monkeypatch.setattr(
        desktop_notify, "_notify_process", lambda *args: calls.append(args)
    )

    assert desktop_notify.notify("模拟标题", "模拟内容") is False
    assert calls == []


def test_notify_uses_native_windows_toast(monkeypatch):
    calls = []
    monkeypatch.setattr(desktop_notify, "sys", SimpleNamespace(platform="win32"))
    monkeypatch.setattr(
        desktop_notify,
        "_notify_windows",
        lambda title, message: calls.append((title, message)) or True,
    )

    assert desktop_notify.notify("模拟标题", "模拟内容") is True
    assert calls == [("模拟标题", "模拟内容")]
