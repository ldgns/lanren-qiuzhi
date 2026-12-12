"""本机探测不能被系统代理劫走——否则页面会一直误报「浏览器掉线」。"""

from __future__ import annotations

import http.server
import threading

from resume_assistant.browser_session import local_urlopen


class _Handler(http.server.BaseHTTPRequestHandler):
    def do_GET(self):  # noqa: N802 - BaseHTTPRequestHandler 的约定
        body = b'{"ok": true}'
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *args):  # 测试里不要打日志
        pass


def test_local_urlopen_ignores_proxy_env(monkeypatch):
    server = http.server.HTTPServer(("127.0.0.1", 0), _Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        port = server.server_address[1]
        # 指一个必定连不上的代理：如果实现走了代理，这里会直接抛异常。
        monkeypatch.setenv("HTTP_PROXY", "http://127.0.0.1:1")
        monkeypatch.setenv("http_proxy", "http://127.0.0.1:1")

        with local_urlopen(f"http://127.0.0.1:{port}/json/version", timeout=2) as response:
            assert response.status == 200
    finally:
        server.shutdown()
        server.server_close()


def test_expand_path_handles_missing_program_files(monkeypatch):
    """精简环境里没有 ProgramFiles(x86)：不能留下 %…% 导致找不到 Edge。"""
    from resume_assistant.browser_session import expand_path

    monkeypatch.delenv("ProgramFiles(x86)", raising=False)
    monkeypatch.delenv("ProgramFiles", raising=False)

    path = expand_path(r"%ProgramFiles(x86)%\Microsoft\Edge\Application\msedge.exe")

    assert "%" not in path
    assert path.lower().endswith(r"microsoft\edge\application\msedge.exe")
    assert "program files (x86)" in path.lower()


def test_expand_path_handles_missing_localappdata(monkeypatch):
    from resume_assistant.browser_session import expand_path

    monkeypatch.delenv("LOCALAPPDATA", raising=False)

    path = expand_path(r"%LOCALAPPDATA%\ResumeAssistant\EdgeProfile")

    assert "%" not in path
    assert "appdata" in path.lower()
