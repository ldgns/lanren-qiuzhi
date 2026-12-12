"""Local web service for the LanrenQiuzhi console and its recruiting/job-seeking APIs.

Serves ``web/dist`` and coordinates dedicated browser sessions, configuration,
Agent task queues, live progress, job records and round summaries. The service
binds to loopback and validates Host headers. See ``docs/JOB_SEEKER.md`` for the
job-seeking flow and ``docs/AGENT_API.md`` for the recruiting Agent interface.
"""
from __future__ import annotations

import json
import os
from pathlib import Path
import re
import sqlite3
import subprocess
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any, Callable
from urllib.parse import urlparse
from urllib.request import build_opener, ProxyHandler

from . import desktop_notify
from .ai_queue import AIQueue
from .config_files import ensure_local_configs
from .browser_session import (
    BrowserSessionError,
    find_existing_debug_browser,
    load_config as load_browser_config,
    prepare_session,
)
from .candidate_flow import run_candidate_flow
from . import contact_matcher
from . import deliver_config
from . import deliver_workflow
from . import job_store
from . import job_tasks
from . import review_config
from . import wechat_followup
from . import wechat_run
from .detail_screening import CandidateDetail, load_detail_config
from .job_search_analysis import AnalysisStore, MAX_UPLOAD_BODY
from .live_boss import LiveBossAdapter, LiveBossError
from .local_evaluator import evaluate_detail_locally
from .prefilter import CandidateCard, load_config as load_prefilter_config, save_config as save_prefilter_config
from .review_queue import QUEUE_KEEP_ROWS, write_review_queue
from .seen_store import SeenStore


ROOT = Path(__file__).resolve().parents[2]
STATIC_DIR = ROOT / "web" / "dist"
DEFAULT_PORT = 8770
LOG_PATH = "data" / Path("console.log")


class _ReviewGate:
    """REVIEW 时挡住流程，等页面上的确认条点一下，超时后本轮继续。

    注意超时只放行「这一轮」，**这个人不会被发**：记录已经落盘，状态停在
    「未发送·待你判断」，超时后照样能在审核表里看到他。卡住不动比误判更糟，
    所以这里不会无限等。
    """

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._event = threading.Event()
        self._decision = "continue"
        self._payload: dict[str, Any] = {}
        self._deadline = 0.0

    def reset(self) -> None:
        """开跑前清一次，避免上一轮残留的 payload 让页面一直显示「等你确认」。"""
        with self._lock:
            self._payload = {}
            self._deadline = 0.0
            self._decision = "continue"
        self._event.clear()

    def wait(self, record: Any, timeout: float) -> str:
        payload = {
            "candidate_id": record.candidate_id,
            "name": record.card.candidate_name or record.candidate_id,
            "reason": record.ai_result.reason if record.ai_result else "",
            "evidence": list(record.ai_result.evidence) if record.ai_result else [],
            "missing": list(record.ai_result.missing) if record.ai_result else [],
        }
        timeout = max(1.0, float(timeout))
        with self._lock:
            self._payload = payload
            self._decision = "continue"
            self._deadline = time.time() + timeout
            self._event.clear()
        self._event.wait(timeout)
        with self._lock:
            decision = self._decision
            self._payload = {}
            self._deadline = 0.0
        return decision

    def resolve(self, decision: str) -> bool:
        with self._lock:
            if not self._payload:
                return False
            self._decision = "stop" if str(decision).lower() == "stop" else "continue"
        self._event.set()
        return True

    def snapshot(self) -> dict[str, Any]:
        with self._lock:
            if not self._payload:
                return {"active": False}
            return {
                "active": True,
                "remaining": max(0, int(round(self._deadline - time.time()))),
                **self._payload,
            }


def log_event(level: str, message: str) -> None:
    """把运行事件写进 data/console.log，控制台的「系统日志」页读它。

    只记过程性信息（开始/停止/某位候选人的结论），不记简历正文——日志是
    拿来排查"为什么停了"的，不是拿来存候选人资料的。
    """
    line = json.dumps(
        {"ts": time.strftime("%Y-%m-%d %H:%M:%S"), "level": level, "message": message},
        ensure_ascii=False,
    )
    path = ROOT / "data" / "console.log"
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        with path.open("a", encoding="utf-8") as handle:
            handle.write(line + "\n")
    except OSError:
        pass

def push_notice(level: str, title: str, detail: str = "") -> None:
    """兼容旧调用名，但全局事件统一走系统通知，不再进页面弹窗队列。"""
    del level
    _notify(title, detail)


def notices_since(since: int) -> dict[str, Any]:
    """兼容旧版前端请求；站内通知队列已退役，永远返回空结果。"""
    del since
    return {"ok": True, "last": 0, "notices": []}


def read_logs(limit: int = 200) -> list[dict[str, Any]]:
    path = ROOT / "data" / "console.log"
    if not path.is_file():
        return []
    rows: list[dict[str, Any]] = []
    try:
        for line in path.read_text(encoding="utf-8", errors="replace").splitlines()[-limit:]:
            line = line.strip()
            if not line:
                continue
            try:
                rows.append(json.loads(line))
            except json.JSONDecodeError:
                rows.append({"ts": "", "level": "info", "message": line})
    except OSError:
        return []
    return rows


class _DemoAdapter:
    """离线模拟数据源：不连浏览器，直接产出可判断的候选人。

    用于在没有 BOSS 会话、或者不想动浏览器的情况下验证前端和后端链路。
    走的仍然是真实的 ``run_candidate_flow`` + 本地判断，所以 PASS/REVIEW
    的分支、审核表、日志与真机一致，只是详情内容是编的。
    """

    _PEOPLE = (
        ("张一鸣", "清华大学", "数学与应用数学", "硕士", "Python、PyTorch、数值优化"),
        ("李思远", "广东工业大学", "统计学", "本科", "Python、SQL、数据清洗"),
        ("王雪", "复旦大学", "计算数学", "博士", "Python、有限元、OpenFOAM"),
        ("陈默", "某某师范学院", "数学教育", "本科", "MATLAB、教案设计"),
        ("赵敏", "浙江大学", "运筹学与控制论", "硕士", "Python、Gurobi、运筹优化"),
        ("孙浩", "北京邮电大学", "信息与计算科学", "本科", "Java、Spring、MySQL"),
    )

    def __init__(self, limit: int = 10) -> None:
        self._cards = [
            CandidateCard(
                candidate_id=f"demo-{index}",
                candidate_name=name,
                major=major,
                school=school,
                other_text=f"{major} {skills}",
            )
            for index, (name, school, major, degree, skills) in enumerate(self._PEOPLE * 3)
        ][: max(1, limit)]
        self._current: CandidateCard | None = None

    def visible_cards(self) -> list[CandidateCard]:
        return list(self._cards)

    def open_detail(self, card: CandidateCard) -> None:
        self._current = card

    def read_detail(self) -> CandidateDetail:
        assert self._current is not None
        index = int(self._current.candidate_id.split("-")[1]) % len(self._PEOPLE)
        _, school, major, degree, skills = self._PEOPLE[index]
        return CandidateDetail(
            candidate_id=self._current.candidate_id,
            school=school,
            major=major,
            education=degree,
            skills=skills,
            summary=f"{major} · {degree} · 熟悉 {skills}",
        )

    def close_detail(self) -> None:
        self._current = None

    def resume_dialog_count(self) -> int:
        return 0

    def __enter__(self) -> "_DemoAdapter":
        return self

    def __exit__(self, *_exc: object) -> None:
        return None


class _RunState:
    """One screening pass at a time; the page polls this object."""

    def __init__(self) -> None:
        self.lock = threading.Lock()
        self.running = False
        self.run_state = "idle"  # idle | running | paused
        self.stop_requested = False
        self.started_at = 0.0
        self.finished_at = 0.0
        self.total = 0
        self.done = 0
        self.error = ""
        self.records: list[dict[str, Any]] = []
        self.summary = ""
        self.demo = False
        #: "simple" 只看关键词、不写审核表；"ai" 才产出待人工判断的清单。
        self.mode = "ai"
        #: 本轮遇到「不确定」时要不要停下来问人。简易模式恒为 False。
        self.review_enabled = True
        self.review = _ReviewGate()

    def stats(self) -> dict[str, int]:
        with self.lock:
            rows = list(self.records)
        contacted = sum(1 for row in rows if row.get("greeted"))
        # 已跟进 = 确实发出了跟随话术。懒人求职目前不自动发跟随，
        # 所以这里恒为 0；等接了发送再把标记算进来。
        followed = sum(1 for row in rows if row.get("followed"))
        pending = sum(1 for row in rows if row.get("detail") == "REVIEW")
        return {
            "scanned": len(rows),
            "contacted": contacted,
            "followed": followed,
            "pending": pending,
        }

    def snapshot(self) -> dict[str, Any]:
        with self.lock:
            return {
                "running": self.running,
                "run_state": self.run_state,
                "total": self.total,
                "done": self.done,
                "error": self.error,
                "summary": self.summary,
                "records": list(self.records),
                "demo": self.demo,
                "mode": self.mode,
                # 本轮到底会不会停下来问人。页面据此决定要不要等确认条，
                # 而不是各自猜「当前模式 + 开关」的组合。
                "review_enabled": self.review_enabled,
                "review": self.review.snapshot(),
                "stats": {
                    "scanned": len(self.records),
                    "contacted": sum(1 for r in self.records if r.get("greeted")),
                    "followed": sum(1 for r in self.records if r.get("followed")),
                    "pending": sum(1 for r in self.records if r.get("detail") == "REVIEW"),
                },
            }

    def request_stop(self) -> bool:
        with self.lock:
            if not self.running:
                return False
            self.stop_requested = True
        self.review.resolve("stop")
        return True

    def set_paused(self, paused: bool) -> bool:
        with self.lock:
            if not self.running:
                return False
            self.run_state = "paused" if paused else "running"
        return True


def _resolve_review(state: _RunState, decision: str) -> bool:
    """页面上确认条的两个选择。返回「刚才确实有人在等」。

    「停止本轮」必须停整轮：只放行闸门的话，当前这批结束后外层循环还会
    再开一批——按钮就只是结束了一批，用户以为停了，实际还在跑。
    """
    if not state.review.snapshot().get("active"):
        return False
    if str(decision or "").strip().lower() == "stop":
        state.request_stop()
        log_event("warn", "人工审核：按你的要求停止本轮")
    else:
        state.review.resolve("continue")
    return True


#: 脚本对这位候选人到底做了什么。页面只需要这一列，不需要内部状态码。
_GREET_STATUS_LABELS = {
    "DETAIL_PASS": "待人工确认",
    "DETAIL_PASS_GREETED": "已打招呼",
    "DETAIL_PASS_GREET_FAILED": "未发送·需核对",
    "DETAIL_PASS_GREET_SKIPPED": "未发送·超上限",
    "DETAIL_PASS_GREET_PENDING": "未发送·等 AI",
    "DETAIL_PASS_ALREADY_CONTACTED": "已沟通过·跳过",
    "DETAIL_REVIEW": "未发送·待你判断",
    "DETAIL_REJECT": "未发送·不合适",
    "ERROR": "出错",
}


def _record_payload(record: Any) -> dict[str, Any]:
    """把一条筛选记录摊平成页面能直接渲染的字段。

    只保留页面真正会显示的东西：候选人本身、学历技能、判定理由，以及
    ——最关键的——脚本到底有没有打过招呼。评分、置信度、自我评价这些先不
    往页面送，等后续接入参与期望度时再一起补。
    """
    result = record.ai_result
    detail = getattr(record, "detail", None)
    if detail is not None:
        parts = (detail.education, detail.major, detail.school)
        education, major, school = detail.education, detail.major, detail.school
        skills = detail.skills
    else:
        parts = (record.card.major, record.card.school)
        education, major, school = "", record.card.major, record.card.school
        skills = ""
    action = str(record.action)
    return {
        "id": record.candidate_id,
        "name": record.card.candidate_name or record.candidate_id,
        "subtitle": " · ".join(part.strip() for part in parts if part and part.strip()),
        "education": education,
        "major": major,
        "school": school,
        "skills": skills[:200],
        "card_decision": record.prefilter.decision,
        "detail": result.decision if result else "",
        "reason": (result.reason if result else record.prefilter.reason) or record.error,
        "evidence": list(result.evidence) if result else [],
        "missing": list(result.missing) if result else [],
        "greeted": action == "DETAIL_PASS_GREETED",
        "greet_status": _GREET_STATUS_LABELS.get(action, action or "-"),
        # 已跟进 = 跟随话术确实发出去了。
        "followed": str(getattr(record, "followup_status", "")).startswith("SENT"),
        "followup_status": str(getattr(record, "followup_status", "")),
        "duration": round(record.duration_seconds, 1),
    }


#: 扫描 29 个端口要两秒多，而页面一次加载会连着问 state / risk。缓存两秒，
#: 界面不用每次都等，又不至于长时间认不出新启动的浏览器。
_BROWSER_CACHE: dict[str, Any] = {
    "at": -1.0,
    "browser": None,
    "endpoint": "",
    "port": None,
    "hit": False,
}
_BROWSER_CACHE_TTL = 2.0
#: 没找到浏览器时缓存久一点：一次全端口扫描要四秒多，页面轮询顶不住。
_BROWSER_MISS_TTL = 12.0


