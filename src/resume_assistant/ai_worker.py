"""Poll SQLite and deliver new jobs to a configured JSON AI adapter."""
from __future__ import annotations

from dataclasses import dataclass
import ipaddress
import json
import os
from pathlib import Path
import time
from urllib.error import HTTPError, URLError
from urllib.parse import urlparse
from urllib.request import HTTPRedirectHandler, ProxyHandler, Request, build_opener

from .ai_queue import AIQueue, LeaseConflict, validate_result


@dataclass(frozen=True)
class WorkerConfig:
    endpoint: str
    api_key_env: str = "RESUME_AI_API_KEY"
    poll_seconds: int = 5
    timeout_seconds: int = 90
    lease_seconds: int = 300
    worker_id: str = "http-ai-worker"

    @classmethod
    def load(cls, path: str | Path):
        raw = json.loads(Path(path).read_text(encoding="utf-8-sig"))
        config = cls(**raw)
        config.validate()
        return config

    def validate(self):
        if not isinstance(self.endpoint, str) or not self.endpoint:
            raise ValueError(
                "还未设置 AI 接收接口。请填写 config/ai_worker.json 的 endpoint；"
                "或让 Agent 使用 ai-claim / ai-submit 领取和回写任务。"
            )
        url = urlparse(self.endpoint)
        try:
            loopback = ipaddress.ip_address(url.hostname or "").is_loopback
        except ValueError:
            loopback = url.hostname == "localhost"
        if not url.hostname or url.username or url.password or url.fragment or url.query:
            raise ValueError("endpoint 应为不含密码、查询参数或片段的完整 URL")
        if url.scheme != "https" and not (url.scheme == "http" and loopback):
            raise ValueError("远程 AI 接口必须使用 HTTPS；本机接口可使用 HTTP")
        if not 1 <= self.poll_seconds <= 3600:
            raise ValueError("poll_seconds 必须为 1～3600")
        if not 1 <= self.timeout_seconds <= 300:
            raise ValueError("timeout_seconds 必须为 1～300")
        if not self.timeout_seconds + 30 <= self.lease_seconds <= 3600:
            raise ValueError("lease_seconds 应至少比 timeout_seconds 大 30 秒，最多 3600 秒")
        if not self.worker_id.strip() or len(self.worker_id) > 100:
            raise ValueError("worker_id 应为 1～100 字符")


class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def deliver(task: dict, config: WorkerConfig) -> dict:
    """POST one task; provider adapters return {job_id, result}. No SDK required."""
    config.validate()
    # The receiver does not need the DB lease credential.
    payload = {k: v for k, v in task.items() if k not in ("lease_token", "lease_until")}
    headers = {
        "Content-Type": "application/json",
        "Accept": "application/json",
        "Idempotency-Key": task["idempotency_key"],
    }
    api_key = os.environ.get(config.api_key_env) if config.api_key_env else None
    if api_key:
        headers["Authorization"] = f"Bearer {api_key}"
    request = Request(config.endpoint, data=json.dumps(payload, ensure_ascii=False).encode(),
                      headers=headers, method="POST")
    # Do not redirect resumes/credentials to an unexpected host, or inherit an
    # unrelated proxy for a loopback adapter.
    opener = build_opener(ProxyHandler({}), NoRedirect())
    try:
        with opener.open(request, timeout=config.timeout_seconds) as response:
            raw = response.read(2_000_001)
    except HTTPError as exc:
        raise RuntimeError(f"AI 接口 HTTP {exc.code}") from None
    except (URLError, TimeoutError, OSError):
        raise RuntimeError("AI 接口连接失败或超时") from None
    if len(raw) > 2_000_000:
        raise ValueError("AI 响应超过大小限制")
    answer = json.loads(raw)
    if not isinstance(answer, dict) or answer.get("job_id") != task["job_id"]:
        raise ValueError("AI 响应 job_id 不匹配")
    return validate_result(answer.get("result"))


def process_one(queue: AIQueue, config: WorkerConfig) -> dict:
    config.validate()  # Missing settings must not consume a task attempt.
    task = queue.claim(config.worker_id, config.lease_seconds)
    if task is None:
        return {"status": "idle"}
    try:
        result = deliver(task, config)
        queue.complete(task["job_id"], task["lease_token"], result)
        return {"job_id": task["job_id"], "status": "done"}
    except Exception as exc:
        # Do not persist response bodies, credentials or arbitrary provider text.
        error = f"{type(exc).__name__}: AI 调用或返回格式校验失败"
        try:
            state = queue.fail(task["job_id"], task["lease_token"], error)
        except LeaseConflict:
            state = "lease_expired"
        return {"job_id": task["job_id"], "status": state, "error": error}


def watch(queue: AIQueue, config: WorkerConfig, *, once: bool = False):
    config.validate()
    try:
        while True:
            outcome = process_one(queue, config)
            if once or outcome["status"] != "idle":
                print(json.dumps(outcome, ensure_ascii=False), flush=True)
            if once:
                return
            time.sleep(config.poll_seconds)
    except KeyboardInterrupt:
        print("\n检测已停止。未完成任务会在租约到期后恢复。")
