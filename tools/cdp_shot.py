"""极简 CDP 客户端：无第三方依赖，用 raw socket 走 WebSocket。

用途：本地控制台界面的截图验证（点击导航、等渲染、截图）。
"""

import base64
import json
import os
import socket
import struct
import sys
import time
import urllib.request

HOST = "127.0.0.1"
PORT = int(os.environ.get("CDP_PORT", "9333"))


def http_json(path):
    with urllib.request.urlopen(f"http://{HOST}:{PORT}{path}", timeout=10) as resp:
        return json.loads(resp.read().decode("utf-8"))


class WS:
    def __init__(self, url):
        # ws://127.0.0.1:9333/devtools/page/XXXX
        rest = url.split("://", 1)[1]
        hostport, path = rest.split("/", 1)
        host, port = hostport.split(":")
        self.sock = socket.create_connection((host, int(port)), timeout=20)
        key = base64.b64encode(os.urandom(16)).decode()
        req = (
            f"GET /{path} HTTP/1.1\r\nHost: {hostport}\r\n"
            "Upgrade: websocket\r\nConnection: Upgrade\r\n"
            f"Sec-WebSocket-Key: {key}\r\nSec-WebSocket-Version: 13\r\n\r\n"
        )
        self.sock.sendall(req.encode())
        buf = b""
        while b"\r\n\r\n" not in buf:
            chunk = self.sock.recv(4096)
            if not chunk:
                raise RuntimeError("握手失败")
            buf += chunk
        if b"101" not in buf.split(b"\r\n")[0]:
            raise RuntimeError(buf.split(b"\r\n")[0].decode(errors="replace"))

    def _recv_exact(self, n):
        data = b""
        while len(data) < n:
            chunk = self.sock.recv(n - len(data))
            if not chunk:
                raise RuntimeError("连接断开")
            data += chunk
        return data

    def send(self, payload: str):
        data = payload.encode("utf-8")
        header = bytearray([0x81])
        length = len(data)
        if length < 126:
            header.append(0x80 | length)
        elif length < (1 << 16):
            header.append(0x80 | 126)
            header += struct.pack(">H", length)
        else:
            header.append(0x80 | 127)
            header += struct.pack(">Q", length)
        mask = os.urandom(4)
        header += mask
        masked = bytes(b ^ mask[i % 4] for i, b in enumerate(data))
        self.sock.sendall(bytes(header) + masked)

    def recv(self):
        while True:
            b1, b2 = self._recv_exact(2)
            opcode = b1 & 0x0F
            masked = b2 & 0x80
            length = b2 & 0x7F
            if length == 126:
                length = struct.unpack(">H", self._recv_exact(2))[0]
            elif length == 127:
                length = struct.unpack(">Q", self._recv_exact(8))[0]
            mask = self._recv_exact(4) if masked else None
            payload = self._recv_exact(length)
            if mask:
                payload = bytes(b ^ mask[i % 4] for i, b in enumerate(payload))
            if opcode == 0x9:  # ping
                continue
            if opcode in (0x1, 0x0):
                return payload.decode("utf-8", errors="replace")
            if opcode == 0x8:
                raise RuntimeError("服务端关闭连接")


class CDP:
    def __init__(self, ws):
        self.ws = ws
        self.next_id = 0

    def call(self, method, **params):
        self.next_id += 1
        mid = self.next_id
        self.ws.send(json.dumps({"id": mid, "method": method, "params": params}, ensure_ascii=False))
        while True:
            msg = json.loads(self.ws.recv())
            if msg.get("id") == mid:
                if "error" in msg:
                    raise RuntimeError(f"{method}: {msg['error']}")
                return msg.get("result", {})

    def js(self, expr):
        result = self.call("Runtime.evaluate", expression=expr, returnByValue=True, awaitPromise=True)
        return result.get("result", {}).get("value")


def main():
    url, out = sys.argv[1], sys.argv[2]
    click = sys.argv[3] if len(sys.argv) > 3 else ""
    width = int(sys.argv[4]) if len(sys.argv) > 4 else 1440
    height = int(sys.argv[5]) if len(sys.argv) > 5 else 1000

    targets = http_json("/json/list")
    pages = [t for t in targets if t.get("type") == "page"]
    if not pages:
        raise SystemExit("没有可用的页面目标")
    ws = WS(pages[0]["webSocketDebuggerUrl"])
    cdp = CDP(ws)
    cdp.call("Page.enable")
    cdp.call("Emulation.setDeviceMetricsOverride", width=width, height=height, deviceScaleFactor=1, mobile=False)
    cdp.call("Page.navigate", url=url)
    for _ in range(60):
        if cdp.js("document.readyState") == "complete":
            break
        time.sleep(0.2)
    time.sleep(1.2)
    if click:
        cdp.js(f"document.querySelector('#nav [data-page=\"{click}\"]').click()")
        time.sleep(1.2)
    shot = cdp.call("Page.captureScreenshot", format="png")
    with open(out, "wb") as fh:
        fh.write(base64.b64decode(shot["data"]))
    print("saved", out, "| page:", cdp.js("document.querySelector('.page.active').id"))


if __name__ == "__main__":
    main()