def _find_browser(force: bool = False) -> tuple[Any | None, str]:
    now = time.monotonic()
    ttl = _BROWSER_CACHE_TTL if _BROWSER_CACHE.get("hit") else _BROWSER_MISS_TTL
    if not force and now - float(_BROWSER_CACHE["at"]) < ttl:
        return _BROWSER_CACHE["browser"], str(_BROWSER_CACHE["endpoint"])

    config = load_browser_config(ROOT / "config.json")
    browser_config = config["browser"]
    host = str(browser_config.get("host", "127.0.0.1"))
    start = int(browser_config.get("port_scan_start", 9222))
    end = int(browser_config.get("port_scan_end", 9250))
    preferred = int(browser_config.get("launch_port", 9260))

    # 快路：只探「上次连上的端口」和「配置里的启动端口」。
    # 超时必须给足——页面在跑自动化时，/json/version 偶尔要 60ms 以上，
    # 卡到 60ms 以内会时不时误判成「没有浏览器」，界面就会一分钟闪一次。
    quick: list[int] = []
    cached_port = _BROWSER_CACHE.get("port")
    if isinstance(cached_port, int):
        quick.append(cached_port)
    if preferred not in quick:
        quick.append(preferred)
    browser = find_existing_debug_browser(host, quick, timeout=0.4)
    if browser is None:
        # 抖一次不算数：稍等再探一遍，仍然没有才认定掉线。
        time.sleep(0.1)
        browser = find_existing_debug_browser(host, quick, timeout=0.4)
    if browser is None:
        # 慢路：真的连不上，才扫整个端口区间。
        rest = [port for port in range(start, end + 1) if port not in quick]
        browser = find_existing_debug_browser(host, rest, timeout=0.12)
    _BROWSER_CACHE.update(
        {
            "at": now,
            "browser": browser,
            "endpoint": browser.endpoint if browser else "",
            "port": getattr(browser, "port", None) if browser else None,
            "hit": browser is not None,
        }
    )
    if browser is None:
        return None, ""
    return browser, browser.endpoint


def _page_hint(browser: Any | None) -> str:
    """Best-effort read of the front tab URL, so the page can warn about it."""
    if browser is None:
        return ""
    from urllib.request import ProxyHandler, build_opener

    # 本机回环地址必须绕开系统代理，否则会拿到 502。
    try:
        opener = build_opener(ProxyHandler({}))
        with opener.open(f"{browser.endpoint}/json/list", timeout=1.0) as response:
            targets = json.loads(response.read())
    except Exception:  # noqa: BLE001 - 仅用于界面提示
        return ""
    for target in targets:
        url = str(target.get("url", ""))
        if url.startswith("http") and "zhipin.com" in url:
            return url
    for target in targets:
        url = str(target.get("url", ""))
        if url.startswith("http"):
            return url
    return ""


#: 浏览器停在验证/登录页时的 URL 特征。命中就提醒用户去处理，
#: 否则脚本会在一个动不了的页面上一直失败。
_RISK_URL_MARKERS = (
    ("verify", "verification", "BOSS 需要完成安全验证", "请在专用浏览器里完成滑块或验证码，然后继续"),
    ("captcha", "verification", "BOSS 出现了验证码", "请在专用浏览器里完成验证，然后继续"),
    ("passport", "login", "BOSS 需要登录", "请在专用浏览器里登录账号，然后继续"),
    ("web/user", "login", "专用浏览器还没有登录", "请在专用浏览器里扫码或手机号登录 BOSS，登录后再点开始"),
)


def _risk_state() -> dict[str, Any]:
    browser, _endpoint = _find_browser()
    if browser is None:
        return {"active": False, "reason": "no_browser"}
    url = _page_hint(browser)
    low = url.lower()
    for needle, kind, title, detail in _RISK_URL_MARKERS:
        if needle in low:
            return {
                "active": True,
                "type": kind,
                "title": title,
                "detail": detail,
                "url": url,
            }
    return {"active": False, "url": url}


#: 只有正式启动服务时才弹系统通知；单元测试不应打扰桌面。
_NOTIFY_ENABLED = False


def _notify(title: str, message: str = "") -> None:
    """发一条系统级右下角提醒；任何失败都吞掉，不影响主流程。"""
    if not _NOTIFY_ENABLED:
        return
    try:
        # 全局提醒只走 Windows 通知中心；失败时由页面状态和日志保留信息。
        desktop_notify.notify(title, message[:200])
    except Exception:  # noqa: BLE001 - 提醒失败不能影响筛选
        pass


def _risk_watcher(stop: threading.Event, is_busy: Callable[[], bool] | None = None) -> None:
    """后台盯着浏览器是否跳验证/登录页，变化时发系统通知。

    没人跑任务时一律不探：闲置探测只会白扫端口、还容易误报。
    ``is_busy`` 由调用方给，返回 True 才去看页面。
    """
    last = ""
    interval = 5.0
    while not stop.wait(interval):
        try:
            if is_busy is not None and not is_busy():
                interval = 20.0
                last = ""
                continue
            risk = _risk_state()
        except Exception:  # noqa: BLE001 - 任何一步出错都不能打死这个线程
            interval = 10.0
            continue
        # 没开浏览器时没必要每 5 秒扫一遍端口。
        interval = 15.0 if risk.get("reason") == "no_browser" else 5.0
        if not risk.get("active"):
            # 只提醒出问题，恢复正常不打扰。
            last = ""
            continue
        key = f"{risk.get('type')}:{risk.get('title')}"
        if key == last:
            continue
        last = key
        _notify(
            risk.get("title") or "BOSS 需要处理",
            risk.get("detail") or "",
        )


def _string_list(value: Any) -> list[str]:
    """把页面传来的字符串/数组统一成干净的词条列表。"""
    if isinstance(value, str):
        return [part.strip() for part in re.split(r"[,，、;；\n]", value) if part.strip()]
    if isinstance(value, (list, tuple)):
        return [str(part).strip() for part in value if str(part).strip()]
    return []


def _json_config(name: str) -> dict[str, Any]:
    """读本机配置；还没生成就退回随包模板，模板也缺就退回空配置。

    新下载的包里 config/*.json 被 .gitignore 排除，只有 config/examples/ 下的模板。
    正常启动会先跑 ensure_local_configs()，但直接调 make_server()（测试、沙盒、
    外部脚本）会跳过那一步——这里不能因此把 /api/state 变成断连。
    """
    for path in (ROOT / "config" / name, ROOT / "config" / "examples" / name):
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        if isinstance(data, dict):
            return data
    return {}


def _config_payload() -> dict[str, Any]:
    detail = _json_config("detail_screening.json")
    prefilter = _json_config("prefilter.json")
    return {
        "job_name": detail.get("job_name", ""),
        "job_requirements": detail.get("job_requirements", ""),
        "required_signals": detail.get("required_signals", []),
        "preferred_signals": detail.get("preferred_signals", []),
        "followup": detail.get("followup", {}),
        "keywords": prefilter.get("include_keywords", []),
        "major_keywords": prefilter.get("major_keywords", []),
        "skip_colleague": prefilter.get("skip_colleague_contacted", True),
        "auto_greet": detail.get("auto_greet", {}),
        "target_filters": detail.get("target_filters", {}),
        "school_gate": detail.get("school_gate", {}),
        "max_greet": (detail.get("auto_greet") or {}).get("max_per_run", 0),
    }


