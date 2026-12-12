"""启动器不能默默复用旧进程——「点了图标以为重启了，其实还是旧代码」。"""

from __future__ import annotations

from pathlib import Path

from resume_assistant import desktop_launcher as launcher


def test_newest_code_mtime_ignores_data_and_config(tmp_path: Path):
    src = tmp_path / "src" / "resume_assistant"
    src.mkdir(parents=True)
    code = src / "web_bridge.py"
    code.write_text("x = 1\n", encoding="utf-8")

    (tmp_path / "config").mkdir()
    (tmp_path / "config" / "detail_screening.json").write_text("{}", encoding="utf-8")

    newest = launcher.newest_code_mtime(tmp_path)

    assert newest == code.stat().st_mtime


def test_start_asks_when_code_is_newer_than_service(monkeypatch):
    asked: list[tuple[str, int]] = []
    opened: list[str] = []

    monkeypatch.setattr(launcher, "is_serving", lambda port=0, timeout=0: True)
    monkeypatch.setattr(
        launcher, "service_info",
        lambda port=0, timeout=0: {"pid": 1, "started": 1000.0, "started_at": "11:29"},
    )
    monkeypatch.setattr(launcher, "newest_code_mtime", lambda root=None: 1000.0 + 3600)
    monkeypatch.setattr(
        launcher, "_ask_restart",
        lambda label, minutes: asked.append((label, minutes)) or False,
    )
    monkeypatch.setattr(launcher.webbrowser, "open", lambda url: opened.append(url))

    assert launcher.start(open_browser=True, quiet=True) is True

    assert asked and asked[0][0] == "11:29"
    assert asked[0][1] == 60
    # 选择「否」时只打开控制台，不改动进程
    assert opened and opened[0].endswith("/console")


def test_start_reuses_service_when_code_is_not_newer(monkeypatch):
    asked: list[int] = []
    opened: list[str] = []

    monkeypatch.setattr(launcher, "is_serving", lambda port=0, timeout=0: True)
    monkeypatch.setattr(
        launcher, "service_info",
        lambda port=0, timeout=0: {"pid": 1, "started": 2000.0, "started_at": "13:44"},
    )
    monkeypatch.setattr(launcher, "newest_code_mtime", lambda root=None: 1000.0)
    monkeypatch.setattr(launcher, "_ask_restart", lambda label, minutes: asked.append(1) or True)
    monkeypatch.setattr(launcher.webbrowser, "open", lambda url: opened.append(url))

    assert launcher.start(open_browser=True, quiet=True) is True
    assert asked == []
    assert opened
