"""Loopback-only, authenticated pull interface for external agents."""
from __future__ import annotations

from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
from pathlib import Path
import re
import secrets

from .ai_queue import AIQueue, LeaseConflict


def load_api_token(path: str | Path) -> str:
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    try:
        with path.open("x", encoding="utf-8") as handle:
            handle.write(secrets.token_urlsafe(48))
    except FileExistsError:
        pass
    token = path.read_text(encoding="utf-8").strip()
    if len(token) < 32:
        raise ValueError("接口令牌文件无效，请更换为至少 32 字符的随机令牌")
    return token


def make_server(queue: AIQueue, token: str, port: int = 8765):
    if not 0 <= port <= 65535:
        raise ValueError("端口无效")

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *_):
            pass  # Keep candidate text and credentials out of access logs.

        def reply(self, code, value):
            data = json.dumps(value, ensure_ascii=False).encode("utf-8")
            self.send_response(code)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(data)))
            self.send_header("Cache-Control", "no-store")
            self.send_header("X-Content-Type-Options", "nosniff")
            self.end_headers()
            self.wfile.write(data)

        def authorize(self):
            # The pull API is for local agent clients. No browser CORS access.
            if self.headers.get("Origin"):
                self.reply(403, {"error": "当前接口仅接受本地 Agent 客户端"})
                return False
            expected_hosts = {"localhost", "127.0.0.1"}
            if self.headers.get("Host", "").split(":")[0] not in expected_hosts:
                self.reply(403, {"error": "Host 不被允许"})
                return False
            if not secrets.compare_digest(
                self.headers.get("Authorization", "").encode(),
                f"Bearer {token}".encode(),
            ):
                self.reply(401, {"error": "需要本地接口令牌"})
                return False
            return True

        def do_GET(self):
            if not self.authorize():
                return
            if self.path == "/v1/health":
                self.reply(200, {"schema_version": 1, "status": "ok", "queue": queue.stats()})
            elif self.path == "/v1/jobs":
                rows = queue.list_jobs()
                for row in rows:
                    row["result"] = json.loads(row.pop("result_json")) if row["result_json"] else None
                    row.pop("result_json", None)
                self.reply(200, {"jobs": rows})
            else:
                self.reply(404, {"error": "接口不存在"})

        def do_POST(self):
            if not self.authorize():
                return
            try:
                if self.headers.get_content_type() != "application/json":
                    raise ValueError("Content-Type 应为 application/json")
                length = int(self.headers.get("Content-Length", "0"))
                if not 0 < length <= 2_000_000:
                    raise ValueError("请求大小应为 1～2000000 字节")
                self.connection.settimeout(10)
                body = json.loads(self.rfile.read(length))
                if not isinstance(body, dict):
                    raise ValueError("请求必须是 JSON 对象")
                if self.path == "/v1/jobs/claim":
                    task = queue.claim(body.get("worker_id", ""), int(body.get("lease_seconds", 300)))
                    self.reply(200, {"task": task})
                    return
                match = re.fullmatch(r"/v1/jobs/(\d+)/(result|heartbeat|fail|retry)", self.path)
                if not match:
                    self.reply(404, {"error": "接口不存在"})
                    return
                job_id, action = int(match[1]), match[2]
                lease_token = body.get("lease_token", "")
                if action == "result":
                    queue.complete(job_id, lease_token, body.get("result"))
                    self.reply(200, {"job_id": job_id, "status": "done"})
                elif action == "heartbeat":
                    until = queue.heartbeat(job_id, lease_token, int(body.get("lease_seconds", 300)))
                    self.reply(200, {"job_id": job_id, "lease_until": until})
                elif action == "fail":
                    state = queue.fail(job_id, lease_token, "Agent 报告处理失败")
                    self.reply(200, {"job_id": job_id, "status": state})
                else:
                    queue.retry(job_id)
                    self.reply(200, {"job_id": job_id, "status": "pending"})
            except LeaseConflict as exc:
                self.reply(409, {"error": str(exc)})
            except (ValueError, TypeError, KeyError):
                self.reply(400, {"error": "请求参数或结果格式无效，请查看 docs/AGENT_API.md"})
            except TimeoutError:
                self.reply(408, {"error": "请求读取超时"})
            except Exception:
                self.reply(500, {"error": "本地接口内部错误；任务未确认完成，可检查后重试"})

    return ThreadingHTTPServer(("127.0.0.1", port), Handler)


def serve(queue: AIQueue, token_path: Path, port: int = 8765):
    server = make_server(queue, load_api_token(token_path), port)
    print(f"Agent 接口已启动：http://127.0.0.1:{server.server_port}/v1", flush=True)
    print(f"令牌只保存在本机文件：{token_path}；按 Ctrl+C 停止。", flush=True)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()