def _save_payload(body: dict[str, Any]) -> dict[str, Any]:
    """Persist what the page edited, leaving every other field untouched."""
    detail_path = ROOT / "config" / "detail_screening.json"
    prefilter_path = ROOT / "config" / "prefilter.json"
    changed: list[str] = []

    if any(key in body for key in ("job_name", "job_requirements")):
        detail = json.loads(detail_path.read_text(encoding="utf-8"))
        for key in ("job_name", "job_requirements"):
            if key in body:
                detail[key] = str(body[key])
        detail_path.write_text(
            json.dumps(detail, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
        )
        changed.append("detail_screening.json")

    if "auto_greet_enabled" in body:
        detail = json.loads(detail_path.read_text(encoding="utf-8"))
        auto = dict(detail.get("auto_greet") or {})
        auto["enabled"] = bool(body["auto_greet_enabled"])
        detail["auto_greet"] = auto
        detail_path.write_text(
            json.dumps(detail, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
        )
        changed.append("detail_screening.json#auto_greet")

    if any(key in body for key in ("followup_enabled", "followup_message")):
        detail = json.loads(detail_path.read_text(encoding="utf-8"))
        followup = dict(detail.get("followup") or {})
        if "followup_enabled" in body:
            followup["enabled"] = bool(body["followup_enabled"])
        if "followup_message" in body:
            followup["message"] = str(body["followup_message"])
        # 页面开关就是"打完招呼自动发"：开了就不需要人工确认。
        if followup.get("enabled"):
            followup["send_after"] = "AFTER_GREETING"
            followup["requires_manual_confirmation"] = False
        else:
            followup["send_after"] = "MANUAL_APPROVAL"
            followup["requires_manual_confirmation"] = True
        detail["followup"] = followup
        detail_path.write_text(
            json.dumps(detail, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
        )
        changed.append("detail_screening.json#followup")

    if "skip_colleague" in body:
        prefilter = load_prefilter_config(prefilter_path)
        from dataclasses import replace

        save_prefilter_config(
            prefilter_path,
            replace(prefilter, skip_colleague_contacted=bool(body["skip_colleague"])),
        )
        changed.append("prefilter.json#skip_colleague_contacted")

    if "keywords" in body:
        prefilter = load_prefilter_config(prefilter_path)
        raw = body["keywords"]
        if isinstance(raw, str):
            # 页面用「、」拼接回显，也必须能切回去，否则一次保存就把
            # "Python、数学" 变成单个关键词，预筛从此再也命中不了。
            words = tuple(
                part.strip()
                for part in re.split(r"[,，、;；\n]", raw)
                if part.strip()
            )
        elif isinstance(raw, list):
            words = tuple(str(part).strip() for part in raw if str(part).strip())
        else:
            raise ValueError("keywords 必须是字符串或字符串数组")
        from dataclasses import replace

        save_prefilter_config(prefilter_path, replace(prefilter, include_keywords=words))
        changed.append("prefilter.json#include_keywords")

    if "major_keywords" in body:
        prefilter = load_prefilter_config(prefilter_path)
        from dataclasses import replace

        save_prefilter_config(
            prefilter_path,
            replace(prefilter, major_keywords=tuple(_string_list(body["major_keywords"]))),
        )
        changed.append("prefilter.json#major_keywords")

    if "target_filters" in body:
        detail = json.loads(detail_path.read_text(encoding="utf-8"))
        raw_filters = body["target_filters"] or {}
        extra_filters = []
        for item in raw_filters.get("extra") or []:
            if not isinstance(item, dict):
                continue
            keywords = _string_list(item.get("keywords"))
            if keywords:
                extra_filters.append({
                    "name": str(item.get("name") or "").strip(),
                    "keywords": keywords,
                    "enabled": bool(item.get("enabled", True)),
                })
        detail["target_filters"] = {
            "skills": _string_list(raw_filters.get("skills")),
            "majors": _string_list(raw_filters.get("majors")),
            "educations": _string_list(raw_filters.get("educations")),
            "extra": extra_filters,
            "skills_enabled": bool(raw_filters.get("skills_enabled", True)),
            "majors_enabled": bool(raw_filters.get("majors_enabled", True)),
            "educations_enabled": bool(raw_filters.get("educations_enabled", True)),
        }
        detail_path.write_text(
            json.dumps(detail, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
        )
        changed.append("detail_screening.json#target_filters")

    if "school_gate" in body:
        detail = json.loads(detail_path.read_text(encoding="utf-8"))
        gate = dict(detail.get("school_gate") or {})
        raw_gate = body.get("school_gate") or {}
        if "enabled" in raw_gate:
            gate["enabled"] = bool(raw_gate["enabled"])
        if "tiers" in raw_gate:
            tiers = [str(item) for item in (raw_gate.get("tiers") or []) if str(item)]
            if tiers:
                gate["tiers"] = tiers
        gate.setdefault("degrees", ["本科", "硕士"])
        gate.setdefault("mode", "any")
        detail["school_gate"] = gate
        detail_path.write_text(
            json.dumps(detail, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
        )
        changed.append("detail_screening.json#school_gate")

    if "max_greet" in body:
        detail = json.loads(detail_path.read_text(encoding="utf-8"))
        auto = dict(detail.get("auto_greet") or {})
        try:
            auto["max_per_run"] = max(0, min(int(body["max_greet"]), 200))
        except (TypeError, ValueError):
            raise ValueError("max_greet 必须是整数")
        detail["auto_greet"] = auto
        detail_path.write_text(
            json.dumps(detail, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
        )
        changed.append("detail_screening.json#auto_greet.max_per_run")

    return {"ok": True, "changed": changed}


# ---------- 跟随交流：跑批 ----------

#: 本进程启动时刻（epoch）。启动器用它判断「程序文件比服务新，需要重启」。
_STARTED_AT = time.time()

_WECHAT_RUN: dict[str, Any] = {"running": False, "limit": 0, "done": 0, "error": "", "last": ""}

#: make_server 里创建，供后台线程判断「有没有任务在跑」。
_RUN_STATE: Any = None


def _is_busy() -> bool:
    """有任务在跑吗？没有就不该去探浏览器。"""
    current = _RUN_STATE
    try:
        if current is not None and current.snapshot().get("running"):
            return True
    except Exception:  # noqa: BLE001 - 状态读不到就当没在跑
        return False
    return bool(_WECHAT_RUN.get("running"))


def _wechat_run_snapshot() -> dict[str, Any]:
    return dict(_WECHAT_RUN)


def _wechat_recount() -> dict[str, Any]:
    """删人之后重算四格：总数按「表格人数 − 删掉的人数」。"""
    progress = wechat_followup.load_progress(ROOT)
    matched = int(progress.get("matched") or progress.get("total") or 0)
    skipped = set(wechat_run.load_skipped(ROOT))
    total = max(0, matched - len(skipped))
    # 已完成 / 发不出去都从日志收敛：还能重试的人不算「未完成」。
    _closed, done, blocked = wechat_run.settle(ROOT)
    return wechat_followup.save_progress(
        ROOT,
        {
            **progress,
            "matched": matched,
            "total": total,
            "done": done,
            "blocked": blocked,
            "pending": max(0, total - done - blocked),
            "updated": time.strftime("%Y-%m-%d %H:%M"),
        },
    )


def _wechat_skip(body: dict[str, Any]) -> dict[str, Any]:
    name = str(body.get("name") or "").strip()
    if not name:
        return {"ok": False, "error": "缺少姓名"}
    skipped = wechat_run.save_skipped(ROOT, wechat_run.load_skipped(ROOT) + [name])
    log_event("info", f"名单里删掉 {name}，之后不会再给他发")
    return {"ok": True, "skipped": skipped, "progress": _wechat_recount()}


def _wechat_unskip() -> dict[str, Any]:
    skipped = wechat_run.save_skipped(ROOT, [])
    log_event("info", "恢复被删掉的名单成员")
    return {"ok": True, "skipped": skipped, "progress": _wechat_recount()}


def _wechat_pause() -> dict[str, Any]:
    """暂停：只在两次动作之间生效，正在发的那一条不会被打断。"""
    if not _WECHAT_RUN.get("running"):
        return {"ok": False, "error": "当前没有在跑"}
    _WECHAT_RUN["paused"] = True
    log_event("warn", "跟随交流已暂停，当前这位处理完就停住")
    return {"ok": True, "run": _wechat_run_snapshot()}


def _wechat_resume() -> dict[str, Any]:
    if not _WECHAT_RUN.get("running"):
        return {"ok": False, "error": "当前没有在跑"}
    _WECHAT_RUN["paused"] = False
    log_event("info", "跟随交流继续")
    return {"ok": True, "run": _wechat_run_snapshot()}


def _wechat_stop() -> dict[str, Any]:
    """停止：比暂停更彻底，当前这位处理完就收尾退出本批。"""
    if not _WECHAT_RUN.get("running"):
        return {"ok": False, "error": "当前没有在跑"}
    _WECHAT_RUN["stop"] = True
    _WECHAT_RUN["paused"] = False
    log_event("warn", "跟随交流收到停止指令，当前这位处理完就收尾")
    return {"ok": True, "run": _wechat_run_snapshot()}


def _wechat_clear() -> dict[str, Any]:
    """清空名单：表格缓存、进度、删除标记、运行日志一起归零。"""
    if _WECHAT_RUN.get("running"):
        return {"ok": False, "error": "正在跑，先停下再清空"}
    result = wechat_run.clear_all(ROOT)
    log_event("warn", "已清空跟随交流名单，进度归零")
    return result


def _wechat_start(state: _RunState, body: dict[str, Any]) -> dict[str, Any]:
    """开一批跟随交流。和「收取简历」互斥，两边不会同时动浏览器。"""
    if _WECHAT_RUN.get("running"):
        return {"ok": False, "error": "上一批还没跑完"}
    if state.snapshot().get("running"):
        return {"ok": False, "error": "收取简历正在跑，先停它再跟进"}
    if not wechat_followup.load_config(ROOT).get("messages"):
        return {"ok": False, "error": "还没有话术，先在页面上写一条"}
    try:
        limit = max(1, min(50, int(body.get("limit") or 5)))
    except (TypeError, ValueError):
        limit = 5
    # 页面上填的间隔跟着这一批走，省得还要单独点一次保存。
    gap = body.get("gap_seconds")
    if isinstance(gap, (list, tuple)) and len(gap) == 2:
        try:
            low, high = int(gap[0]), int(gap[1])
        except (TypeError, ValueError):
            low = high = 0
        if low and high:
            wechat_followup.save_config(ROOT, {"gap_seconds": [low, high]})
    browser, _endpoint = _find_browser()
    if browser is None:
        return {"ok": False, "error": "专用浏览器没连上，先在 BOSS 页面登录"}

    _WECHAT_RUN.update(
        {"running": True, "paused": False, "stop": False, "limit": limit, "done": 0, "error": "", "last": ""}
    )
    threading.Thread(target=_wechat_worker, args=(browser, limit), daemon=True).start()
    log_event("info", f"跟随交流开始：本批最多 {limit} 人")
    return {"ok": True, "limit": limit}


def _wechat_worker(browser: Any, limit: int) -> None:
    try:
        result = wechat_run.run_batch(
            ROOT,
            browser,
            limit=limit,
            on_step=_wechat_step,
            should_pause=lambda: bool(_WECHAT_RUN.get("paused")),
            should_stop=lambda: bool(_WECHAT_RUN.get("stop")),
        )
        if result.get("stopped"):
            log_event("warn", f"跟随交流已停止：本批发出去 {result.get('ran', 0)} 人")
        else:
            log_event("success", f"跟随交流结束：本批发了 {result.get('ran', 0)} 人")
    except Exception as exc:  # noqa: BLE001 - 后台线程出错必须留痕
        _WECHAT_RUN["error"] = f"{type(exc).__name__}: {exc}"
        log_event("error", f"跟随交流中断：{exc}")
    finally:
        _WECHAT_RUN.update({"running": False, "paused": False, "stop": False})


#: 运行时状态码 → 人话。日志里直接给中文，省得对着状态码猜。
_WECHAT_STATE_LABELS = {
    "not_found": "微信里搜不到这个人",
    "search_unavailable": "搜索框没打开",
    "duplicate_in_search": "搜到多个同名，没敢点",
    "header_mismatch": "点开后聊天标题对不上",
    "editor_not_found": "输入框没找到",
    "editor_not_empty": "输入框里还有草稿",
    "fill_failed": "话术没填进去",
    "send_failed": "发送失败",
    "button_not_found": "换微信按钮没找到",
    "confirm_not_found": "确认弹窗没出现",
    "not_confirmed": "换微信没确认成功",
    "not_in_list": "会话列表里没有",
}


def _wechat_step(item: dict[str, Any]) -> None:
    _WECHAT_RUN["done"] = int(_WECHAT_RUN.get("done") or 0) + 1
    _WECHAT_RUN["last"] = str(item.get("name") or "")
    name = item.get("name")
    state = str(item.get("state") or "")
    label = _WECHAT_STATE_LABELS.get(state, state)
    if item.get("sent"):
        tail = "，已请求交换微信" if item.get("swapped") else f"，换微信没成功（{label}）"
        gap = item.get("next_gap")
        wait = f"，{gap} 秒后继续" if gap else ""
        log_event("info", f"跟随交流：{name} 话术已发{tail}{wait}")
    else:
        log_event("warn", f"跟随交流：{name} 没发出去（{label}）")


def _start_run(state: _RunState, body: dict[str, Any]) -> dict[str, Any]:
    raw_config = body.get("config")
    config = raw_config if isinstance(raw_config, dict) else {}
    # 普通模式只看关键词，不产出审核表；AI 模式才需要人工复核清单。
    mode = str(config.get("mode") or body.get("mode") or "ai").strip().lower()
    if mode not in ("simple", "ai"):
        mode = "ai"
    # 简易模式恒不问人（它只看关键词，不产出「需要你判断」的结论）；
    # AI 模式才看招聘端人工审核开关；求职端不使用此等待逻辑。
    review_settings = review_config.load(ROOT)
    review_on = review_config.should_wait(mode, review_settings, "recruit")
    with state.lock:
        if state.running:
            return {"ok": False, "error": "上一轮还没结束"}
        if _WECHAT_RUN.get("running"):
            return {"ok": False, "error": "跟随交流在跑，等它跑完再收取简历"}
        state.running = True
        state.run_state = "running"
        state.stop_requested = False
        state.error = ""
        state.summary = ""
        state.records = []
        state.done = 0
        state.demo = bool(body.get("demo"))
        state.mode = mode
        state.review_enabled = review_on
        state.review.reset()
        state.started_at = time.time()
        state.finished_at = 0.0

    # 控制台把整份配置一起提交；先落盘再开跑，这样"点了开始"和"配置生效"是同一刻。
    if config:
        try:
            _save_from_console(config)
        except (ValueError, TypeError, OSError) as exc:
            with state.lock:
                state.running = False
                state.run_state = "idle"
            return {"ok": False, "error": f"配置未保存：{exc}"}

    demo = bool(body.get("demo"))
    try:
        limit = int(body.get("limit") or (config or {}).get("roundSize") or 10)
    except (TypeError, ValueError):
        limit = 10
    limit = max(1, min(limit, 100))
    with state.lock:
        state.total = limit

    mode_label = "简易模式（只看关键词）" if mode == "simple" else "AI 模式"
    log_event(
        "info",
        f"开始运行：本轮目标 {limit} 个招呼 · {mode_label}{'（模拟数据）' if demo else ''}",
    )
    if mode == "ai":
        log_event(
            "info",
            "人工审核：不确定的候选人会弹窗等你确认"
            if review_on
            else "人工审核已关闭：不确定的候选人只记录，不打招呼",
        )
    thread = threading.Thread(
        target=_run_worker, args=(state, limit, demo, mode), daemon=True
    )
    thread.start()
    return {"ok": True, "limit": limit, "demo": demo, "mode": mode}


def _save_from_console(config: dict[str, Any]) -> None:
    """把控制台 collectConfig() 的结果映射到现有配置文件。"""
    payload: dict[str, Any] = {}
    simple = str(config.get("mode") or "").strip().lower() == "simple"
    requirements = str(config.get("requirements") or "").strip()
    # 简易模式不展示、也不使用 JD；即使前端把上次的值一起传上来，也不落盘，
    # 免得把 AI 模式里精心写的岗位要求悄悄覆盖成空/旧文本。
    if requirements and not simple:
        payload["job_requirements"] = requirements
    skills = _string_list(config.get("skills"))
    majors = _string_list(config.get("majors"))
    educations = _string_list(config.get("education"))
    skills_on = bool(config.get("skillsEnabled", True))
    majors_on = bool(config.get("majorsEnabled", True))
    educations_on = bool(config.get("educationsEnabled", True))
    # 卡片预筛只认「启用中」的栏：停用后不该再拿这些词去挡卡片。
    # 关键词本身仍然存在 target_filters 里，下次打开页面还在。
    if "skills" in config:
        payload["keywords"] = skills if skills_on else []
    if "majors" in config:
        payload["major_keywords"] = majors if majors_on else []
    # 自定义筛选项：每组都必须命中，空组直接丢掉。
    extras = []
    for item in config.get("extraFilters") or []:
        if not isinstance(item, dict):
            continue
        keywords = _string_list(item.get("keywords"))
        if keywords:
            extras.append({
                "name": str(item.get("name") or "").strip(),
                "keywords": keywords,
                "enabled": bool(item.get("enabled", True)),
            })
    # 三栏 + 自定义项都是硬门禁：页面提交什么就存什么，清空表示该栏不限制。
    if any(key in config for key in ("skills", "majors", "education", "extraFilters")):
        payload["target_filters"] = {
            "skills": skills,
            "majors": majors,
            "educations": educations,
            "extra": extras,
            "skills_enabled": skills_on,
            "majors_enabled": majors_on,
            "educations_enabled": educations_on,
        }
    if "schoolTiers" in config:
        from .school_match import normalize_tier

        tiers: list[str] = []
        for item in _string_list(config["schoolTiers"]):
            key = normalize_tier(item)
            if key and key not in tiers:
                tiers.append(key)
        # 开关关掉时保留档位，只是不生效；空数组 = 页面选了「无」。
        payload["school_gate"] = {
            "enabled": bool(tiers) and bool(config.get("schoolEnabled", True)),
            "tiers": tiers,
        }
    if "skipColleague" in config:
        payload["skip_colleague"] = bool(config["skipColleague"])
    # 「本轮人数」就是本轮最多发几个招呼：不再单独设发送上限。
    if "roundSize" in config:
        try:
            payload["max_greet"] = int(config["roundSize"])
        except (TypeError, ValueError):
            pass
    if "followupEnabled" in config:
        payload["followup_enabled"] = bool(config["followupEnabled"])
        payload["followup_message"] = str(config.get("followup") or "")
    if payload:
        _save_payload(payload)


def _apply_mode_to_greet_policy(
    mode: str, detail_config: Any
) -> Any:
    """简易模式没有 AI 参与，就别再要求「必须等到 AI 结论」。

    否则 ``require_ai`` 会把它认为的 PASS 全部压成待发状态，永远发不出去。
    AI 模式保持原样：没有 AI 结论仍然不发。
    """
    if mode != "simple" or not detail_config.auto_greet.require_ai:
        return detail_config
    from dataclasses import replace

    return replace(
        detail_config,
        auto_greet=replace(detail_config.auto_greet, require_ai=False),
    )


def _seen_retention_days() -> int:
    """已看过记录保留几天。它的唯一用途是断点续跑，过期即清。"""
    try:
        raw = json.loads(
            (ROOT / "config" / "detail_screening.json").read_text(encoding="utf-8")
        )
        return max(1, min(int(raw.get("seen_retention_days", 14) or 14), 90))
    except (OSError, ValueError, TypeError):
        return 14


def _queue_keep_rows() -> int:
    try:
        raw = json.loads(
            (ROOT / "config" / "detail_screening.json").read_text(encoding="utf-8")
        )
        return max(20, min(int(raw.get("review_queue_keep", QUEUE_KEEP_ROWS) or QUEUE_KEEP_ROWS), 5000))
    except (OSError, ValueError, TypeError):
        return QUEUE_KEEP_ROWS


def _review_timeout_seconds() -> float:
    """REVIEW 等人多久，超时自动下一位。默认 30 秒。"""
    try:
        raw = json.loads(
            (ROOT / "config" / "detail_screening.json").read_text(encoding="utf-8")
        )
        value = float(raw.get("review_timeout_seconds", 30) or 30)
    except (OSError, ValueError, TypeError):
        value = 30.0
    return max(3.0, min(value, 600.0))


class _RunStopped(Exception):
    """用户点了「退出」：从 on_record 里抛出去，让流程尽快收尾。"""


def _ai_wait_seconds() -> float:
    """本地初筛通过后，原地等 AI 结论多久。0 = 不等（默认）。

    没有 AI 消费者在跑的时候开启它，每份简历都会干等到超时，所以默认关闭；
    接上 ai-worker 之后把它设成 120 左右才是这个流程该有的样子。
    """
    try:
        raw = json.loads(
            (ROOT / "config" / "detail_screening.json").read_text(encoding="utf-8")
        )
        value = float(raw.get("ai_wait_seconds", 0) or 0)
    except (OSError, ValueError, TypeError):
        value = 0.0
    return max(0.0, min(value, 900.0))


RECOMMEND_URL = "https://www.zhipin.com/web/chat/recommend"


def _open_in_dedicated_browser() -> dict[str, Any]:
    """在**专用** Edge 里打开牛人推荐页，并把它切到前台。

    网页里的 <a href> 只会用系统默认浏览器，不是脚本要操作的那个实例，
    所以按钮改成调这个接口，由后端自己导航 + 聚焦。
    """
    browser, _endpoint = _find_browser(force=True)
    launched = False
    if browser is None:
        browser, mode = prepare_session(load_browser_config(ROOT / "config.json"))
        launched = True
        log_event("info", f"专用浏览器已启动（{mode}）")
        deadline = time.monotonic() + 10
        while time.monotonic() < deadline and not _page_hint(browser):
            time.sleep(0.5)

    from .live_boss import _CdpWebSocket, _page_websocket_url

    last_error = ""
    for _ in range(6):
        try:
            ws_url, current = _page_websocket_url(browser)
        except Exception as exc:  # noqa: BLE001 - 页面还没起来，稍等再试
            last_error = str(exc)
            time.sleep(1.0)
            continue
        cdp = _CdpWebSocket(ws_url)
        try:
            if "/web/chat/recommend" not in current:
                cdp.call("Page.navigate", {"url": RECOMMEND_URL})
                time.sleep(1.5)
            cdp.call("Page.bringToFront", {})
        finally:
            cdp.close()
        log_event("info", "已在专用浏览器打开牛人推荐页")
        return {"ok": True, "launched": launched, "url": RECOMMEND_URL}
    return {
        "ok": False,
        "launched": launched,
        "error": last_error or "专用浏览器里没有可用的 BOSS 页面，请先手动打开一次",
    }


#: 「打开原页」要落到**应聘专用**浏览器上。招聘端 9260 和它用的是两个
#: profile、两个账号，在那边打开岗位页等于用错身份；页面里的
#: <a target="_blank"> 更糟——走系统默认浏览器，连登录态都没有。
JOB_SEEKER_ENDPOINT = "http://127.0.0.1:9238"
_LOOPBACK_OPENER = build_opener(ProxyHandler({}))

#: 求职页地址。和 tools/launch_job_seeker.py 里的 START_URL 保持一致——
#: 那个脚本负责「起浏览器」，这里负责「切到这一页」。
JOB_SEEKER_START_URL = "https://www.zhipin.com/web/geek/job"

#: 各平台的求职者入口。「打开应聘页」按抓取条件里选的平台跳对应的站。
#: 只有 boss 接了自动化，其余先打开首页——切过去登录、看一眼还是用得上的。
PLATFORM_HOME_URLS = {
    "boss": JOB_SEEKER_START_URL,
    "zhilian": "https://www.zhaopin.com/jobs/",
    "liepin": "https://www.liepin.com/zhaopin/",
    "qiancheng": "https://we.51job.com/pc/my/myjob",
}

#: 投递进程的状态和停止标记。脚本写在 data/ 下，页面和接口都读同一份。
DELIVER_STATE_PATH = ROOT / "data" / "deliver_run.json"
DELIVER_STOP_PATH = ROOT / "data" / "deliver_stop.flag"
_DELIVER_PROC: subprocess.Popen | None = None
_DELIVER_START_LOCK = threading.Lock()


def _job_resume_scope(job: dict[str, Any], current_id: str) -> dict[str, Any]:
    assessed_id = job.get("resume_analysis_id")
    scope = "unknown"
    if assessed_id:
        scope = "current" if assessed_id == current_id else "previous"
    return {**job, "resume_scope": scope}


def _deliver_state() -> dict[str, Any]:
    try:
        state = json.loads(DELIVER_STATE_PATH.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        state = {"running": False}
    alive = _DELIVER_PROC is not None and _DELIVER_PROC.poll() is None
    latest = deliver_workflow.get_run(ROOT, include_context=False)
    if latest and (
        latest["status"] in deliver_workflow.ACTIVE_STATUSES
        or state.get("run_id") == latest["run_id"]
        or latest["created_at"] >= state.get("updated_at", 0)
    ):
        status = latest["status"]
        if state.get("run_id") != latest["run_id"]:
            state = {}
        state.update(run_id=latest["run_id"], status=status, running=status in deliver_workflow.ACTIVE_STATUSES)
        if latest["mode"]:
            state["mode"] = latest["mode"]
        if latest["error"]:
            state["error"] = latest["error"]
        task_id = (state.get("current") or {}).get("task_id")
        if state["running"] and task_id:
            task = job_tasks.get(ROOT, task_id)
            if task and task["status"] == "judging":
                state["agent_status"] = "working"
            elif task and task["status"] == "waiting":
                state["agent_status"] = "waiting"
        elif status == "starting":
            state["agent_status"] = "waiting"
        return state
    if not alive and state.get("running"):
        # 进程没了但文件还写着 running：多半是被强杀的，别让页面一直转。
        state["running"] = False
        state["error"] = state.get("error") or "投递进程已退出，没留下原因"
    return state


def _start_deliver(body: dict[str, Any]) -> dict[str, Any]:
    """起一个投递进程。一次只允许一个，避免两轮同时抢浏览器。"""
    with _DELIVER_START_LOCK:
        city = str(deliver_config.load(ROOT).get("city") or "").strip()
        if not city:
            # 城市不预填：没有城市就搜不出目标岗位，宁可拦住说清楚。
            return {"ok": False, "error": "还没填城市：先在上面「城市」里填一个（如：北京），再开始抓取。"}
        return _launch_deliver(body)


def _start_job_review(body: dict[str, Any]) -> dict[str, Any]:
    job_id, analysis_id = body.get("job_id"), body.get("analysis_id")
    if not isinstance(job_id, str) or not job_id.strip():
        return {"ok": False, "error": "请选择要重新判定的岗位。"}
    if not isinstance(analysis_id, str) or not analysis_id.strip():
        return {"ok": False, "error": "请先确认当前简历的分析结果。"}
    job_id, analysis_id = job_id.strip(), analysis_id.strip()
    with _DELIVER_START_LOCK:
        job = job_store.get(ROOT, job_id)
        if job is None:
            return {"ok": False, "error": "找不到这个岗位。"}
        if not (job.get("job_url") or "").strip():
            return {"ok": False, "error": "这个岗位没有原始链接，无法读取当前 JD。"}
        if AnalysisStore(ROOT).current_id() != analysis_id:
            return {"ok": False, "error": "请使用当前已确认的简历。"}
        return _launch_deliver({"analysis_id": analysis_id, "limit": 1}, review_job_id=job_id)


def _watch_deliver_exit(proc: subprocess.Popen, run_id: str) -> None:
    exit_code = proc.wait()
    deliver_workflow.finish_run(ROOT, run_id, "failed", f"判岗进程提前退出（退出码 {exit_code}）。")


def _launch_deliver(body: dict[str, Any], *, review_job_id: str | None = None) -> dict[str, Any]:
    global _DELIVER_PROC
    if _DELIVER_PROC is not None and _DELIVER_PROC.poll() is None:
        return {"ok": False, "error": "上一轮投递还没结束"}
    saved_config = deliver_config.load(ROOT)
    eligible_target = None if review_job_id is not None else body.get("eligible_target", saved_config["batch_limit"])
    if review_job_id is None and (type(eligible_target) is not int or not 1 <= eligible_target <= 50):
        return {"ok": False, "error": "每次上限需要是 1 到 50 的整数"}
    default_limit = 1 if review_job_id is not None else 70
    try:
        limit = int(body.get("limit") or default_limit)
    except (TypeError, ValueError):
        limit = default_limit
    limit = max(1, min(limit, 70))
    try:
        timeout = job_tasks.normalize_wait_timeout(body.get("timeout"))
    except ValueError as exc:
        return {"ok": False, "error": str(exc)}
    try:
        if "auto_send_levels" in body:
            if body["auto_send_levels"] is None:
                raise ValueError("本轮发送类型必须是数组，暂不自动发送请传空数组。")
            send_levels = deliver_config.send_levels_for_run({}, selected=body["auto_send_levels"])
        else:
            send_levels = deliver_config.send_levels_for_run(
                saved_config, send=bool(body.get("send")),
            )
    except ValueError as exc:
        return {"ok": False, "error": str(exc)}
    # 单岗复评只更新判断，不能因为已保存发送选项而发出首次沟通。
    if review_job_id is not None:
        send_levels = []
    send = bool(send_levels)

    env = dict(os.environ)
    env["PYTHONPATH"] = str(ROOT / "src")
    command = [
        sys.executable,
        str(ROOT / "tools" / "deliver_run.py"),
        "--limit", str(limit),
        "--timeout", str(timeout),
        "--auto-send-levels", json.dumps(send_levels),
    ]
    if eligible_target is not None:
        command.extend(["--eligible-target", str(eligible_target)])
    if send:
        command.append("--send")
    run = None
    if "analysis_id" in body:
        analysis_id = body["analysis_id"]
        if not isinstance(analysis_id, str) or not analysis_id.strip():
            return {"ok": False, "error": "请先在网页确认简历方向和关键词。"}
        try:
            run = deliver_workflow.create_run(
                ROOT, analysis_id.strip(), require_directions=review_job_id is None,
                mode="review" if review_job_id is not None else "delivery", summary_target=eligible_target,
                auto_send_levels=send_levels,
            )
        except KeyError:
            return {"ok": False, "error": "找不到这份简历分析，请重新选择简历。"}
        except (OSError, ValueError) as exc:
            return {"ok": False, "error": str(exc)}
        command.extend(["--run-id", run["run_id"]])
    elif _deliver_state().get("running"):
        return {"ok": False, "error": "上一轮投递还没结束"}
    elif AnalysisStore(ROOT).has_open_direction_review():
        return {"ok": False, "error": "请先在网页完成新增技能的方向复核。"}
    if review_job_id is not None:
        command.extend(["--review-job-id", review_job_id])
    try:
        DELIVER_STOP_PATH.unlink()
    except OSError:
        pass
    try:
        proc = subprocess.Popen(
            command,
            cwd=str(ROOT),
            env=env,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
    except OSError as exc:
        if run:
            deliver_workflow.finish_run(ROOT, run["run_id"], "failed", str(exc))
        return {"ok": False, "error": f"投递进程没起来：{exc}"}
    _DELIVER_PROC = proc
    response = {"ok": True, "pid": proc.pid, "limit": limit, "send": send,
                "auto_send_levels": send_levels}
    if run:
        response.update(run_id=run["run_id"], status="starting")
        threading.Thread(target=_watch_deliver_exit, args=(proc, run["run_id"]), daemon=True).start()
    if review_job_id is not None:
        response.update(mode="review", review_job_id=review_job_id)
        log_event("info", "开始重新判定历史岗位")
        return response
    count_note = f"最多 {limit} 个"
    if eligible_target is not None:
        response["eligible_target"] = eligible_target
        count_note = f"每次目标 {eligible_target} 个，整轮最多判定 {limit} 个"
    log_event("info", f"开始抓取岗位：{count_note}，{'会发消息' if send else '只判不发'}")
    return response


def _stop_deliver() -> dict[str, Any]:
    with _DELIVER_START_LOCK:
        alive = _DELIVER_PROC is not None and _DELIVER_PROC.poll() is None
        if not alive and not _deliver_state().get("running"):
            return {"ok": False, "error": "当前没有在跑"}
        try:
            DELIVER_STOP_PATH.parent.mkdir(parents=True, exist_ok=True)
            DELIVER_STOP_PATH.write_text("stop", encoding="utf-8")
        except OSError as exc:
            return {"ok": False, "error": f"停止标记没写进去：{exc}"}
    log_event("warn", "已请求停止投递，等这一条收尾")
    return {"ok": True}


def _job_seeker_pages() -> list[dict[str, Any]]:
    """读应聘端浏览器的标签页列表；没开就返回空。"""
    try:
        with _LOOPBACK_OPENER.open(JOB_SEEKER_ENDPOINT + "/json/list", timeout=3) as resp:
            pages = json.load(resp)
    except (OSError, ValueError):
        return []
    return [item for item in pages if isinstance(item, dict) and item.get("type") == "page"]


def _open_in_job_seeker_browser(url: str) -> dict[str, Any]:
    """在应聘专用 Edge 另开岗位原页，保留正在抓取的搜索标签。"""
    parsed = urlparse(str(url or "").strip())
    host = (parsed.hostname or "").lower()
    if parsed.scheme != "https" or not any(
        host == site or host.endswith("." + site) for site in _JOB_PLATFORM_SITES
    ):
        raise ValueError("只允许打开 BOSS直聘、智联招聘、猎聘或前程无忧的链接")
    if not parsed.path or parsed.path == "/":
        raise ValueError("链接缺少岗位路径")

    try:
        with _LOOPBACK_OPENER.open(JOB_SEEKER_ENDPOINT + "/json/version", timeout=3) as resp:
            browser = json.load(resp)
    except (OSError, ValueError):
        browser = {}
    ws_url = browser.get("webSocketDebuggerUrl") if isinstance(browser, dict) else None
    if not ws_url:
        return {
            "ok": False,
            "error": "应聘专用浏览器没开。先启动「打开应聘浏览器」并登录，再点。",
        }
    from .live_boss import _CdpWebSocket

    cdp = _CdpWebSocket(ws_url)
    try:
        target = cdp.call("Target.createTarget", {"url": parsed.geturl()})
        cdp.call("Target.activateTarget", {"targetId": target["targetId"]})
    finally:
        cdp.close()
    log_event("info", "已在应聘专用浏览器打开岗位页")
    return {"ok": True, "url": parsed.geturl()}


def _launch_job_seeker_browser(url: str | None = None) -> bool:
    """拉起应聘专用 Edge（端口 9238、独立 profile）。

    复用 ``tools/launch_job_seeker.py``：子进程脱离、等调试端口就绪这些
    麻烦事它已经处理过，这里不再抄一遍参数。``url`` 是首次打开的页面——
    只选了前程无忧时如果还按默认的 BOSS 首页起，用户会看到两个站都开了。
    """
    script = ROOT / "tools" / "launch_job_seeker.py"
    if not script.exists():
        return False
    command = [sys.executable, str(script)]
    if url:
        command += ["--url", url]
    try:
        finished = subprocess.run(
            command,
            cwd=str(ROOT),
            capture_output=True,
            text=True,
            timeout=40,
        )
    except (OSError, subprocess.SubprocessError):
        return False
    return finished.returncode == 0


def _platform_url(platform: str) -> str | None:
    """平台标识 → 求职页地址。不认识就返回 None，别乱跳。"""
    return PLATFORM_HOME_URLS.get(str(platform or "").strip().lower())


def _site_of(host: str) -> str:
    """粗略的「同一个站」：取域名最后两段。

    登录页往往在别的子域——login.zhipin.com、login.51job.com、passport.zhaopin.com。
    按主机名逐字比会把它们当成两个站，于是明明已经开着了又新开一个标签。
    这几个站都是 .com 下的二级域，取后两段够用。
    """
    parts = [part for part in str(host or "").split(".") if part]
    return ".".join(parts[-2:]) if len(parts) >= 2 else str(host or "")


#: 四家招聘站的站点名，用来判断某个标签是不是招聘页。
_JOB_PLATFORM_SITES = {_site_of(urlparse(link).hostname or "") for link in PLATFORM_HOME_URLS.values()}


def _on_platform(url: str, platform: str) -> bool:
    """这个标签是不是已经停在目标平台上。

    BOSS 要看路径：停在首页也是 zhipin.com，但自动化要的是求职页。
    其余平台没有自动化，同一个站就算到了（登录页也算）。
    """
    current = urlparse(str(url or ""))
    target = urlparse(_platform_url(platform) or "")
    if not current.hostname or _site_of(current.hostname) != _site_of(target.hostname):
        return False
    if platform == "boss":
        return "/web/geek/" in str(url or "")
    return True


def _same_platform_host(url: str, platform: str) -> bool:
    """同一个站点的任意页面（含登录子域）。只用来决定「就地跳」还是「新开标签」。"""
    current = urlparse(str(url or "")).hostname or ""
    target = urlparse(_platform_url(platform) or "").hostname or ""
    if not current or not target:
        return False
    return _site_of(current) == _site_of(target)


def _clean_platform_args(raw: str | list[str] | tuple[str, ...]) -> tuple[list[str], str | None]:
    """接口传来的平台参数 → 去重后的列表。有不认识的就直接报错，别乱跳站。"""
    items = [raw] if isinstance(raw, str) else list(raw or [])
    keys: list[str] = []
    for item in items:
        key = str(item or "").strip().lower()
        if key not in deliver_config.VALID_PLATFORMS:
            return [], f"不认识的平台：{item}"
        if key not in keys:
            keys.append(key)
    return (keys or ["boss"]), None


def _create_job_seeker_tab(url: str) -> bool:
    """在应聘专用浏览器里新开一个标签（浏览器层面，不动已有标签）。"""
    try:
        with _LOOPBACK_OPENER.open(JOB_SEEKER_ENDPOINT + "/json/version", timeout=3) as resp:
            browser = json.load(resp)
    except (OSError, ValueError):
        return False
    ws_url = str((browser or {}).get("webSocketDebuggerUrl") or "") if isinstance(browser, dict) else ""
    if not ws_url:
        return False
    from .live_boss import _CdpWebSocket

    cdp = _CdpWebSocket(ws_url)
    try:
        created = cdp.call("Target.createTarget", {"url": url})
    finally:
        cdp.close()
    return bool((created or {}).get("targetId"))


def _close_job_seeker_target(target_id: str) -> bool:
    """浏览器层面关掉一个标签；标签里的页面卡住也关得掉。"""
    if not target_id:
        return False
    try:
        with _LOOPBACK_OPENER.open(JOB_SEEKER_ENDPOINT + "/json/version", timeout=3) as resp:
            browser = json.load(resp)
    except (OSError, ValueError):
        return False
    ws_url = str((browser or {}).get("webSocketDebuggerUrl") or "") if isinstance(browser, dict) else ""
    if not ws_url:
        return False
    from .live_boss import _CdpWebSocket

    cdp = _CdpWebSocket(ws_url)
    try:
        cdp.call("Target.closeTarget", {"targetId": target_id})
    except Exception:  # noqa: BLE001 - 关不掉不该影响打开流程
        return False
    finally:
        cdp.close()
    return True


def _is_job_platform_page(url: str) -> bool:
    """这个标签是不是停在四家招聘站之一。"""
    return _site_of(urlparse(url).hostname or "") in _JOB_PLATFORM_SITES


def _close_extra_platform_tabs(key: str) -> int:
    """只留一个招聘页：别的招聘站标签、以及同一站的重复标签都关掉。

    单选之后保留别的平台只会让人以为「我选的没生效」。
    非招聘站的标签不动（可能是用户自己在看的页面）。
    """
    kept = False
    closed = 0
    for item in _job_seeker_pages():
        url = str(item.get("url") or "")
        if not _is_job_platform_page(url):
            continue
        if not kept and _same_platform_host(url, key):
            kept = True
            continue
        if _close_job_seeker_target(str(item.get("id") or "")):
            closed += 1
    return closed


def _open_job_seeker_home(platform: str | list[str] = "boss") -> dict[str, Any]:
    """「打开应聘页」：只维护一个招聘页——选哪个平台，那一页就跳到哪个平台。

    以前每次点都新开标签，点几次就攒出一排 BOSS/前程/猎聘；
    单选之后没必要这样：同一个页面就地跳，跳完把别的招聘站标签收掉，
    点十次也只有一个页面。登录态不管——没登录就停在那儿让人自己扫。
    """
    keys, error = _clean_platform_args(platform)
    if error:
        return {"ok": False, "error": error}
    # 单选：只认第一个，后面的直接忽略。
    key = keys[0]
    target = _platform_url(key)

    # 投递跑着的时候切走，脚本手里的页面就没了，下一轮必然报错。
    if _deliver_state().get("running"):
        return {"ok": False, "error": "投递正在跑，先停止再切平台"}

    started = False
    pages = [item for item in _job_seeker_pages() if item.get("webSocketDebuggerUrl")]
    if not pages:
        # Edge 可能只剩后台 target；启动器见端口还在便直接返回，不会补开页面。
        if not _create_job_seeker_tab(target):
            if not _launch_job_seeker_browser(target):
                return {
                    "ok": False,
                    "error": "应聘专用浏览器没起来，可以手动跑 python tools\\launch_job_seeker.py",
                }
            started = True
        deadline = time.monotonic() + 12
        while time.monotonic() < deadline:
            pages = [item for item in _job_seeker_pages() if item.get("webSocketDebuggerUrl")]
            if pages:
                break
            time.sleep(0.4)
    if not pages:
        return {"ok": False, "error": "浏览器起来了但读不到页面，可能被安全软件拦了"}

    from .live_boss import _CdpWebSocket

    def goto(page: dict[str, Any], url: str) -> None:
        cdp = _CdpWebSocket(page["webSocketDebuggerUrl"])
        try:
            cdp.call("Page.navigate", {"url": url})
        finally:
            cdp.close()

    action = "reused"
    # 已经停在目标平台就不用动它（BOSS 要看是不是求职页，首页仍要跳一下）。
    page = next((item for item in pages if _on_platform(str(item.get("url") or ""), key)), None)
    if page is None:
        # 同一个站的不同页面、或者别的招聘站，都就地跳过去，别再多开标签。
        page = next((item for item in pages if _same_platform_host(str(item.get("url") or ""), key)), None)
        if page is None:
            page = next((item for item in pages if _is_job_platform_page(str(item.get("url") or ""))), None)
        if page is None:
            page = next((item for item in pages if str(item.get("url") or "") in ("", "about:blank")), None)
        if page is not None:
            goto(page, target)
            action = "moved"
        elif _create_job_seeker_tab(target):
            action = "opened"
        else:
            return {"ok": False, "error": "浏览器在，但开不了新标签（调试端口没响应）"}

    # 一个平台只留一个页面：别的招聘站、以及重复的同站标签都收掉。
    closed = _close_extra_platform_tabs(key)
    if started:
        # 崩溃恢复的标签有时慢半拍才出现，开完再扫一遍。
        time.sleep(0.8)
        closed += _close_extra_platform_tabs(key)

    # 前台切到这一页，让用户看到自己刚选的平台。
    focus = next(
        (item for item in _job_seeker_pages() if _same_platform_host(str(item.get("url") or ""), key)),
        None,
    )
    if focus and focus.get("webSocketDebuggerUrl"):
        try:
            cdp = _CdpWebSocket(focus["webSocketDebuggerUrl"])
            try:
                cdp.call("Page.bringToFront", {})
            finally:
                cdp.close()
        except Exception:  # noqa: BLE001 - 切前台失败不影响已经打开的页面
            pass

    name = deliver_config.PLATFORM_LABELS.get(key, key)
    verb = {"reused": "已切到", "moved": "已跳到", "opened": "已打开"}[action]
    log_event(
        "info",
        f"应聘专用浏览器{verb}：{name}"
        + ("（本次新启动）" if started else "")
        + (f"（顺手关掉 {closed} 个多余招聘标签）" if closed else ""),
    )
    return {
        "ok": True,
        "started": started,
        "platform": key,
        "platforms": [key],
        "opened": [key] if action == "opened" else [],
        "reused": [key] if action == "reused" else [],
        "moved": [key] if action == "moved" else [],
        "closed": closed,
        "url": target,
    }


def _focus(cdp_url: str) -> None:
    """把专用浏览器窗口切到前台，方便用户看着脚本操作。"""
    from .live_boss import _CdpWebSocket

    try:
        cdp = _CdpWebSocket(cdp_url)
        try:
            cdp.call("Page.bringToFront", {})
        finally:
            cdp.close()
    except Exception:  # noqa: BLE001 - 聚焦失败不影响主流程
        pass


def _ensure_recommend_page(browser: Any) -> None:
    """开始前把专用浏览器切到牛人推荐页。

    浏览器停在首页或别的频道时，卡片选择器一个都匹配不到，用户看到的就是
    「点了开始但什么都没发生」。这里主动跳一次，跳不过去才报错。
    """
    from .live_boss import _CdpWebSocket, _page_websocket_url

    ws_url, current = _page_websocket_url(browser)
    if "/web/chat/recommend" in current:
        _focus(cdp_url=ws_url)
        return
    log_event("info", f"当前页面不是牛人列表（{current[:60]}），正在切换…")
    cdp = _CdpWebSocket(ws_url)
    try:
        cdp.call("Page.navigate", {"url": RECOMMEND_URL})
    finally:
        cdp.close()
    deadline = time.monotonic() + 15
    while time.monotonic() < deadline:
        time.sleep(0.5)
        if "/web/chat/recommend" in _page_hint(browser):
            time.sleep(2.0)  # 等列表渲染出卡片
            log_event("info", "已切换到牛人推荐页")
            _focus(cdp_url=ws_url)
            return
    raise RuntimeError(
        "没能自动切换到 BOSS 牛人推荐页，请在该浏览器里手动打开一次「推荐」页面再试。"
    )


def _masked_name(name: str) -> bool:
    """「测试癸」「测试乙」这种是 BOSS 的脱敏名，姓名搜不准。"""
    return name.strip().endswith(("先生", "女士", "小姐"))


def _wechat_match(body: dict[str, Any]) -> dict[str, Any]:
    """把表格里的姓名对到本地记录里的候选人。

    纯离线：只读 csv / xlsx 和本地数据库，不碰浏览器。所以随便跑，跑多少次都
    不会影响正在进行的筛选任务，也没有风控风险。
    """
    raw_path = str(body.get("path") or "").strip().strip('"').strip("'")
    if not raw_path:
        return {"ok": False, "error": "请先填表格路径"}

    path, searched = contact_matcher.resolve_table(raw_path, ROOT)
    if path is None:
        places = "、".join(str(item) for item in searched[:4]) if searched else ""
        hint = f"找不到「{raw_path}」。"
        if places:
            hint += f"我找过：{places}…；也可以直接填完整路径。"
        return {"ok": False, "error": hint}

    if path.suffix.lower() not in (".csv", ".txt", ".xlsx", ".xlsm", ".xls"):
        return {"ok": False, "error": f"不支持 {path.suffix} 格式，请用 csv / xlsx"}

    parsed = contact_matcher.parse_table(path)
    if not parsed.names:
        return {
            "ok": False,
            "resolved": str(path),
            "error": parsed.note or "没读到姓名，检查一下表格",
        }

    # 名单就是表格本身：姓名 + 手机号，不再查本地库。
    # 重名同名的人在这里一视同仁，运行时按姓名和手机号去 BOSS 里找。
    rows: list[dict[str, str]] = []
    seen: set[str] = set()
    for name in parsed.names:
        if name in seen:
            continue
        seen.add(name)
        rows.append(
            {
                "raw": name,
                "name": name,
                "phone": parsed.phones.get(name, ""),
                "note": "BOSS 脱敏名，按手机号找" if _masked_name(name) else "",
            }
        )

    wechat_run.save_rows(
        ROOT,
        {"file": path.name, "path": str(path), "sheet": parsed.sheet, "rows": rows},
    )

    matched = len(rows)
    # 手动删掉的人不再计入总数，页面上「剩余」要跟着变小。
    skipped = set(wechat_run.load_skipped(ROOT))
    total = max(0, matched - sum(1 for row in rows if row["raw"] in skipped))
    # 重新读表不该把「已发过的人」清空，否则进度会倒退。
    _closed, done, blocked = wechat_run.settle(ROOT)
    progress = wechat_followup.save_progress(
        ROOT,
        {
            "file": path.name,
            "path": str(path),
            "sheet": parsed.sheet,
            "rows": parsed.rows,
            "skipped": parsed.skipped,
            "matched": matched,
            "total": total,
            "done": done,
            "blocked": blocked,
            "pending": max(0, total - done - blocked),
            "updated": time.strftime("%Y-%m-%d %H:%M"),
        },
    )
    log_event(
        "info",
        f"名单读取完成：{path.name} 读到 {len(rows)} 个姓名，全部进待跟进",
    )

    return {
        "ok": True,
        "total": len(rows),
        "ready": total,
        "rows": rows,
        "resolved": str(path),
        "progress": progress,
        "parsed": {
            "file": path.name,
            "sheet": parsed.sheet,
            "column": parsed.column + 1,
            "header": parsed.header,
            "rows": parsed.rows,
            "skipped": parsed.skipped,
            "phones": len(parsed.phones),
        },
    }


def _load_more(adapter: Any, state: Any = None) -> bool:
    """把列表滚到底部加载下一批；适配器不支持或没有新内容时返回 False。

    拿到新人有时候靠的是**整页刷新**（BOSS 推荐页不会追加，只能重载换一批）。
    这件事必须写进日志：用户看到 BOSS 页面突然刷新、自己设的筛选没了，
    不写清楚会以为是程序抽风。
    """
    load = getattr(adapter, "load_more", None)
    if not callable(load):
        return False
    reloads_before = getattr(adapter, "_reload_count", None)
    try:
        result = bool(load())
    except Exception as exc:  # noqa: BLE001 - 加载失败按"没有更多"处理
        log_event("warn", f"加载更多候选人失败：{type(exc).__name__}: {exc}")
        return False
    reloads_after = getattr(adapter, "_reload_count", None)
    if (
        isinstance(reloads_before, int)
        and isinstance(reloads_after, int)
        and reloads_after > reloads_before
    ):
        cap = getattr(adapter, "max_reloads", "?")
        try:
            visible = len(adapter.visible_cards())
        except Exception:  # noqa: BLE001 - 只是日志，读不到不影响流程
            visible = -1
        message = (
            f"当前列表没有新的人了（可见 {visible} 张），刷新 BOSS 页面换一批"
            f"（第 {reloads_after}/{cap} 次）"
        )
        log_event("info", message + "；页面上手动设的筛选可能因此重置")
        # 页面上手动设的筛选会被这次刷新重置。以前发网页弹窗，但控制台
        # 经常是关着的 / 在别的屏幕上，看不到等于没提醒——改走系统通知。
        _notify(
            "已刷新 BOSS 页面换一批",
            f"{message.split('，', 1)[-1]}。"
            "你在 BOSS 页面上手动设的筛选可能会被重置，以控制台里的筛选为准。"
            "已自动暂停，确认后再点「继续运行」。",
        )
        # 刷新会重置页面上的筛选，继续跑就是在错的条件下捞人。
        # 直接停在「已暂停」，等人确认完再点继续。
        if state is not None:
            try:
                if state.set_paused(True):
                    log_event("warn", "刷新后已自动暂停：确认 BOSS 筛选没被重置，再点「继续运行」")
            except Exception:  # noqa: BLE001 - 暂停失败不该打断本轮
                pass
    return result


def _run_worker(
    state: _RunState, limit: int, demo: bool = False, mode: str = "ai"
) -> None:
    try:
        prefilter_config = load_prefilter_config(ROOT / "config" / "prefilter.json")
        detail_config = load_detail_config(ROOT / "config" / "detail_screening.json")
        # 模拟数据必须写进独立的文件：否则一次演示就把真实的审计日志和
        # 审核表覆盖掉，事后分不清哪些是真跑出来的。
        log_path = ROOT / "data" / ("demo_screening_log.csv" if demo else "screening_log.csv")
        queue_path = ROOT / "data" / ("demo_review_queue.csv" if demo else "review_queue.csv")
        ai_queue = None if demo else AIQueue(ROOT / "data" / "resume_assistant.sqlite3")

        seen = None if demo else SeenStore(ROOT / "data" / "seen.sqlite3")
        skip_ids: set[str] = set()
        if seen is not None:
            removed = seen.prune(_seen_retention_days())
            skip_ids = seen.load(_seen_retention_days())
            log_event(
                "info",
                f"已看过 {len(skip_ids)} 人（清理 {removed} 条过期记录），本轮从没看过的人开始",
            )

        ai_wait_seconds = 0.0 if demo else _ai_wait_seconds()

        resolved = _apply_mode_to_greet_policy(mode, detail_config)
        if resolved is not detail_config:
            log_event("info", "简易模式：不等待 AI 结论，判定通过即自动打招呼")
        detail_config = resolved

        def ai_wait(record: Any) -> dict[str, Any] | None:
            """入队 → 原地等 AI 结论 → 返回结论（超时返回 None）。

            调用时详情弹窗还开着，所以拿到 PASS 之后能在同一页面上直接打招呼。
            """
            if ai_queue is None:
                return None
            try:
                saved = ai_queue.enqueue_record(record, detail_config)
            except Exception as exc:  # noqa: BLE001 - 入队失败按"没有结论"处理
                log_event("error", f"入队失败：{type(exc).__name__}: {exc}")
                return None
            if not saved:
                return None
            job_id = saved[0]
            log_event("info", f"{record.card.candidate_name or record.candidate_id} 已入队（#{job_id}），等待 AI 结论")
            deadline = time.monotonic() + ai_wait_seconds
            while time.monotonic() < deadline:
                with state.lock:
                    if state.stop_requested:
                        return None
                result = ai_queue.result_for(job_id)
                if result is not None:
                    return result
                time.sleep(1.0)
            log_event(
                "warn",
                f"{record.card.candidate_name or record.candidate_id} 等 AI 结论超时"
                f"（{ai_wait_seconds:g}s），本轮不打招呼",
            )
            return None

        waiting_enabled = ai_wait_seconds > 0 and ai_queue is not None

        def on_record(record: Any) -> None:
            # 先落这一条，再判断要不要停：这个人已经处理完了，记录不该丢。
            payload = _record_payload(record)
            payload["demo"] = demo
            if demo:
                # 演示每人间隔 0.4 秒，否则一轮一秒跑完，点暂停根本来不及。
                time.sleep(0.4)
            with state.lock:
                state.records.append(payload)
                state.done += 1
            if seen is not None:
                seen.mark(record.candidate_id, payload["name"], payload["detail"])
            followup = payload.get("followup_status") or ""
            log_event(
                "success" if payload["detail"] == "PASS" else "info",
                f"{payload['name']} · {payload['detail'] or '-'} · {payload['greet_status']}"
                + (f" · 跟进：{followup}" if followup else ""),
            )
            if ai_queue is not None and not waiting_enabled:
                try:
                    ai_queue.enqueue_record(record, detail_config)
                except Exception:  # noqa: BLE001 - 入库失败不应中断筛选
                    pass
            # 暂停/退出都发生在「两个人之间」。
            while True:
                with state.lock:
                    paused = state.run_state == "paused"
                    stopped = state.stop_requested
                if stopped:
                    raise _RunStopped
                if not paused:
                    break
                time.sleep(0.2)

        # 模拟数据把 REVIEW 的等待压到 3 秒、详情稳定窗口归零，否则演示一轮要干等。
        if demo:
            from dataclasses import replace as _replace

            detail_config = _replace(
                detail_config,
                timing=_replace(
                    detail_config.timing,
                    detail_review_wait_seconds=0.0,
                    # 演示不该真等几秒翻页，否则一轮下来全是空耗。
                    pacing_short_range=(0.0, 0.0),
                    pacing_long_range=(0.0, 0.0),
                ),
            )
        review_timeout = 3.0 if demo else _review_timeout_seconds()
        if demo:
            adapter_ctx = _DemoAdapter(limit)
        else:
            browser, _ = _find_browser(force=True)
            if browser is None:
                raise RuntimeError(
                    "没有找到专用 Edge 的 CDP 连接。请先双击 START_HERE.cmd 登录，并打开 BOSS 牛人页面。"
                )
            _ensure_recommend_page(browser)
            adapter_ctx = LiveBossAdapter(browser)

        with adapter_ctx as adapter:
            if not demo:
                # 预检：万一浏览器里还停着一个简历弹窗，直接开跑会点到别人的记录上。
                if adapter.resume_dialog_count():
                    raise RuntimeError("浏览器里已有一个简历弹窗，请先手动关闭再启动")
                if not adapter.visible_cards():
                    raise RuntimeError("当前页面没有可见候选人，请先切换到 BOSS 牛人推荐页")
                # 在页面里留个标记：BOSS 自己把页面刷了，标记就没了。
                mark = getattr(adapter, "mark_session", None)
                if callable(mark):
                    mark()

            def _external_reload_guard() -> bool:
                """BOSS 自己把页面刷了（筛选可能被重置）→ 暂停并返回 True。"""
                lost = getattr(adapter, "session_lost", None)
                if not callable(lost):
                    return False
                try:
                    if not lost():
                        return False
                except Exception:  # noqa: BLE001 - 检测失败就当没刷
                    return False
                if state.set_paused(True):
                    log_event(
                        "warn",
                        "BOSS 页面被刷新，已暂停：页面上的筛选可能已被重置，确认后点「继续运行」",
                    )
                    _notify(
                        "BOSS 页面被刷新，已自动暂停",
                        "页面上的筛选可能已被重置。确认筛选后再点「继续运行」继续这一轮。",
                    )
                    # 重新打标记，避免恢复后立刻又判成刷新。
                    again = getattr(adapter, "mark_session", None)
                    if callable(again):
                        again()
                return True

            def _wait_until_resumed() -> None:
                while True:
                    with state.lock:
                        paused_now = state.run_state == "paused"
                        stopped_now = state.stop_requested
                    if stopped_now:
                        raise _RunStopped
                    if not paused_now:
                        return
                    time.sleep(0.2)

            # 一批处理完还没发满目标数，就滚动列表加载下一批继续。
            processed_ids: set[str] = set(skip_ids)
            records: list[Any] = []
            sent_total = 0
            batch_index = 0
            empty_batches = 0
            # 有 AI 消费者时目标是"发满 N 个"；没有时（模拟数据、未接 AI 的 AI
            # 模式）永远发不出去，改成"看 N 个人"。否则会一批批刷列表刷到上限。
            count_only = demo or (mode == "ai" and not waiting_enabled)
            # 上限只是兜底：正常靠"发满目标"或"列表到头"退出，防止死循环。
            while sent_total < limit and batch_index < 50:
                remaining = limit - len(records)
                if count_only and remaining <= 0:
                    break
                batch_index += 1
                batch = run_candidate_flow(
                    adapter,
                    prefilter_config,
                    detail_config,
                    evaluate_detail_locally,
                    # 「本轮招呼数」是目标发送数：处理人数不设上限，凑够就停。
                    # 但两种情况下永远凑不满，必须换成"看 N 个人就停"，否则会
                    # 一直刷新列表刷到上限：模拟数据，以及没接 AI 的 AI 模式
                    # （PASS 只会停在「等 AI」，永远不会真的发出去）。
                    max_candidates=remaining if count_only else None,
                    max_greets=limit - sent_total,
                    stop_on_review=False,
                    log_path=log_path,
                    on_record=on_record,
                    # 每次遇到不确定的人都回头看一眼开关：中途关掉也立刻生效。
                    # 关掉时直接返回 continue——这个人不发，流程继续下一位。
                    review_handler=lambda record: (
                        state.review.wait(record, review_timeout)
                        if state.review_enabled
                        else "continue"
                    ),
                    ai_wait=ai_wait if waiting_enabled else None,
                    skip_ids=processed_ids,
                    should_pause=_external_reload_guard,
                )
                if state.run_state == "paused":
                    _wait_until_resumed()
                records.extend(batch)
                processed_ids.update(record.candidate_id for record in batch)
                sent_total += sum(
                    1 for record in batch if record.action == "DETAIL_PASS_GREETED"
                )
                if sent_total >= limit or demo or state.stop_requested:
                    break
                # 按人数收敛的模式：看够了就结束，别再白刷一次列表。
                if count_only and len(records) >= limit:
                    break
                if not batch:
                    # 这一批没有新的人，先尝试滚动；连续两批都没有就结束。
                    empty_batches += 1
                    log_event("info", f"第 {batch_index} 批没有可处理的人，尝试加载更多候选人")
                    if empty_batches >= 3:
                        log_event("info", "连续三批没有新候选人，结束本轮")
                        break
                else:
                    empty_batches = 0
                if not _load_more(adapter, state):
                    log_event("info", "列表已到头，没有更多候选人可加载")
                    break
                # 刷新后可能已被置为「暂停」：这里原地等，别急着捞下一批。
                while True:
                    with state.lock:
                        paused_now = state.run_state == "paused"
                        stopped_now = state.stop_requested
                    if stopped_now:
                        raise _RunStopped
                    if not paused_now:
                        break
                    time.sleep(0.2)
        sent = sent_total
        if mode == "simple":
            # 普通模式只按关键词过一遍，没有人要复核——写审核表只会把真正
            # 需要人工看的 AI 清单冲乱。完整过程仍在 screening_log.csv。
            log_event("info", "简易模式：本轮不写审核表，明细见 screening_log.csv")
            with state.lock:
                stopped = state.stop_requested
                state.summary = (
                    f"已按你的要求退出，本次看了 {len(records)} 人、发送 {sent} 个招呼。"
                    if stopped
                    else f"本轮看了 {len(records)} 人，发送 {sent} 个招呼（目标 {limit} 个）。"
                )
        else:
            write_review_queue(
                queue_path, records, keep=_queue_keep_rows()
            )
            with state.lock:
                stopped = state.stop_requested
                state.summary = (
                    f"已按你的要求退出，本次看了 {len(records)} 人、发送 {sent} 个招呼。"
                    if stopped
                    else f"本轮看了 {len(records)} 人，发送 {sent} 个招呼（目标 {limit} 个），审核表已更新。"
                )
        log_event("warn" if stopped else "success", state.summary)
        if not stopped:
            _notify("本轮筛选完成", state.summary)
    except _RunStopped:
        with state.lock:
            state.summary = f"已按你的要求退出，本次处理 {state.done} 人。"
        log_event("warn", state.summary)
    except (LiveBossError, RuntimeError, ValueError, OSError) as exc:
        with state.lock:
            state.error = f"{type(exc).__name__}: {exc}"
        log_event("error", state.error)
        _notify("本轮没有跑起来", state.error)
    except Exception as exc:  # noqa: BLE001 - 任何异常都要回写给页面
        with state.lock:
            state.error = f"未预期错误 {type(exc).__name__}: {exc}"
        log_event("error", state.error)
        _notify("本轮出现未预期错误", state.error)
    finally:
        with state.lock:
            state.running = False
            state.run_state = "idle"
            state.finished_at = time.time()


BRIDGE_JS = r"""
(function () {
  var status = document.querySelector('.status-pill span:last-child');
  var pill = document.querySelector('.status-pill');
  var connected = false;

  function setStatus(text, ok) {
    if (status) status.textContent = text;
    if (pill) {
      pill.style.opacity = ok ? '1' : '.7';
      pill.title = ok ? '已连接本地脚本' : '未连接本地脚本';
    }
  }

  function api(path, options) {
    return fetch(path, options).then(function (r) {
      return r.json().then(function (data) {
        if (!r.ok) throw new Error(data && data.error ? data.error : ('HTTP ' + r.status));
        return data;
      });
    });
  }

  function badge(text) {
    var t = String(text || '');
    var cls = t === 'PASS' || t === 'DETAIL_PASS' || t === 'DETAIL_PASS_GREETED' ? 'pass'
            : t === 'REVIEW' || t === 'DETAIL_REVIEW' ? 'review'
            : t === 'SKIP' ? 'skip' : 'reject';
    return '<span class="badge ' + cls + '">' + t + '</span>';
  }

  function esc(s) {
    return String(s == null ? '' : s).replace(/[&<>"']/g, function (c) {
      return { '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' }[c];
    });
  }

  function cardLabel(v) {
    return { OPEN_DETAIL: '开详情', SKIP: '跳过' }[v] || v || '-';
  }

  function cardBadge(v) {
    var cls = v === 'OPEN_DETAIL' ? 'pass' : 'skip';
    return '<span class="badge ' + cls + '">' + esc(cardLabel(v)) + '</span>';
  }

  function greetBadge(r) {
    var label = r.greet_status || '-';
    var cls = r.greeted ? 'pass' : (label.indexOf('等 AI') >= 0 ? 'review' : 'skip');
    return '<span class="badge ' + cls + '">' + esc(label) + '</span>';
  }

  function render(rows) {
    var body = document.getElementById('resultsBody');
    if (!body) return;
    if (!rows.length) {
      body.innerHTML = '<tr><td colspan="7"><div class="empty-state">本轮没有产生记录。</div></td></tr>';
      return;
    }
    body.innerHTML = rows.map(function (r) {
      var who = '<strong>' + esc(r.name) + '</strong><span>' + esc(r.subtitle || '未读到学校专业') + '</span>';
      if (r.skills) {
        who += '<span title="' + esc(r.skills) + '">技能：' + esc(r.skills.slice(0, 28)) + (r.skills.length > 28 ? '…' : '') + '</span>';
      }
      return '<tr><td class="name-cell">' + who + '</td><td>' + cardBadge(r.card_decision) +
        '</td><td>' + badge(r.detail || '-') + '</td><td>' + esc(r.reason) + '</td><td>' +
        esc((r.missing || []).join('、')) + '</td><td><span style="color:#6f88a2">待接入</span></td><td>' +
        greetBadge(r) + '</td></tr>';
    }).join('');
    var panel = document.getElementById('resultsPanel');
    if (panel) panel.classList.add('show');
  }

  function setProgress(done, total, label) {
    var pct = total ? Math.round((done / total) * 100) : 0;
    var bar = document.getElementById('progressBar');
    var percent = document.getElementById('progressPercent');
    var text = document.getElementById('progressLabel');
    var wrap = document.getElementById('progressWrap');
    if (wrap) wrap.classList.add('show');
    if (bar) bar.style.width = pct + '%';
    if (percent) percent.textContent = pct + '%';
    if (text) text.textContent = label;
  }

  function poll(btn) {
    api('/api/run').then(function (data) {
      setProgress(data.done, data.total || 1, data.running
        ? ('正在处理 ' + data.done + '/' + (data.total || '?'))
        : (data.error ? '已停止' : '完成'));
      render(data.records || []);
      renderReview(data.review);
      if (data.running) {
        setTimeout(function () { poll(btn); }, 1200);
        return;
      }
      if (btn) btn.disabled = false;
      if (data.error) {
        setStatus('本地脚本：出错', false);
        var count = document.getElementById('resultCount');
        if (count) count.textContent = data.error;
      } else {
        setStatus('本地脚本：已连接', true);
        var c2 = document.getElementById('resultCount');
        if (c2) c2.textContent = data.summary || ((data.records || []).length + ' records');
      }
    }).catch(function (e) {
      if (btn) btn.disabled = false;
      setStatus('本地脚本：连接中断', false);
      console.error(e);
    });
  }

  function currentMode() {
    var active = document.querySelector('#modeChoices .choice.active');
    return active ? active.dataset.mode : 'keyword';
  }

  var reviewBox = null;
  function ensureReviewBox() {
    if (reviewBox) return reviewBox;
    reviewBox = document.createElement('div');
    reviewBox.style.cssText = [
      'position:fixed', 'left:50%', 'top:24px', 'transform:translateX(-50%)',
      'z-index:9999', 'display:none', 'width:520px', 'max-width:calc(100vw - 40px)',
      'padding:16px 18px', 'border-radius:12px', 'background:#16212b',
      'color:#e8f1f6', 'border:1px solid #35505f', 'font-size:13px',
      'line-height:1.6', 'box-shadow:0 10px 28px rgba(0,0,0,.35)'
    ].join(';');
    reviewBox.innerHTML =
      '<div style="display:flex;align-items:center;gap:10px;margin-bottom:10px">' +
        '<strong style="font-size:14px;font-weight:500">需要你判断这一条</strong>' +
        '<span id="rv-count" style="margin-left:auto;color:#7ea6b2;font-size:12px"></span>' +
      '</div>' +
      '<div id="rv-body" style="color:#c6d5dd;margin-bottom:14px"></div>' +
      '<div style="display:flex;gap:8px;justify-content:flex-end">' +
        '<button id="rv-stop" type="button" style="padding:6px 14px;border-radius:8px;border:1px solid #3b4f5b;background:transparent;color:#9fb4c0;cursor:pointer">停止本轮</button>' +
        '<button id="rv-continue" type="button" style="padding:6px 16px;border-radius:8px;border:none;background:#2f6f8f;color:#fff;cursor:pointer">继续下一条</button>' +
      '</div>';
    document.body.appendChild(reviewBox);
    document.getElementById('rv-continue').addEventListener('click', function () {
      resolveReview('continue');
    });
    document.getElementById('rv-stop').addEventListener('click', function () {
      resolveReview('stop');
    });
    return reviewBox;
  }

  function resolveReview(decision) {
    var box = ensureReviewBox();
    box.style.display = 'none';
    api('/api/review', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ decision: decision })
    }).catch(function (e) { console.error(e); });
  }

  function renderReview(rev) {
    var box = ensureReviewBox();
    if (!rev || !rev.active) {
      box.style.display = 'none';
      return;
    }
    box.style.display = 'block';
    document.getElementById('rv-count').textContent = rev.remaining + ' 秒后自动跳过';
    document.getElementById('rv-body').innerHTML =
      '<div><strong>' + esc(rev.name) + '</strong> · 判定 REVIEW</div>' +
      '<div style="margin-top:4px">' + esc(rev.reason || '证据不足') + '</div>' +
      (rev.missing && rev.missing.length
        ? '<div style="margin-top:4px;color:#d9b25f">待确认：' + esc(rev.missing.join('、')) + '</div>'
        : '');
  }

  function readInput() {
    var jd = document.getElementById('jdInput');
    var kw = document.getElementById('keywords');
    return {
      job_requirements: jd ? jd.value : '',
      keywords: kw ? kw.value : ''
    };
  }

  function wireStart() {
    var original = document.getElementById('startBtn');
    if (!original || !connected) return;
    var btn = original.cloneNode(true);
    original.parentNode.replaceChild(btn, original);
    btn.addEventListener('click', function () {
      btn.disabled = true;
      var limitEl = document.getElementById('limitSelect');
      var limit = limitEl ? parseInt(limitEl.value, 10) || 10 : 10;
      var input = readInput();
      setProgress(0, limit, '正在提交…');
      var savePayload = { limit: limit };
      if (currentMode() === 'jd') savePayload.job_requirements = input.job_requirements;
      else savePayload.keywords = input.keywords;
      var ft = document.getElementById('followupToggle');
      if (ft) savePayload.followup_enabled = !!ft.checked;
      var fi = document.getElementById('followupInput');
      if (fi) savePayload.followup_message = fi.value || '';
      var sc = document.getElementById('skipColleague');
      if (sc) savePayload.skip_colleague = !!sc.checked;
      api('/api/save', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify(savePayload)
      }).then(function () {
        return api('/api/run', {
          method: 'POST',
          headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify({ limit: limit })
        });
      }).then(function () {
        poll(btn);
      }).catch(function (e) {
        btn.disabled = false;
        setStatus('本地脚本：出错', false);
        var count = document.getElementById('resultCount');
        if (count) count.textContent = e.message || String(e);
      });
    });
  }

  api('/api/state').then(function (data) {
    connected = true;
    setStatus(data.browser && data.browser.attached
      ? '本地脚本：已连接（' + data.browser.endpoint + '）'
      : '本地脚本：已连接（浏览器未就绪）', true);
    var jd = document.getElementById('jdInput');
    var kw = document.getElementById('keywords');
    if (jd && !jd.value) jd.value = data.config.job_requirements || '';
    if (kw && !kw.value) kw.value = (data.config.keywords || []).join('、');
    var followup = data.config.followup || {};
    var ft = document.getElementById('followupToggle');
    if (ft) ft.checked = !!followup.enabled;
    var fi = document.getElementById('followupInput');
    if (fi && !fi.value) fi.value = followup.message || '';
    var sc = document.getElementById('skipColleague');
    if (sc && typeof data.config.skip_colleague === 'boolean') sc.checked = data.config.skip_colleague;
    wireStart();
  }).catch(function () {
    setStatus('本地脚本：未连接', false);
  });
})();
"""


class _BridgeServer(ThreadingHTTPServer):
    """拒绝重复绑定同一端口。

    Windows 上 ``allow_reuse_address = True`` 会让第二个进程也能绑上 8770，
    两个实例各记各的运行状态，页面刷新一次就"记录没了"——很难排查。
    这里关掉复用，第二个实例直接报端口占用。
    """

    allow_reuse_address = False
    daemon_threads = True


def make_server(port: int = DEFAULT_PORT) -> ThreadingHTTPServer:
    global _RUN_STATE
    # 谁调进来的都要先有配置：漏了这一步，/api/state 会因为读不到 config/*.json 而失败。
    try:
        ensure_local_configs(ROOT)
    except OSError:
        pass  # 连 config/examples 都没有时（空目录 / 被裁剪的包）由 _json_config 兜底
    state = _RunState()
    _RUN_STATE = state

    class Handler(BaseHTTPRequestHandler):
        server_version = "ResumeAssistantBridge/1"

        def log_message(self, *_args):
            pass  # 不把候选人信息写进访问日志

        def _allowed_host(self) -> bool:
            host = self.headers.get("Host", "").split(":")[0]
            return host in {"127.0.0.1", "localhost"}

        def _reply(self, code: int, payload: Any, content_type: str = "application/json; charset=utf-8"):
            if isinstance(payload, (dict, list)):
                data = json.dumps(payload, ensure_ascii=False).encode("utf-8")
            else:
                data = str(payload).encode("utf-8")
            try:
                self.send_response(code)
                self.send_header("Content-Type", content_type)
                self.send_header("Content-Length", str(len(data)))
                self.send_header("Cache-Control", "no-store")
                self.send_header("X-Content-Type-Options", "nosniff")
                self.end_headers()
                self.wfile.write(data)
            except (ConnectionAbortedError, ConnectionResetError, BrokenPipeError):
                # 页面刷新 / 关标签时浏览器会主动断开，这不是错误，别毎次都打一屏堆栈。
                pass

        def _body(self, max_size: int = 1_000_000) -> dict[str, Any]:
            if self.headers.get_content_type() != "application/json":
                raise ValueError("Content-Type 应为 application/json")
            length = int(self.headers.get("Content-Length", "0"))
            if not 0 < length <= max_size:
                raise ValueError("请求大小不合法")
            self.connection.settimeout(10)
            body = json.loads(self.rfile.read(length))
            if not isinstance(body, dict):
                raise ValueError("请求必须是 JSON 对象")
            return body

        def _serve_static(self, name: str) -> None:
            target = (STATIC_DIR / name).resolve()
            if not str(target).startswith(str(STATIC_DIR.resolve())) or not target.is_file():
                self._reply(404, {"error": f"{name} 不存在"})
                return
            content_type = {
                ".html": "text/html; charset=utf-8",
                ".js": "application/javascript; charset=utf-8",
                ".css": "text/css; charset=utf-8",
                ".svg": "image/svg+xml",
                ".png": "image/png",
            }.get(target.suffix, "application/octet-stream")
            text = target.read_text(encoding="utf-8")
            if target.name == "console.html":
                # 页面版本号 + 给 console.js 带版本参数：改了前端之后，
                # 普通刷新就能拿到新文件，不会有人对着旧界面说「按钮怎么是黑的」。
                script = STATIC_DIR / "console.js"
                # 取 html 和 js 里较新的那个：只改页面结构时版本号也要跟着变，
                # 否则用户看到的时间还是旧的，会以为改动没生效。
                stamps = [target.stat().st_mtime]
                if script.exists():
                    stamps.append(script.stat().st_mtime)
                mtime = max(stamps)
                text = text.replace("__BUILD_ID__", str(int(mtime)))
                text = text.replace("__BUILD_TIME__", time.strftime("%m-%d %H:%M", time.localtime(mtime)))
            self._reply(200, text, content_type)

        def do_GET(self):
            if not self._allowed_host():
                self._reply(403, {"error": "Host 不被允许"})
                return
            path = self.path.split("?")[0]
            if path == "/bridge.js":
                self._reply(200, BRIDGE_JS, "application/javascript; charset=utf-8")
                return
            if path.startswith("/api/notices"):
                # 查询串在 self.path 里，path 已经被剥掉了——用错了就会每次都
                # 从头返回，页面每 3 秒弹一遍。
                since = 0
                if "since=" in self.path:
                    try:
                        since = int(self.path.split("since=", 1)[1].split("&")[0])
                    except (TypeError, ValueError):
                        since = 0
                self._reply(200, notices_since(since))
                return
            if path == "/api/jobs":
                status = level = ""
                if "status=" in self.path:
                    status = self.path.split("status=", 1)[1].split("&")[0]
                if "level=" in self.path:
                    level = self.path.split("level=", 1)[1].split("&")[0]
                current_id = AnalysisStore(ROOT).current_id()
                jobs = job_store.list_jobs(ROOT, status=status, level=level, current_resume_id=current_id)
                self._reply(200, {
                    "ok": True,
                    "stats": job_store.stats(ROOT),
                    "current_stats": job_store.stats(ROOT, resume_analysis_id=current_id),
                    "jobs": [_job_resume_scope(job, current_id) for job in jobs],
                })
                return
            if path == "/api/deliver/config":
                # 求职端投递参数：页面保存、脚本读取，同一个文件。
                self._reply(200, {"ok": True, "config": deliver_config.load(ROOT),
                                  "analysis_id": AnalysisStore(ROOT).current_id()})
                return
            if path == "/api/deliver/run":
                self._reply(200, {"ok": True, "state": _deliver_state()})
                return
            if path == "/api/deliver/summary":
                self._reply(200, {"ok": True, "report": deliver_workflow.get_latest_summary(ROOT)})
                return
            if path.startswith("/api/deliver/analysis/"):
                analysis_id = path.removeprefix("/api/deliver/analysis/")
                try:
                    analysis = AnalysisStore(ROOT).get(analysis_id)
                except KeyError:
                    self._reply(404, {"ok": False, "error": "分析任务不存在。"})
                except (OSError, ValueError, sqlite3.Error):
                    self._reply(500, {"ok": False, "error": "求职档案暂时无法读取。"})
                else:
                    self._reply(200, {"ok": True, "analysis": analysis})
                return
            if path == "/api/review/settings":
                # 保留旧设置格式兼容；当前等待人工审核只用于招聘端。
                self._reply(200, {"ok": True, "settings": review_config.load(ROOT)})
                return
            if path == "/api/wechat":
                progress = wechat_followup.load_progress(ROOT)
                payload = {
                    "ok": True,
                    "config": wechat_followup.load_config(ROOT),
                    "progress": progress,
                    "run": _wechat_run_snapshot(),
                    "skipped": wechat_run.load_skipped(ROOT),
                    # 名单上标一下谁已经发过，别让人以为 66 人全都没动。
                    "done": [
                        str(item.get("name"))
                        for item in wechat_run.load_log(ROOT)["items"]
                        if item.get("sent")
                    ],
                }
                # 上次读出来的名单也带回去：刷新后进度写着人数，下面却空着会很怪。
                cached = wechat_run.load_rows(ROOT)
                if progress.get("total") and cached["rows"]:
                    payload["last"] = {
                        "rows": cached["rows"],
                        "progress": progress,
                        "resolved": progress.get("path", ""),
                        "restored": True,
                    }
                self._reply(200, payload)
                return
            if path == "/api/ping":
                # 只证明「服务在这儿」，不碰浏览器：/api/state 要探测 CDP 端口，
                # 浏览器没开时一次要四秒多，启动器等不了那么久。
                self._reply(
                    200,
                    {
                        "ok": True,
                        "app": "resume-assistant",
                        "pid": os.getpid(),
                        "started": _STARTED_AT,
                        "started_at": time.strftime("%m-%d %H:%M", time.localtime(_STARTED_AT)),
                    },
                )
                return
            if path == "/api/state":
                try:
                    browser, endpoint = _find_browser()
                    page_url = _page_hint(browser)
                    payload = {
                        "ok": True,
                        "browser": {
                            "attached": browser is not None,
                            "endpoint": endpoint,
                            "page": page_url,
                            "on_boss": "zhipin.com" in page_url,
                        },
                        "config": _config_payload(),
                        "run": state.snapshot(),
                    }
                except Exception as exc:  # noqa: BLE001
                    # 让页面看到原因，别直接掐断连接变成一个空白界面。
                    self._reply(500, {"ok": False, "error": f"{type(exc).__name__}: {exc}"})
                    return
                self._reply(200, payload)
                return
            if path == "/api/run":
                self._reply(200, state.snapshot())
                return
            if path == "/api/risk":
                self._reply(200, _risk_state())
                return
            if path == "/api/logs":
                try:
                    limit = int(self.path.split("limit=")[-1]) if "limit=" in self.path else 200
                except ValueError:
                    limit = 200
                self._reply(200, {"ok": True, "lines": read_logs(max(1, min(limit, 1000)))})
                return
            if path in ("/", "/index.html"):
                self._serve_static("index.html")
                return
            if path in ("/console", "/console.html"):
                self._serve_static("console.html")
                return
            if path in ("/jobs", "/jobs.html"):
                self._serve_static("jobs.html")
                return
            if path.endswith((".html", ".js", ".css", ".png", ".svg")):
                self._serve_static(path.lstrip("/"))
                return
            self._reply(404, {"error": "接口不存在"})

        def do_POST(self):
            if not self._allowed_host():
                self._reply(403, {"error": "Host 不被允许"})
                return
            path = self.path.split("?")[0]
            try:
                body = self._body(MAX_UPLOAD_BODY) if path == "/api/deliver/analysis" else self._body()
                if path == "/api/save":
                    self._reply(200, _save_payload(body))
                    return
                if path == "/api/shutdown":
                    self._reply(200, {"ok": True})
                    threading.Thread(target=_shutdown_soon, daemon=True).start()
                    return
                if path == "/api/save-config":
                    try:
                        _save_from_console(body)
                    except (ValueError, TypeError, OSError) as exc:
                        self._reply(400, {"ok": False, "error": str(exc)})
                        return
                    log_event("info", "筛选配置已保存")
                    self._reply(200, {"ok": True})
                    return
                if path.startswith("/api/jobs/") and path.endswith("/status"):
                    job_id = path[len("/api/jobs/"):-len("/status")]
                    try:
                        updated = job_store.update_fields(ROOT, job_id, body)
                    except ValueError as exc:
                        self._reply(400, {"ok": False, "error": str(exc)})
                        return
                    if updated is None:
                        self._reply(404, {"ok": False, "error": "岗位不存在"})
                        return
                    log_event("info", f"岗位状态已改：{updated.get('title') or job_id} → {updated.get('status')}")
                    self._reply(200, {"ok": True, "job": _job_resume_scope(updated, AnalysisStore(ROOT).current_id())})
                    return
                if path == "/api/deliver/start":
                    self._reply(200, _start_deliver(body))
                    return
                if path == "/api/deliver/review":
                    self._reply(200, _start_job_review(body))
                    return
                if path == "/api/deliver/stop":
                    self._reply(200, _stop_deliver())
                    return
                if path == "/api/deliver/open":
                    # 多选：优先读 platforms 数组，老前端只传 platform 也认。
                    raw = body.get("platforms")
                    if raw is None:
                        raw = body.get("platform") or "boss"
                    self._reply(200, _open_job_seeker_home(raw))
                    return
                if path == "/api/deliver/config":
                    try:
                        saved = deliver_config.save(ROOT, body)
                    except (OSError, ValueError) as exc:
                        self._reply(400, {"ok": False, "error": str(exc)})
                        return
                    log_event(
                        "info",
                        f"简历投递配置已保存：{saved['city']} · {len(saved['keywords'])} 个关键词",
                    )
                    self._reply(200, {"ok": True, "config": saved})
                    return
                if path == "/api/deliver/analysis":
                    analysis = AnalysisStore(ROOT).start(
                        body.get("filename"), body.get("content_base64"), body.get("config")
                    )
                    self._reply(200, {"ok": True, "analysis": analysis})
                    return
                if path.startswith("/api/deliver/analysis/") and path.endswith("/confirm"):
                    analysis_id = path.removeprefix("/api/deliver/analysis/").removesuffix("/confirm")
                    try:
                        analysis = AnalysisStore(ROOT).confirm(analysis_id, body)
                    except KeyError:
                        self._reply(404, {"ok": False, "error": "分析任务不存在。"})
                        return
                    self._reply(200, {"ok": True, "analysis": analysis, "config": analysis["config"]})
                    return
                if path == "/api/wechat/config":
                    try:
                        saved = wechat_followup.save_config(ROOT, body)
                    except (OSError, ValueError) as exc:
                        self._reply(400, {"ok": False, "error": str(exc)})
                        return
                    log_event("info", "微信跟进设置已保存")
                    self._reply(200, {"ok": True, "config": saved})
                    return
                if path == "/api/wechat/match":
                    self._reply(200, _wechat_match(body))
                    return
                if path == "/api/wechat/start":
                    self._reply(200, _wechat_start(state, body))
                    return
                if path == "/api/wechat/skip":
                    self._reply(200, _wechat_skip(body))
                    return
                if path == "/api/wechat/skip-clear":
                    self._reply(200, _wechat_unskip())
                    return
                if path == "/api/wechat/pause":
                    self._reply(200, _wechat_pause())
                    return
                if path == "/api/wechat/resume":
                    self._reply(200, _wechat_resume())
                    return
                if path == "/api/wechat/stop":
                    self._reply(200, _wechat_stop())
                    return
                if path == "/api/wechat/clear":
                    self._reply(200, _wechat_clear())
                    return
                if path == "/api/run":
                    if state.snapshot()["running"]:
                        self._reply(409, {"ok": False, "error": "上一轮还没结束"})
                        return
                    self._reply(200, _start_run(state, body))
                    return
                if path == "/api/browser":
                    browser, endpoint = _find_browser()
                    self._reply(200, {"ok": True, "attached": browser is not None, "endpoint": endpoint})
                    return
                if path == "/api/review/settings":
                    try:
                        settings = review_config.save(ROOT, body)
                    except (OSError, ValueError) as exc:
                        self._reply(400, {"ok": False, "error": str(exc)})
                        return
                    # 正在等人时把开关关掉：等于「不用问了」，直接放行这一位，
                    # 免得弹窗留在屏幕上等一个已经不需要的答案。
                    with state.lock:
                        state.review_enabled = review_config.should_wait(
                            state.mode, settings, "recruit"
                        )
                    if not state.review_enabled:
                        state.review.resolve("continue")
                    log_event(
                        "info",
                        "人工审核已更新："
                        + "，".join(
                            f"{review_config.BOARD_LABELS[board]}"
                            f"{'开' if settings[board] else '关'}"
                            for board in review_config.BOARDS
                        ),
                    )
                    self._reply(200, {"ok": True, "settings": settings})
                    return
                if path == "/api/review":
                    accepted = _resolve_review(state, str(body.get("decision", "continue")))
                    self._reply(200, {"ok": accepted, "waiting": state.review.snapshot()})
                    return
                if path == "/api/open-job":
                    try:
                        self._reply(200, _open_in_job_seeker_browser(body.get("url")))
                    except ValueError as exc:
                        self._reply(400, {"ok": False, "error": str(exc)})
                    except (OSError, RuntimeError, KeyError) as exc:
                        log_event("error", f"打开岗位页失败：{exc}")
                        self._reply(200, {"ok": False, "error": f"专用浏览器没响应：{exc}"})
                    return
                if path == "/api/open-boss":
                    try:
                        self._reply(200, _open_in_dedicated_browser())
                    except BrowserSessionError as exc:
                        # 端口被同类工具占用时不要再起浏览器，否则每点一次多一个窗口。
                        log_event("error", f"打开专用浏览器失败：{exc}")
                        self._reply(200, {"ok": False, "error": str(exc)})
                    return
                if path == "/api/run/pause":
                    ok = state.set_paused(True)
                    if ok:
                        log_event("warn", "已暂停（当前这一位处理完后停住）")
                    self._reply(200, {"ok": ok, "run_state": state.snapshot()["run_state"]})
                    return
                if path == "/api/run/resume":
                    ok = state.set_paused(False)
                    if ok:
                        log_event("info", "已继续运行")
                    self._reply(200, {"ok": ok, "run_state": state.snapshot()["run_state"]})
                    return
                if path == "/api/run/stop":
                    ok = state.request_stop()
                    if ok:
                        log_event("warn", "收到退出指令，本轮收尾中")
                    self._reply(200, {"ok": ok})
                    return
                self._reply(404, {"error": "接口不存在"})
            except (ValueError, TypeError) as exc:
                self._reply(400, {"ok": False, "error": str(exc)})
            except Exception as exc:  # noqa: BLE001
                self._reply(500, {"ok": False, "error": f"{type(exc).__name__}: {exc}"})

    server = _BridgeServer(("127.0.0.1", port), Handler)
    return server


def serve(port: int = DEFAULT_PORT) -> None:
    global _NOTIFY_ENABLED
    ensure_local_configs(ROOT)
    _NOTIFY_ENABLED = True
    try:
        server = make_server(port)
    except OSError:
        print(f"端口 {port} 已被占用：服务大概已经在运行了。", flush=True)
        print(f"直接打开 http://127.0.0.1:{port}/console 即可；", flush=True)
        print("要重启的话，先关掉任务栏里的「懒人求职服务」窗口。", flush=True)
        return
    print(f"服务已就绪：http://127.0.0.1:{server.server_port}/console", flush=True)
    _write_pid_file()
    stop = threading.Event()
    threading.Thread(
        target=_risk_watcher,
        args=(stop, _is_busy),
        daemon=True,
    ).start()
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        stop.set()
        server.server_close()
        _clear_pid_file()


def _pid_path() -> Path:
    return ROOT / "data" / "web.pid"


def _shutdown_soon() -> None:
    """页面点了「停止服务」：先把响应发出去，再结束进程。

    用 ``os._exit`` 是因为 ``serve_forever`` 在别的线程里阻塞着，正常返回会卡住；
    进程号文件要自己清掉，否则下次「停止」会找一个已经死掉的号。
    """
    time.sleep(0.4)
    _clear_pid_file()
    os._exit(0)


def _write_pid_file() -> None:
    """记下进程号，桌面 shortcuts 的「停止」要靠它。"""
    try:
        path = _pid_path()
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(str(os.getpid()), encoding="utf-8")
    except OSError:
        pass


def _clear_pid_file() -> None:
    try:
        _pid_path().unlink()
    except OSError:
        pass
