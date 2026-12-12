#!/usr/bin/env python
"""求职端：抓一个岗位 → 等 Agent 判档 → 按所选发送档位执行 → 下一条。

和收简历那边的区别是**同步**：脚本把岗位停在浏览器上等判定，
拿到档位立刻决定发不发，所以一次只处理一条，队列里通常只有一条待判。

用法：
    python tools/deliver_run.py                    # 只判不发（默认）
    python tools/deliver_run.py --send             # 兼容旧开启方式，未迁移配置只发 PERFECT
    python tools/deliver_run.py --auto-send-levels '["PERFECT", "COMPREHENSIVE"]'
    python tools/deliver_run.py --limit 10 --timeout 300
    python tools/deliver_run.py --limit 70 --eligible-target 5

判定由 Agent 通过 MCP（--job-deliver）领取和回写；脚本只负责等待和执行。
按已确认搜索词依次搜索，同轮共享已读岗位、可投递目标和发送额度。
默认不限制单岗判定耗时，等到回写、明确失败或用户停止。
显式 --timeout 设置正数时才按调用方要求限时；拿不到判定不继续发送。

"""

from __future__ import annotations

import argparse
import hashlib
import json
import random
import re
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))
sys.path.insert(0, str(ROOT / "tools"))

from resume_assistant import (  # noqa: E402
    deliver_config, deliver_search_progress, deliver_workflow, job_store, job_tasks,
)
import job_seeker as seeker  # noqa: E402
import liepin  # noqa: E402
import qiancheng  # noqa: E402
import zhaopin  # noqa: E402

STATE_PATH = ROOT / "data" / "deliver_run.json"
STOP_PATH = ROOT / "data" / "deliver_stop.flag"

#: 看完一个岗位到点开下一个之间的停顿。判定回得再快也要等够这段时间——
#: Agent 那边判断是纯文本，几秒钟就回来，不设下限的话整轮节奏会变成
#: 「十几秒翻一个岗位」，比人快太多。固定值一眼是机器，所以取随机区间。
PACE_BETWEEN_RANGE = (5.0, 11.0)
#: 读完 JD 到点「立即沟通」之间顿一下。人的手不会零延迟，这个动作也不可逆。
PACE_BEFORE_CHAT_RANGE = (1.5, 3.5)
#: 智联是「直接交简历」，比 BOSS 打个招呼重得多，停顿也拉长。
PACE_BEFORE_APPLY_RANGE = (8.0, 15.0)
#: 测试里关掉，免得每跑一个岗位真等十来秒。
#: 猎聘：短时间连开详情页会被判异常访问（要求短信验证），比 BOSS 更慢更保守。
LIEPIN_PACE_OPEN = (4.0, 8.0)
LIEPIN_PACE_GREET = (7.0, 12.0)

PACING_ENABLED = True


def pause(seconds: float) -> None:
    """分段睡，期间照样响应停止标记。

    整段 sleep 会让「停止」按钮卡十几秒才有反应，所以切成 0.5 秒一格。
    """
    end = time.monotonic() + max(0.0, seconds)
    while time.monotonic() < end:
        if STOP_PATH.exists():
            raise Stopped
        time.sleep(min(0.5, max(0.0, end - time.monotonic())))


def pacing_between_jobs() -> None:
    if not PACING_ENABLED:
        return
    low, high = PACE_BETWEEN_RANGE
    pause(random.uniform(low, high))


def _send_budget(config: dict, send: bool, send_limit: int) -> tuple[bool, int, str]:
    """兼容旧调用；唯一目标由调用方传入，不再叠加其他发送额度。"""
    return bool(send), send_limit, ""

_JOB_ID = re.compile(r"/job_detail/([^./?]+)\.html")
ELIGIBLE_LEVELS = {"PERFECT", "COMPREHENSIVE"}
MAX_JUDGED_PER_RUN = 70
SEARCH_TERM_SAMPLE_TARGET = 20
SEARCH_TERM_EARLY_CHECK = 10
SEARCH_TERM_BATCH_SIZE = 10
SEARCH_TERM_MIN_BATCH_MATCHES = 2
SEARCH_TERM_MIN_MATCH_RATE = 0.30


def _run_target(config: dict, requested: int | None = None) -> int:
    """eligible_target 仅为兼容入参，和 batch_limit 表示同一个每次目标。"""
    value = (config.get("batch_limit") or 5) if requested is None else requested
    # 用户目标 batch_limit 独立限制为 1–50；这里只保留旧 CLI 参数的安全边界。
    return max(1, min(int(value), 50))


def _target_state(target: int, selected: list[str], eligible: int, sent: int, unverified: int) -> dict:
    """发送只累计选中档位的实际动作；只判不发时累计两档合格岗位。"""
    return {
        "eligible_target": target,
        "target_mode": "sending" if selected else "screening",
        "target_levels": list(selected) if selected else ["PERFECT", "COMPREHENSIVE"],
        "target_progress": sent + unverified if selected else eligible,
        "unverified": unverified,
    }


def _should_auto_send(
    verdict: dict, selected: list[str], *, allow_send: bool,
    sent: int, unverified: int, send_limit: int,
) -> bool:
    """所有平台共用发送档位、额度和首次动作限制，不把待确定计入自动发送。"""
    level = verdict.get("level")
    return bool(
        allow_send and level in ELIGIBLE_LEVELS and level in selected
        and sent + unverified < send_limit
        and not verdict.get("reference_only")  # 兼容旧轮次中已判为仅供参考的记录。
        and not verdict.get("first_contact_requires_review")
    )


class Stopped(Exception):
    """用户点了停止。"""


def log_event(level: str, message: str) -> None:
    line = json.dumps(
        {"ts": time.strftime("%Y-%m-%d %H:%M:%S"), "level": level, "message": message},
        ensure_ascii=False,
    )
    try:
        path = ROOT / "data" / "console.log"
        path.parent.mkdir(parents=True, exist_ok=True)
        with path.open("a", encoding="utf-8") as handle:
            handle.write(line + "\n")
    except OSError:
        pass


def write_state(**fields) -> None:
    """给页面看的进度。写坏了不影响主流程。"""
    current = {}
    try:
        current = json.loads(STATE_PATH.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        pass
    current.update(fields)
    current["updated_at"] = time.time()
    try:
        STATE_PATH.parent.mkdir(parents=True, exist_ok=True)
        STATE_PATH.write_text(json.dumps(current, ensure_ascii=False), encoding="utf-8")
    except OSError:
        pass


def job_id_of(card: dict) -> str:
    match = _JOB_ID.search(str(card.get("job_url") or ""))
    if match:
        return match.group(1)
    raw = f"{card.get('job_title', '')}|{card.get('company', '')}"
    return "h" + hashlib.sha1(raw.encode("utf-8")).hexdigest()[:16]


def wait_verdict(task_id: int, timeout: float | None = None) -> dict:
    """等这一条的判定；期间检查停止标记。"""
    seconds = job_tasks.normalize_wait_timeout(timeout)
    started = time.monotonic()
    deadline = started + seconds if seconds else None
    notified = False
    while deadline is None or time.monotonic() < deadline:
        if STOP_PATH.exists():
            raise Stopped
        task = job_tasks.get(ROOT, task_id)
        if task is None:
            raise RuntimeError("任务不见了，队列可能被清空")
        if task["status"] == "judged":
            return task
        if task["status"] == "failed":
            raise RuntimeError(f"Agent 报告无法判断：{task['error']}")
        if deadline is None and not notified and time.monotonic() - started >= 300:
            state = "领取岗位" if task["status"] == "waiting" else "回写判定"
            log_event("info", f"仍在等待 Agent {state}，本轮继续等待；需要结束时可在网页停止。")
            notified = True
        time.sleep(1.0)
    raise TimeoutError(f"等了 {int(seconds)} 秒，没有收到这一条的判定")


def search_queries(config: dict) -> list[str]:
    """依次搜索已确认的具体搜索词；旧配置回退到求职方向或综合词。"""
    deliver_config.validate_search_scope(config)
    queries = []
    for value in config.get("search_terms") or config.get("directions") or []:
        if isinstance(value, str) and (query := value.strip()) and query not in queries:
            queries.append(query)
    if not queries:
        legacy = config.get("combined_query")
        if isinstance(legacy, str) and legacy.strip():
            queries.append(legacy.strip())
    return queries


class SearchTermProgress:
    """按已判定的有效 JD 评估当前搜索词产出，给四个平台共用切词阈值。"""

    def __init__(self, previous_levels: list[str] | None = None):
        self.reset(previous_levels)

    def reset(self, previous_levels: list[str] | None = None) -> None:
        self.samples = 0
        self.matches = 0
        self.uncertain = 0
        self.match_flags: list[bool] = []
        for level in previous_levels or []:
            self.record(level)

    def record(self, level: str) -> None:
        self.samples += 1
        is_match = level in ELIGIBLE_LEVELS
        self.match_flags.append(is_match)
        if is_match:
            self.matches += 1
        elif level == "UNCERTAIN":
            self.uncertain += 1

    def milestone_message(self) -> str:
        if (self.samples == SEARCH_TERM_SAMPLE_TARGET
                and self.matches / self.samples >= SEARCH_TERM_MIN_MATCH_RATE):
            return (f"前 {self.samples} 条有 {self.matches} 条完美/综合符合"
                    f"（{self.matches / self.samples:.0%}），继续查看后续 {SEARCH_TERM_BATCH_SIZE} 条")
        if (self.samples >= SEARCH_TERM_SAMPLE_TARGET + SEARCH_TERM_BATCH_SIZE
                and (self.samples - SEARCH_TERM_SAMPLE_TARGET) % SEARCH_TERM_BATCH_SIZE == 0):
            batch_matches = sum(self.match_flags[-SEARCH_TERM_BATCH_SIZE:])
            if batch_matches >= SEARCH_TERM_MIN_BATCH_MATCHES:
                start = self.samples - SEARCH_TERM_BATCH_SIZE + 1
                return (f"第 {start}–{self.samples} 条有 {batch_matches} 条完美/综合符合，"
                        f"继续查看后续 {SEARCH_TERM_BATCH_SIZE} 条")
        return ""

    def switch_reason(self) -> str:
        if (self.samples == SEARCH_TERM_SAMPLE_TARGET
                and self.matches / self.samples < SEARCH_TERM_MIN_MATCH_RATE):
            return (f"已判定 {self.samples} 条，完美/综合符合 {self.matches} 条，"
                    f"匹配率低于 {SEARCH_TERM_MIN_MATCH_RATE:.0%}")
        if (self.samples >= SEARCH_TERM_SAMPLE_TARGET + SEARCH_TERM_BATCH_SIZE
                and (self.samples - SEARCH_TERM_SAMPLE_TARGET) % SEARCH_TERM_BATCH_SIZE == 0):
            batch_matches = sum(self.match_flags[-SEARCH_TERM_BATCH_SIZE:])
            if batch_matches < SEARCH_TERM_MIN_BATCH_MATCHES:
                start = self.samples - SEARCH_TERM_BATCH_SIZE + 1
                return (f"第 {start}–{self.samples} 条只有 {batch_matches} 条完美/综合符合，"
                        f"少于 {SEARCH_TERM_MIN_BATCH_MATCHES} 条")
        if (self.samples == SEARCH_TERM_EARLY_CHECK
                and self.matches == 0 and self.uncertain == 0):
            return (f"前 {self.samples} 条没有完美/综合符合，也没有待确定岗位")
        return ""


def _open_search_progress(
    config: dict, queries: list[str], context: dict | None, send_levels: list[str],
) -> deliver_search_progress.SearchProgress | None:
    progress = deliver_search_progress.SearchProgress.open(ROOT, config, queries, context, send_levels)
    if progress and progress.resumed:
        log_event(
            "info",
            f"继续上次搜索：从搜索词 {progress.term_index + 1}/{len(queries)}「{queries[progress.term_index]}」接着查，"
            f"已记录 {len(progress.processed_job_ids)} 个岗位",
        )
    return progress


def _progress_seen(progress: deliver_search_progress.SearchProgress | None) -> set[str]:
    return progress.processed_job_ids if progress else set()


def _progress_mark(
    progress: deliver_search_progress.SearchProgress | None,
    job_id: str,
    level: str = "",
    *,
    term_index: int | None = None,
) -> None:
    if progress:
        progress.mark_processed(job_id, level, term_index=term_index)


def search_url(config: dict) -> str:
    """当前搜索词对应的搜索页地址；跟随话术后也回到同一搜索词。"""
    queries = search_queries(config)
    query = queries[0] if queries else ""
    return seeker.build_url(
        city=config.get("city", ""),
        query=query,
        # BOSS 使用固定薪资档位，保留下限以上的档，供判岗和发展参考。
        salary=",".join(deliver_config.salary_codes(config)),
        degree=config.get("degree", ""),
    )


def go_to_search(ws_url: str, config: dict) -> tuple[str, int]:
    """按本轮配置打开搜索页。返回地址和卡片数——地址留着补发话术后回来用。"""
    queries = search_queries(config)
    query = queries[0] if queries else ""
    url = search_url(config)
    count = seeker.navigate(ws_url, url)
    log_event("info", f"搜索页已就绪：{query or '（无关键词）'} · {count} 个岗位")
    return url, count


#: 找工作端聊天输入框和发送键。
#: BOSS 改版换过几次类名，所以按「先认类名、再按位置兜底」两层找；
#: 兜底那层要求候选唯一，多一个就放弃——宁可不发，也不能把话术打进搜索框。
_EDITOR_JS = r"""
  const _visible = (node) => {
    if (!node) return false;
    const rect = node.getBoundingClientRect();
    return rect.width > 0 && rect.height > 0;
  };
  const _read = (editor) => {
    if (!editor) return '';
    return (editor.tagName === 'TEXTAREA' || editor.tagName === 'INPUT')
      ? String(editor.value || '')
      : String(editor.innerText || '');
  };
  const findEditor = () => {
    const known = [
      '.chat-editor [contenteditable="true"]',
      '.chat-input[contenteditable="true"]',
      '#chat-input',
      '.chat-input-wrap textarea',
      '.message-editor [contenteditable="true"]',
      '.conversation-editor [contenteditable="true"]'
    ];
    for (const sel of known) {
      const node = [...document.querySelectorAll(sel)].find(_visible);
      if (node) return node;
    }
    // 无已知类名的编辑器必须位于可辨认的聊天区，不能把详情页的普通文本框当聊天。
    const rest = [...document.querySelectorAll('[contenteditable="true"], textarea')]
      .filter((node) => node.closest('.chat-room, .chat-content, .chat-conversation'))
      .filter(_visible)
      .filter((node) => node.getBoundingClientRect().top > window.innerHeight * 0.45);
    return rest.length === 1 ? rest[0] : null;
  };
  const findSend = (editor) => {
    const scope = editor.closest(
      '.chat-editor, .chat-input-wrap, .chat-op, .chat-footer, .chat-room, form'
    ) || document.body;
    const buttons = [...scope.querySelectorAll('button, a, [role="button"], .btn')]
      .filter(_visible)
      .filter((node) => /^发送$/.test((node.innerText || '').trim())
        || /btn-send|send-btn|send-button/.test(String(node.className || '')));
    return buttons.length === 1 ? buttons[0] : null;
  };
"""

_GREET_DIALOG_JS = """
const handleReceipt = (followup, allowDismiss) => {
  const dialogs = [...document.querySelectorAll('.greet-boss-dialog')].filter(_visible);
  if (!dialogs.length) return null;
  if (dialogs.length !== 1) return {error: '有多个可见的招呼回执'};
  const buttons = [...dialogs[0].querySelectorAll('button, a, [role="button"], .btn')].filter(_visible);
  if (followup) {
    const entries = buttons.filter(el => /^(继续沟通|去沟通|去聊天|进入聊天|继续聊天)$/.test(el.textContent.trim()));
    if (entries.length === 1) { entries[0].click(); return {clicked: true}; }
    if (entries.length > 1) return {error: '回执里的聊天入口不唯一'};
  }
  const stays = buttons.filter(el => el.textContent.trim() === '留在此页');
  if (allowDismiss && stays.length === 1) { stays[0].click(); return {dismissed: true}; }
  return {waiting: '招呼回执中尚无聊天入口'};
};
"""

# 只从刚操作的岗位打开会话。成功弹窗出现时，详情按钮可能仍是旧文案。
_OPEN_CHAT_JS = "(allowDismiss => {" + _EDITOR_JS + _GREET_DIALOG_JS + """
  const receipt = handleReceipt(true, allowDismiss);
  if (receipt) return receipt;
  if (findEditor()) return {ready: true};
  const buttons = [...document.querySelectorAll('.job-detail-op .op-btn-chat')].filter(_visible);
  if (buttons.length === 1 && buttons[0].textContent.trim() === '继续沟通') {
    buttons[0].click();
    return {clicked: true};
  }
  return {waiting: '岗位详情尚未显示继续沟通'};
})"""

_READY_JS = "(() => {" + _EDITOR_JS + "return {ready: !!findEditor()};})()"

_STAY_ON_JOB_JS = "(() => {" + _EDITOR_JS + _GREET_DIALOG_JS + "return handleReceipt(false, true);})()"


def _fill_script(message: str) -> str:
    text = json.dumps(message, ensure_ascii=False)
    return "(() => {" + _EDITOR_JS + """
  const message = """ + text + """;
  const editor = findEditor();
  if (!editor) return {ok: false, reason: 'editor_not_found'};
  if (_read(editor).trim()) return {ok: false, reason: 'editor_not_empty'};
  editor.focus();
  if (editor.tagName === 'TEXTAREA' || editor.tagName === 'INPUT') {
    // react / vue 会拦住直接赋值，走原型上的 setter 再补一个 input 事件。
    const proto = editor.tagName === 'TEXTAREA'
      ? HTMLTextAreaElement.prototype : HTMLInputElement.prototype;
    const setter = Object.getOwnPropertyDescriptor(proto, 'value').set;
    setter.call(editor, message);
    editor.dispatchEvent(new Event('input', {bubbles: true}));
  } else {
    const inserted = document.execCommand('insertText', false, message);
    if (!inserted) {
      editor.textContent = message;
      editor.dispatchEvent(new Event('input', {bubbles: true}));
    }
  }
  if (_read(editor).replace(/\\s+/g, ' ').trim() !== message.replace(/\\s+/g, ' ').trim()) {
    return {ok: false, reason: 'fill_mismatch'};
  }
  editor.setAttribute('data-ra-filled', '1');
  return {ok: true};
})()"""


_SEND_JS = "(() => {" + _EDITOR_JS + """
  const editor = findEditor();
  if (!editor) return {ok: false, reason: 'editor_not_found'};
  const button = findSend(editor);
  if (!button) return {ok: false, reason: 'send_not_unique'};
  button.click();
  return {ok: true};
})()"""


def _verify_script(message: str) -> str:
    """发送成功：输入框被清空，或者这句话已经出现在聊天记录里。

    两个条件分开判——只看清空会漏「发完又换了个输入框」，只看文本会被
    输入框里的残字骗到。
    """
    marker = json.dumps(message[:16], ensure_ascii=False)
    return "(() => {" + _EDITOR_JS + """
  const marker = """ + marker + """;
  const editor = findEditor();
  const typed = _read(editor);
  if (editor && !typed.trim()) return {cleared: true, via: 'editor_cleared'};
  if (!marker) return {cleared: false};
  const body = (document.body.innerText || '').replace(/\\s+/g, ' ');
  if (!body.includes(marker)) return {cleared: false};
  // 这句话还留在输入框里，说明按钮点了但没发出去。
  if (typed && typed.replace(/\\s+/g, ' ').includes(marker)) return {cleared: false};
  return {cleared: true, via: 'bubble'};
})()"""


def open_chat(ws_url: str, timeout: float = 8.0) -> dict:
    """优先使用本岗位的招呼回执，或等详情按钮刷新，只进入会话一次。"""
    start = time.monotonic()
    deadline = start + timeout
    clicked = dismissed = False
    reason = "未找到当前岗位的聊天入口"
    while time.monotonic() < deadline:
        allow_dismiss = not dismissed and time.monotonic() - start >= 1
        script = _READY_JS if clicked else _OPEN_CHAT_JS + ("(true)" if allow_dismiss else "(false)")
        state = seeker.evaluate(ws_url, script) or {}
        if state.get("ready"):
            return {"ok": True, "state": "opened" if clicked else "already_open"}
        if state.get("error"):
            return {"ok": False, "state": state["error"]}
        if state.get("clicked"):
            clicked = True
            reason = "已打开当前岗位的聊天入口，未看到输入框"
        elif state.get("dismissed"):
            dismissed = True
        elif state.get("waiting"):
            reason = state["waiting"]
        time.sleep(0.4)
    return {"ok": False, "state": f"首次招呼已确认，{reason}"}


def send_followup(ws_url: str, message: str, verify_seconds: float = 8.0) -> dict:
    """填话术 → 点发送 → 等它真的发出去。

    每一步都要能判定：输入框打不开、填进去的字和话术对不上、发送键不唯一，
    一律不发。发出去收不回来，少发一条只是少一次机会。
    """
    text = " ".join(str(message or "").split())
    if not text:
        return {"sent": False, "state": "empty_message"}

    filled = seeker.evaluate(ws_url, _fill_script(text)) or {}
    if not filled.get("ok"):
        return {"sent": False, "state": filled.get("reason") or "fill_failed"}
    time.sleep(0.3)

    clicked = seeker.evaluate(ws_url, _SEND_JS) or {}
    if not clicked.get("ok"):
        return {"sent": False, "state": clicked.get("reason") or "send_failed"}

    deadline = time.time() + max(2.0, verify_seconds)
    while time.time() < deadline:
        time.sleep(0.5)
        state = seeker.evaluate(ws_url, _verify_script(text)) or {}
        if state.get("cleared"):
            return {"sent": True, "state": state.get("via") or "editor_cleared"}
    return {"sent": False, "state": "not_confirmed"}


def click_chat(ws_url: str, *, keep_greet_dialog: bool = False) -> dict:
    """点「立即沟通」。返回 {ok, confirmed}：confirmed=False 表示点了但没看到结果。"""
    clicked = seeker.evaluate(ws_url, """(() => {
      const btn = document.querySelector('.job-detail-op .op-btn-chat');
      if (!btn) return {ok: false, error: '详情里没有「立即沟通」按钮'};
      const before = (btn.textContent || '').trim();
      if (before.includes('继续沟通')) return {alreadyContacted: true};
      if (!before.includes('立即沟通')) return {ok: false, error: '当前按钮不是「立即沟通」'};
      btn.click();
      return {ok: true, before: before};
    })()""") or {}
    if clicked.get("alreadyContacted"):
        return {"already_contacted": True}
    if not clicked.get("ok"):
        return {"ok": False, "error": clicked.get("error") or "按钮没点上"}

    deadline = time.time() + 8
    while time.time() < deadline:
        state = seeker.evaluate(ws_url, """(() => {
          const btn = document.querySelector('.job-detail-op .op-btn-chat');
          const text = btn ? (btn.textContent || '').trim() : '';
          // 这些弹窗关了之后 DOM 还留在页面上，必须看尺寸才算数，
          // 否则「已经发过了」会被当成「又要我上传简历」。
          const shown = sel => [...document.querySelectorAll(sel)].some(el => {
            const r = el.getBoundingClientRect();
            return r.width > 0 && r.height > 0;
          });
          return {
            text: text,
            needResume: shown('.upload-resume-dialog'),
            greet: shown('.greet-boss-dialog'),
            chat: shown('.chat-content, .chat-conversation, .chat-editor, .chat-room'),
          };
        })()""") or {}
        if state.get("needResume"):
            return {"ok": False, "needResume": True,
                    "error": "账号没有附件简历，BOSS 要求先上传简历才能打招呼"}
        if state.get("greet") or "继续沟通" in state.get("text", "") or state.get("chat"):
            if state.get("greet") and not keep_greet_dialog:
                seeker.evaluate(ws_url, _STAY_ON_JOB_JS)
            time.sleep(0.4)
            return {"ok": True, "confirmed": True}
        time.sleep(0.5)
    # 点了但没看到确认——不重试，交给人看一眼，免得发两次。
    return {"ok": True, "confirmed": False}


def followup_after_greet(ws_url: str, message: str, title: str) -> str:
    """打完招呼补发跟随话术，返回失败说明；发成功返回空串。

    话术是附加动作，失败不推翻「已投递」——招呼已经发出去了，那条记录
    还是成立的。但失败原因要带回去写进岗位记录，别让它悄悄消失。
    """
    opened = open_chat(ws_url)
    if not opened.get("ok"):
        log_event("warn", f"{title}：跟随话术没发出去——{opened.get('state')}")
        return f"跟随话术没发出去（{opened.get('state')}）"
    result = send_followup(ws_url, message)
    if result.get("sent"):
        log_event("info", f"{title}：跟随话术已发送")
        return ""
    log_event("warn", f"{title}：跟随话术没发出去——{result.get('state')}")
    return f"跟随话术没发出去（{result.get('state')}）"


def run(
    limit: int, timeout: float, send: bool, eligible_target: int | None = None, run_id: str | None = None,
    *, review_job_id: str | None = None,
    auto_send_levels: list[str] | None = None,
) -> int:
    context = None
    if run_id is not None:
        delivery = deliver_workflow.get_run(ROOT, run_id)
        if not delivery or not deliver_workflow.mark_running(ROOT, run_id):
            raise RuntimeError("这轮找岗任务不存在或已开始。")
        context = delivery["context"]
    try:
        if review_job_id is not None:
            if not run_id or not context:
                raise RuntimeError("历史岗位复评需要从网页用当前已确认的简历启动。")
            return _run_job_review(review_job_id, timeout, run_id, context)
        config = context["config"] if context else deliver_config.load(ROOT)
        selected = deliver_config.send_levels_for_run(config, send, selected=auto_send_levels)
        send = bool(selected)
        # 当前页面为单选；老配置若仍带 platforms 数组，按顺序取第一个已接入平台。
        platform = deliver_config.run_platform(config)
        if platform is None:
            raise RuntimeError("这个平台还没接入自动投递")
        if platform == "zhilian":
            return _run_zhaopin(limit, timeout, send, eligible_target, run_id, context, selected)
        if platform == "liepin":
            return _run_liepin(limit, timeout, send, eligible_target, run_id, context, selected)
        if platform == "qiancheng":
            return _run_qiancheng(limit, timeout, send, eligible_target, run_id, context, selected)
        return _run(limit, timeout, send, eligible_target, run_id, context, selected)
    except Exception as exc:
        if run_id is not None:
            deliver_workflow.finish_run(ROOT, run_id, "failed", str(exc))
        raise


def _judgement_inputs(config: dict, run_id: str | None, context: dict | None) -> dict:
    other_requirements = config.get("work_schedule_preference") or ""
    inputs = {
        "directions": config.get("directions") or [],
        "keywords": config.get("keywords") or [],
        "other_requirements": other_requirements,
        "work_schedule_preference": other_requirements,
        "salary_range_k": deliver_config.salary_range(config),
        "salary_accept_k": deliver_config.acceptable_range(config),
    }
    if context:
        inputs.update(
            run_id=run_id, decision_version=context["decision_version"],
            resume_analysis_id=context["analysis_id"], resume_filename=context.get("resume_filename", ""),
            verdict_schema_version=job_tasks.CATEGORIZED_VERDICT_VERSION,
            user_added_keywords=context.get("user_added_keywords", []),
        )
    return inputs


def _run_job_review(job_id: str, timeout: float, run_id: str, context: dict) -> int:
    write_state(
        running=True, mode="review", review_job_id=job_id, run_id=run_id, limit=1,
        started_at=time.strftime("%Y-%m-%d %H:%M:%S"), finished_at="", done=0, eligible=0, sent=0,
        target_mode="", target_levels=[], target_progress=0, unverified=0,
        eligible_target=None, send=False, auto_send_levels=[], current={}, error="", summary="",
    )
    status, summary, error = "finished", "岗位已按当前简历重新判定", ""
    try:
        if STOP_PATH.exists():
            raise Stopped
        saved = job_store.get(ROOT, job_id)
        job_url = (saved or {}).get("job_url")
        if not job_url or not job_url.strip():
            raise RuntimeError("找不到岗位原始链接，需要当前 JD 才能复评。")
        task = job_tasks.create(ROOT, {
            "job_id": job_id, "job_url": job_url, "jd_source": "live_required",
            **_judgement_inputs(context["config"], run_id, context),
        })
        write_state(current={"title": saved["title"], "company": saved["company"],
                             "task_id": task["task_id"], "waiting": True})
        wait_verdict(task["task_id"], timeout)
    except Stopped:
        status, summary = "stopped", "已停止复评"
    except (TimeoutError, RuntimeError) as exc:
        status, summary, error = "failed", "岗位复评未完成", str(exc)
    finally:
        STOP_PATH.unlink(missing_ok=True)
    write_state(running=False, finished_at=time.strftime("%Y-%m-%d %H:%M:%S"),
                done=int(status == "finished"), current={}, summary=summary, error=error)
    deliver_workflow.finish_run(ROOT, run_id, status, error)
    log_event({"finished": "success", "stopped": "warn", "failed": "error"}[status], error or summary)
    return int(status == "failed")


def _run(
    limit: int, timeout: float, send: bool, eligible_target: int | None,
    run_id: str | None, context: dict | None, auto_send_levels: list[str] | None = None,
) -> int:
    config = context["config"] if context else deliver_config.load(ROOT)
    selected = deliver_config.send_levels_for_run(config, send, selected=auto_send_levels)
    send = bool(selected)
    eligible_target = _run_target(config, eligible_target)
    limit = max(1, min(limit, MAX_JUDGED_PER_RUN))
    STARTED = time.strftime("%Y-%m-%d %H:%M:%S")
    write_state(
        running=True, started_at=STARTED, finished_at="", done=0, eligible=0, sent=0,
        limit=limit, send=send, auto_send_levels=selected,
        **_target_state(eligible_target, selected, 0, 0, 0),
        current={}, error="", summary="",
        run_id=run_id, mode="delivery", review_job_id="",
    )
    if run_id is None and STOP_PATH.exists():
        STOP_PATH.unlink()

    queries = search_queries(config)
    if not config.get("directions") or not queries:
        raise RuntimeError("还没有确认过的找岗方向，先在页面里确认并保存")

    try:
        pages = seeker.list_pages(seeker.DEFAULT_ENDPOINT)
    except OSError:
        raise RuntimeError("应聘专用浏览器没开：先启动它并登录 BOSS 求职端") from None
    page = seeker.pick_geek_page(pages)
    if page is None:
        # 没登录时 BOSS 会把人弹到 zhipin.com/web/user 的扫码页，这里要说清楚。
        if any("zhipin.com" in str(p.get("url") or "") for p in pages):
            raise RuntimeError("BOSS 还没登录：应聘专用浏览器停在登录页，先扫码登录再开始")
        raise RuntimeError("应聘专用浏览器没开，或者没有停在 BOSS 求职页")
    ws_url = page["webSocketDebuggerUrl"]

    search_progress = _open_search_progress(config, queries, context, selected)
    direction_index = search_progress.term_index if search_progress else 0
    term_progress = SearchTermProgress(
        search_progress.levels_for(direction_index) if search_progress else None
    )
    search_page, _ = go_to_search(ws_url, {
        **config, "directions": [queries[direction_index]],
        "search_terms": [queries[direction_index]], "combined_query": "",
    })
    write_state(search_query=queries[direction_index], search_direction_index=direction_index + 1,
                search_direction_count=len(queries))
    # 抓取和初筛都用「含浮动」的区间：浮动就是拿来多抓一点的。
    # expected 只负责告诉判定侧「哪段才是真正的期望」，别把放宽进来的当成同档。
    judgement_inputs = _judgement_inputs(config, run_id, context)
    salary_band = judgement_inputs["salary_accept_k"]
    send_limit = eligible_target
    allow_send = send

    seen: set[str] = _progress_seen(search_progress)
    index = 0
    done = 0
    eligible = 0
    sent = 0
    unverified = 0

    def can_continue() -> bool:
        if done >= limit:
            return False
        progress = sent + unverified if send else eligible
        return progress < eligible_target

    def next_direction() -> bool:
        nonlocal direction_index, search_page, index
        if direction_index + 1 >= len(queries):
            if search_progress:
                search_progress.mark_complete()
            log_event("info", "已确认的搜索词都已查看，本轮结束")
            return False
        if STOP_PATH.exists():
            raise Stopped
        direction_index += 1
        term_progress.reset()
        if search_progress:
            search_progress.advance(direction_index)
        index = 0
        query = queries[direction_index]
        log_event("info", f"切换搜索词 {direction_index + 1}/{len(queries)}：{query}")
        search_page, _ = go_to_search(ws_url, {
            **config, "directions": [query], "search_terms": [query], "combined_query": "",
        })
        write_state(search_query=query, search_direction_index=direction_index + 1)
        return True

    try:
        while can_continue():
            if STOP_PATH.exists():
                raise Stopped
            switch_reason = term_progress.switch_reason()
            if switch_reason:
                log_event("info", f"{queries[direction_index]}：{switch_reason}，切换搜索词")
                if next_direction():
                    continue
                break
            cards = (seeker.evaluate(ws_url, seeker._LIST_JS) or {}).get("jobs") or []
            if index >= len(cards):
                before_ids = {job_id_of(card) for card in cards}
                loaded = seeker.scroll_more(ws_url)
                cards = (seeker.evaluate(ws_url, seeker._LIST_JS) or {}).get("jobs") or []
                # 重复追加相同卡片也算到头，避免列表数量增长却永远没有新岗位。
                has_new_cards = bool({job_id_of(card) for card in cards} - before_ids)
                if not loaded or index >= len(cards) or not has_new_cards:
                    log_event("info", f"{queries[direction_index]}：列表已无新增岗位")
                    if next_direction():
                        continue
                    break

            card = cards[index]
            job_id = job_id_of(card)
            if job_id in seen:
                index += 1
                continue
            seen.add(job_id)

            # 先用列表上的薪资挡一道：明确低于下限的岗位跳过，
            # 每次点开都是一次页面操作，累积起来就是风控风险。
            card_salary = seeker.with_salary(dict(card)).get("salary") or ""
            if deliver_config.below_salary_floor(card_salary, salary_band):
                log_event(
                    "info",
                    f"{card['job_title']}：{card_salary or '薪资未知'} 低于底线 {salary_band[0]}K，不点开",
                )
                _progress_mark(search_progress, job_id)
                index += 1
                continue

            opened = seeker.evaluate(ws_url, seeker._OPEN_JS % index) or {}
            if not opened.get("ok"):
                raise RuntimeError(opened.get("error") or "打不开这张卡片")

            detail = seeker.wait_detail(ws_url, card["job_title"])
            if not detail.get("ready") or detail.get("title_mismatch"):
                raise RuntimeError(f"详情没打开：{card['job_title']}（标题对不上）")
            scraped_at = time.strftime("%Y-%m-%d %H:%M:%S")
            detail = seeker.with_salary(dict(detail))

            salary = detail.get("salary") or card_salary
            if deliver_config.monthly_salary_band(salary) is None and deliver_config.monthly_salary_band(card_salary) is not None:
                salary = card_salary
            if deliver_config.below_salary_floor(salary, salary_band):
                log_event(
                    "info",
                    f"{card['job_title']}：{detail.get('salary') or '薪资未知'} 低于底线 {salary_band[0]}K，跳过",
                )
                _progress_mark(search_progress, job_id)
                index += 1
                continue

            job = {
                "job_id": job_id,
                "platform": "boss",
                "title": detail.get("job_title") or card["job_title"],
                "company": card.get("company") or "",
                "salary": salary,
                "location": card.get("location") or "",
                "experience": card.get("experience") or "",
                "degree": card.get("degree") or "",
                "tags": card.get("tags") or [],
                "jd_text": detail.get("jd_text") or "",
                "scraped_at": scraped_at,
                "job_url": card.get("job_url") or "",
                "hr_name": detail.get("boss_info") or "",
                **judgement_inputs,
            }
            if not job["jd_text"]:
                raise RuntimeError(f"没读到 JD：{job['title']}")
            write_state(current={"title": job["title"], "company": job["company"]})
            task = job_tasks.create(ROOT, job)
            if task["status"] == "judged":
                verdict = task["verdict"]
                job_store.persist_missing_verdict(ROOT, task["job"], verdict)
                log_event("info", f"{job['title']}：这条以前判过，直接用旧结论")
            else:
                write_state(current={"title": job["title"], "company": job["company"],
                                     "task_id": task["task_id"], "waiting": True})
                task = wait_verdict(task["task_id"], timeout)
                verdict = task["verdict"]

            level = verdict["level"]
            done += 1
            term_progress.record(level)
            if message := term_progress.milestone_message():
                log_event("info", f"{queries[direction_index]}：{message}")
            if level in ELIGIBLE_LEVELS:
                saved = job_store.get(ROOT, job_id)
                if (saved and saved["status"] in {"new", "queued"}
                        and saved["contact_status"] in {"", "pending"}):
                    eligible += 1
            current = {"title": job["title"], "level": level}
            write_state(done=done, eligible=eligible, current=current,
                        **_target_state(eligible_target, selected, eligible, sent, unverified))
            log_event("info", f"{job['title']} · {level} · 已判定")

            if _should_auto_send(verdict, selected, allow_send=allow_send,
                                 sent=sent, unverified=unverified, send_limit=send_limit):
                if PACING_ENABLED:
                    pause(random.uniform(*PACE_BEFORE_CHAT_RANGE))
                if STOP_PATH.exists():
                    raise Stopped
                if job_store.reserve_contact(ROOT, job_id):
                    result = click_chat(ws_url)
                    if result.get("already_contacted"):
                        job_store.record_contact(ROOT, job_id, "contacted", "平台显示已有沟通记录。")
                    elif result.get("ok") and result.get("confirmed"):
                        job_store.record_contact(ROOT, job_id, "contacted", confirmed_now=True)
                        sent += 1
                        write_state(sent=sent, **_target_state(eligible_target, selected, eligible, sent, unverified))
                        log_event("success", f"{job['title']} · 已沟通")
                    elif result.get("ok"):
                        unverified += 1
                        job_store.record_contact(
                            ROOT, job_id, "unverified", "已点击「立即沟通」，平台回执待核实。",
                        )
                        write_state(**_target_state(eligible_target, selected, eligible, sent, unverified))
                    else:
                        job_store.record_contact(
                            ROOT, job_id, "pending", result.get("error") or "沟通失败。",
                        )
            _progress_mark(search_progress, job_id, level, term_index=direction_index)
            index += 1
            if can_continue():
                pacing_between_jobs()

        progress = sent + unverified if send else eligible
        label = "发送" if send else "筛选"
        summary = f"本次{label} {progress} / {eligible_target} 个，已判定 {done} 个，确认沟通 {sent} 个"
        if unverified:
            summary += f"，沟通待核实 {unverified} 个"
        if not send:
            summary += "（暂不自动发送）"
        write_state(running=False, finished_at=time.strftime("%Y-%m-%d %H:%M:%S"),
                    done=done, sent=sent, summary=summary, current={})
        if run_id is not None:
            deliver_workflow.finish_run(ROOT, run_id, "finished", eligible=eligible, contacted=sent)
        log_event("success", summary)
        return 0
    except Stopped:
        summary = f"已停止，本轮可投递 {eligible} 个，已判定 {done} 个，确认沟通 {sent} 个"
        write_state(running=False, finished_at=time.strftime("%Y-%m-%d %H:%M:%S"),
                    done=done, sent=sent, summary=summary, error="", current={})
        if run_id is not None:
            deliver_workflow.finish_run(ROOT, run_id, "stopped", eligible=eligible, contacted=sent)
        log_event("warn", summary)
        return 0
    except (TimeoutError, RuntimeError) as exc:
        message = str(exc)
        write_state(running=False, finished_at=time.strftime("%Y-%m-%d %H:%M:%S"),
                    done=done, sent=sent, error=message, current={})
        if run_id is not None:
            deliver_workflow.finish_run(ROOT, run_id, "failed", message, eligible=eligible, contacted=sent)
        log_event("error", f"本轮已停止：{message}")
        return 1
    finally:
        if STOP_PATH.exists():
            STOP_PATH.unlink()


def _run_zhaopin(
    limit: int, timeout: float, send: bool, eligible_target: int | None,
    run_id: str | None, context: dict | None, auto_send_levels: list[str] | None = None,
) -> int:
    """智联专用的一轮：按搜索词顺序搜索，JD 直接随列表返回，不用逐条点开。

    跟 BOSS 的差别：
    - 没有「打招呼」，投递 = 立即投递 → 选简历 → 投递简历，不可撤回；
    - 没有跟随话术（列表页没有聊天入口）；
    - 同一轮里点开岗位只是为了投递，判定用列表带回来的 JD。
    """
    config = context["config"] if context else deliver_config.load(ROOT)
    selected = deliver_config.send_levels_for_run(config, send, selected=auto_send_levels)
    send = bool(selected)
    eligible_target = _run_target(config, eligible_target)
    limit = max(1, min(limit, MAX_JUDGED_PER_RUN))
    STARTED = time.strftime("%Y-%m-%d %H:%M:%S")
    write_state(
        running=True, started_at=STARTED, finished_at="", done=0, eligible=0, sent=0,
        limit=limit, send=send, auto_send_levels=selected,
        **_target_state(eligible_target, selected, 0, 0, 0),
        current={}, error="", summary="",
        run_id=run_id, mode="delivery", review_job_id="",
    )
    if run_id is None and STOP_PATH.exists():
        STOP_PATH.unlink()

    queries = search_queries(config)
    if not config.get("directions") or not queries:
        raise RuntimeError("还没有确认过的找岗方向，先在页面里确认并保存")

    try:
        pages = seeker.list_pages(seeker.DEFAULT_ENDPOINT)
    except OSError:
        raise RuntimeError("应聘专用浏览器没开：先启动它并登录智联") from None
    page = next((p for p in pages if "zhaopin.com" in str(p.get("url") or "")), None)
    if page is None:
        raise RuntimeError("应聘专用浏览器没有停在智联页面，先点「打开应聘页」")
    ws_url = page["webSocketDebuggerUrl"]
    if _login_wall(ws_url):
        raise RuntimeError("智联还没登录：先在应聘专用浏览器窗口里扫码登录，再开始")

    search_progress = _open_search_progress(config, queries, context, selected)
    direction_index = search_progress.term_index if search_progress else 0
    term_progress = SearchTermProgress(
        search_progress.levels_for(direction_index) if search_progress else None
    )
    keyword = queries[direction_index]
    judgement_inputs = _judgement_inputs(config, run_id, context)
    salary_band = judgement_inputs["salary_accept_k"]
    send_limit = eligible_target
    allow_send = send

    seen: set[str] = _progress_seen(search_progress)
    direction_seen: set[str] = set()
    index = 0
    page_no = 1
    done = 0
    eligible = 0
    sent = 0
    unverified = 0

    def can_continue() -> bool:
        if done >= limit:
            return False
        progress = sent + unverified if send else eligible
        return progress < eligible_target

    def open_direction() -> dict:
        if STOP_PATH.exists():
            raise Stopped
        page_data = zhaopin.navigate(ws_url, zhaopin.build_url(config, keyword))
        if not page_data.get("ok"):
            raise RuntimeError(page_data.get("error") or "智联搜索页没打开")
        write_state(search_query=keyword, search_direction_index=direction_index + 1,
                    search_direction_count=len(queries))
        log_event("info", f"搜索词 {direction_index + 1}/{len(queries)}：{keyword} · {len(page_data.get('jobs') or [])} 个岗位")
        return page_data

    def next_direction() -> bool:
        nonlocal direction_index, keyword, page_no, index, data
        if direction_index + 1 >= len(queries):
            if search_progress:
                search_progress.mark_complete()
            log_event("info", "已确认的搜索词都已查看，本轮结束")
            return False
        direction_index += 1
        keyword = queries[direction_index]
        term_progress.reset()
        if search_progress:
            search_progress.advance(direction_index)
        page_no = 1
        index = 0
        direction_seen.clear()
        data = open_direction()
        return True

    def card_id(card: dict) -> str:
        return str(card.get("job_id") or "").strip() or hashlib.md5(
            f"{card.get('title')}|{card.get('company')}".encode("utf-8")
        ).hexdigest()[:16]

    try:
        data = open_direction()

        while can_continue():
            if STOP_PATH.exists():
                raise Stopped
            switch_reason = term_progress.switch_reason()
            if switch_reason:
                log_event("info", f"{keyword}：{switch_reason}，切换搜索词")
                if next_direction():
                    continue
                break
            jobs = data.get("jobs") or []
            if index >= len(jobs):
                if not jobs:
                    log_event("info", f"{keyword}：当前页没有岗位")
                    if next_direction():
                        continue
                    break
                page_no += 1
                if page_no > zhaopin.MAX_PAGES:
                    log_event("info", f"{keyword}：翻到最后一页")
                    if next_direction():
                        continue
                    break
                data = zhaopin.navigate(ws_url, zhaopin.build_url(config, keyword, page_no))
                index = 0
                if not data.get("ok"):
                    raise RuntimeError(data.get("error") or f"智联第 {page_no} 页没打开")
                next_jobs = data.get("jobs") or []
                if not next_jobs or all(card_id(card) in direction_seen for card in next_jobs):
                    log_event("info", f"{keyword}：第 {page_no} 页已无新增岗位")
                    if next_direction():
                        continue
                    break
                log_event("info", f"第 {page_no} 页：{len(data['jobs'])} 个岗位")
                continue

            card = jobs[index]
            job_id = card_id(card)
            direction_seen.add(job_id)
            if job_id in seen:
                index += 1
                continue
            seen.add(job_id)

            if card.get("applied"):
                log_event("info", f"{card.get('title')}：平台显示已经投过，跳过")
                _progress_mark(search_progress, job_id)
                index += 1
                continue
            if deliver_config.below_salary_floor(card.get("salary") or "", salary_band):
                log_event(
                    "info",
                    f"{card.get('title')}：{card.get('salary') or '薪资未知'} 低于底线 {salary_band[0]}K，跳过",
                )
                _progress_mark(search_progress, job_id)
                index += 1
                continue
            jd_text = card.get("jd_text") or ""
            if not jd_text.strip():
                log_event("info", f"{card.get('title')}：没有 JD，跳过")
                index += 1
                continue

            location = " ".join(part for part in (card.get("city"), card.get("district")) if part)
            job = {
                "job_id": job_id,
                "platform": "zhilian",
                "title": card.get("title") or "",
                "company": card.get("company") or "",
                "salary": card.get("salary") or "",
                "location": location,
                "experience": card.get("experience") or "",
                "degree": card.get("education") or "",
                "tags": [card.get("industry") or "", card.get("work_type") or ""],
                "jd_text": jd_text,
                "scraped_at": time.strftime("%Y-%m-%d %H:%M:%S"),
                "job_url": card.get("job_url") or "",
                "hr_name": card.get("hr_name") or "",
                **judgement_inputs,
            }
            write_state(current={"title": job["title"], "company": job["company"]})
            task = job_tasks.create(ROOT, job)
            if task["status"] == "judged":
                verdict = task["verdict"]
                job_store.persist_missing_verdict(ROOT, task["job"], verdict)
                log_event("info", f"{job['title']}：这条以前判过，直接用旧结论")
            else:
                write_state(current={"title": job["title"], "company": job["company"],
                                     "task_id": task["task_id"], "waiting": True})
                task = wait_verdict(task["task_id"], timeout)
                verdict = task["verdict"]

            level = verdict["level"]
            done += 1
            term_progress.record(level)
            if message := term_progress.milestone_message():
                log_event("info", f"{keyword}：{message}")
            if level in ELIGIBLE_LEVELS:
                saved = job_store.get(ROOT, job_id)
                if (saved and saved["status"] in {"new", "queued"}
                        and saved["contact_status"] in {"", "pending"}):
                    eligible += 1
            write_state(done=done, eligible=eligible, current={"title": job["title"], "level": level},
                        **_target_state(eligible_target, selected, eligible, sent, unverified))
            log_event("info", f"{job['title']} · {level} · 已判定")

            if (job_tasks.formal_application_decision(verdict) == "PASS"
                    and _should_auto_send(verdict, selected, allow_send=allow_send,
                                          sent=sent, unverified=unverified, send_limit=send_limit)):
                if PACING_ENABLED:
                    pause(random.uniform(*PACE_BEFORE_APPLY_RANGE))
                if STOP_PATH.exists():
                    raise Stopped
                if job_store.reserve_contact(ROOT, job_id):
                    result = zhaopin.apply_job(ws_url, index, job["title"])
                    if result.get("already"):
                        job_store.record_contact(ROOT, job_id, "contacted", "平台显示已投递过。")
                        job_store.update_fields(ROOT, job_id, {"status": "applied"})
                    elif result.get("ok") and result.get("applied"):
                        job_store.record_contact(ROOT, job_id, "contacted", confirmed_now=True)
                        # 智联的「投递」就是交简历，跟 BOSS 的打招呼不同，直接记成已投递。
                        job_store.update_fields(ROOT, job_id, {"status": "applied"})
                        sent += 1
                        write_state(sent=sent, **_target_state(eligible_target, selected, eligible, sent, unverified))
                        log_event("success", f"{job['title']} · 已投递")
                    elif result.get("unverified") or result.get("ok"):
                        unverified += 1
                        note = result.get("state") or result.get("error") or "投递结果待核实"
                        job_store.record_contact(ROOT, job_id, "unverified", note)
                        write_state(**_target_state(eligible_target, selected, eligible, sent, unverified),
                                    summary=f"本轮已停止，确认投递 {sent} 个，投递待核实 {unverified} 个")
                        raise RuntimeError(f"{job['title']}：{note}。本轮已停止，请核实原岗位的投递状态。")
                    else:
                        job_store.record_contact(
                            ROOT, job_id, "pending",
                            result.get("state") or result.get("error") or "投递失败。",
                        )
                        log_event("warn", f"{job['title']}：投递没走完——{result.get('state')}")
            _progress_mark(search_progress, job_id, level, term_index=direction_index)
            index += 1
            if can_continue():
                pacing_between_jobs()

        progress = sent + unverified if send else eligible
        label = "发送" if send else "筛选"
        summary = f"本次{label} {progress} / {eligible_target} 个，已判定 {done} 个，确认投递 {sent} 个"
        if unverified:
            summary += f"，投递待核实 {unverified} 个"
        if not send:
            summary += "（暂不自动发送）"
        write_state(running=False, finished_at=time.strftime("%Y-%m-%d %H:%M:%S"),
                    done=done, sent=sent, summary=summary, current={})
        if run_id is not None:
            deliver_workflow.finish_run(ROOT, run_id, "finished", eligible=eligible, contacted=sent)
        log_event("success", summary)
        return 0
    except Stopped:
        summary = f"已停止，本轮可投递 {eligible} 个，已判定 {done} 个，确认投递 {sent} 个"
        write_state(running=False, finished_at=time.strftime("%Y-%m-%d %H:%M:%S"),
                    done=done, sent=sent, summary=summary, error="", current={})
        if run_id is not None:
            deliver_workflow.finish_run(ROOT, run_id, "stopped", eligible=eligible, contacted=sent)
        log_event("warn", summary)
        return 0
    except (TimeoutError, RuntimeError) as exc:
        message = str(exc)
        write_state(running=False, finished_at=time.strftime("%Y-%m-%d %H:%M:%S"),
                    done=done, sent=sent, error=message, current={})
        if run_id is not None:
            deliver_workflow.finish_run(ROOT, run_id, "failed", message, eligible=eligible, contacted=sent)
        log_event("error", f"本轮已停止：{message}")
        return 1
    finally:
        if STOP_PATH.exists():
            STOP_PATH.unlink()




def _login_wall(ws_url: str) -> bool:
    """页面是不是停在登录墙。未登录时站点通常不是报错，而是渲染一个扫码页，
    脚本只看到「0 个岗位」，容易误判成「这个关键词没结果」。"""
    try:
        text = str(seeker.evaluate(ws_url, "document.body.innerText.slice(0, 400)") or "")
    except Exception:  # noqa: BLE001
        return False
    return bool(re.search(r"扫码登录|登录/注册|验证码登录", text))


def _run_liepin(
    limit: int, timeout: float, send: bool, eligible_target: int | None,
    run_id: str | None, context: dict | None, auto_send_levels: list[str] | None = None,
) -> int:
    """猎聘一轮：搜索 → 逐条开详情读 JD → 判档 → 点「聊一聊」打招呼。

    猎聘的风控比 BOSS 敏感得多：短时间内连续打开岗位详情会被判「异常访问」，
    直接拦到短信验证页。所以这里刻意放慢（每条 4~8 秒），读不到 JD 就跳过，
    不重试、不硬闯——宁可这一轮少判几个。

    和另外两家的差别：
    - 列表不带 JD，必须逐条打开 /job/<id>.shtml 才能读到「职位介绍」；
    - 有的岗位只能「马上网申」（跳外站），只有 .apply-box 里有「聊一聊」的能站内打招呼；
    - 「聊一聊」由平台自动发一条默认招呼语，不需要我们输入内容。
    """
    config = context["config"] if context else deliver_config.load(ROOT)
    selected = deliver_config.send_levels_for_run(config, send, selected=auto_send_levels)
    send = bool(selected)
    city = str(config.get("city") or "").strip()
    if not city:
        raise RuntimeError("还没填城市：猎聘靠它筛岗位，先在页面「城市」里填一个再跑")
    eligible_target = _run_target(config, eligible_target)
    limit = max(1, min(limit, MAX_JUDGED_PER_RUN))
    STARTED = time.strftime("%Y-%m-%d %H:%M:%S")
    write_state(
        running=True, started_at=STARTED, finished_at="", done=0, eligible=0, sent=0,
        limit=limit, send=send, auto_send_levels=selected,
        **_target_state(eligible_target, selected, 0, 0, 0),
        current={}, error="", summary="",
        run_id=run_id, mode="delivery", review_job_id="",
    )
    if run_id is None and STOP_PATH.exists():
        STOP_PATH.unlink()

    queries = search_queries(config)
    if not config.get("directions") or not queries:
        raise RuntimeError("还没有确认过的找岗方向，先在页面里确认并保存")

    try:
        pages = seeker.list_pages(seeker.DEFAULT_ENDPOINT)
    except OSError:
        raise RuntimeError("应聘专用浏览器没开：先启动它并登录猎聘") from None
    page = next((p for p in pages if "liepin.com" in str(p.get("url") or "")), None)
    if page is None:
        raise RuntimeError("应聘专用浏览器没有停在猎聘页面，先点「打开应聘页」")
    ws_url = page["webSocketDebuggerUrl"]
    if _login_wall(ws_url):
        raise RuntimeError("猎聘还没登录：先在应聘专用浏览器窗口里扫码登录，再开始")

    judgement_inputs = _judgement_inputs(config, run_id, context)
    salary_band = judgement_inputs["salary_accept_k"]
    send_limit = eligible_target
    allow_send = send

    search_progress = _open_search_progress(config, queries, context, selected)
    start_term_index = search_progress.term_index if search_progress else 0
    seen: set[str] = _progress_seen(search_progress)
    city_query: dict[str, str] = {}
    done = eligible = sent = unverified = 0

    def can_continue() -> bool:
        if done >= limit:
            return False
        progress = sent + unverified if send else eligible
        return progress < eligible_target

    try:
        for direction_index in range(start_term_index, len(queries)):
            if not can_continue():
                break
            if search_progress:
                search_progress.advance(direction_index)
            keyword = queries[direction_index]
            term_progress = SearchTermProgress(
                search_progress.levels_for(direction_index) if search_progress else None
            )
            write_state(search_query=keyword, search_direction_index=direction_index + 1,
                        search_direction_count=len(queries))
            for page_no in range(1, liepin.MAX_PAGES + 1):
                if not can_continue():
                    break
                if STOP_PATH.exists():
                    raise Stopped
                data = liepin.navigate(ws_url, liepin.build_url(keyword, page_no, city_query))
                if not data.get("ok"):
                    raise RuntimeError(data.get("error") or f"猎聘第 {page_no} 页没打开")
                if not city_query:
                    placed = liepin.ensure_city(ws_url, city)
                    if placed.get("ok"):
                        city_query = liepin.city_params(placed.get("url") or "")
                        data = liepin.read_cards(ws_url)
                    else:
                        log_event("warn", f"城市筛选没生效：{placed.get('error')}，按全国结果继续")
                jobs = data.get("jobs") or []
                log_event("info",
                          f"搜索词 {direction_index + 1}/{len(queries)}：{keyword} · 第 {page_no} 页 {len(jobs)} 个岗位")
                if not jobs:
                    break
                for card in jobs:
                    if not can_continue():
                        break
                    if STOP_PATH.exists():
                        raise Stopped
                    job_id = str(card.get("job_id") or "").strip()
                    if not job_id or job_id in seen:
                        continue
                    seen.add(job_id)
                    title = str(card.get("title") or "").strip()
                    if title.startswith("招聘"):
                        title = title[2:].strip()
                    if deliver_config.below_salary_floor(card.get("salary") or "", salary_band):
                        log_event(
                            "info",
                            f"{title}：{card.get('salary') or '薪资未知'} 低于底线 {salary_band[0]}K，跳过",
                        )
                        _progress_mark(search_progress, job_id)
                        continue
                    if PACING_ENABLED:
                        pause(random.uniform(*LIEPIN_PACE_OPEN))
                    detail = liepin.open_job(ws_url, str(card.get("job_url") or ""))
                    if not detail.get("ok") or not detail.get("has_jd"):
                        log_event("warn", f"{title}：详情页没读到 JD，跳过（可能被风控拦了）")
                        continue
                    if send and not detail.get("can_chat"):
                        log_event("info", f"{title}：只能网申，没有「聊一聊」，跳过")
                        continue
                    jd_text = str(detail.get("jd_text") or "").strip()
                    if not jd_text:
                        log_event("info", f"{title}：JD 是空的，跳过")
                        continue

                    job = {
                        "job_id": f"liepin:{job_id}",
                        "platform": "liepin",
                        "title": title,
                        "company": card.get("company") or "",
                        "salary": card.get("salary") or "",
                        "location": card.get("city") or "",
                        "experience": card.get("experience") or "",
                        "degree": card.get("education") or "",
                        "tags": [],
                        "jd_text": jd_text,
                        "scraped_at": time.strftime("%Y-%m-%d %H:%M:%S"),
                        "job_url": card.get("job_url") or "",
                        "hr_name": card.get("hr_name") or "",
                        **judgement_inputs,
                    }
                    write_state(current={"title": job["title"], "company": job["company"]})
                    task = job_tasks.create(ROOT, job)
                    if task["status"] == "judged":
                        verdict = task["verdict"]
                        job_store.persist_missing_verdict(ROOT, task["job"], verdict)
                        log_event("info", f"{job['title']}：这条以前判过，直接用旧结论")
                    else:
                        write_state(current={"title": job["title"], "company": job["company"],
                                             "task_id": task["task_id"], "waiting": True})
                        task = wait_verdict(task["task_id"], timeout)
                        verdict = task["verdict"]

                    level = verdict["level"]
                    done += 1
                    term_progress.record(level)
                    if message := term_progress.milestone_message():
                        log_event("info", f"{keyword}：{message}")
                    if level in ELIGIBLE_LEVELS:
                        saved = job_store.get(ROOT, job["job_id"])
                        if (saved and saved["status"] in {"new", "queued"}
                                and saved["contact_status"] in {"", "pending"}):
                            eligible += 1
                    write_state(done=done, eligible=eligible,
                                current={"title": job["title"], "level": level},
                                **_target_state(eligible_target, selected, eligible, sent, unverified))
                    log_event("info", f"{job['title']} · {level} · 已判定")

                    if (job_tasks.formal_application_decision(verdict) == "PASS"
                            and _should_auto_send(verdict, selected, allow_send=allow_send,
                                                  sent=sent, unverified=unverified, send_limit=send_limit)):
                        if PACING_ENABLED:
                            pause(random.uniform(*LIEPIN_PACE_GREET))
                        if STOP_PATH.exists():
                            raise Stopped
                        if job_store.reserve_contact(ROOT, job["job_id"]):
                            result = liepin.greet(ws_url)
                            liepin.close_chat(ws_url)
                            if result.get("confirmed"):
                                job_store.record_contact(ROOT, job["job_id"], "contacted", confirmed_now=True)
                                sent += 1
                                write_state(sent=sent,
                                            **_target_state(eligible_target, selected, eligible, sent, unverified))
                                log_event("success", f"{job['title']} · 已打招呼")
                            elif result.get("ok"):
                                unverified += 1
                                job_store.record_contact(
                                    ROOT, job["job_id"], "unverified",
                                    "点了「聊一聊」，但没看到会话窗口，回执待核实。",
                                )
                                write_state(**_target_state(eligible_target, selected, eligible, sent, unverified))
                            else:
                                job_store.record_contact(
                                    ROOT, job["job_id"], "pending",
                                    result.get("error") or "打招呼失败。",
                                )
                    _progress_mark(search_progress, job_id, level, term_index=direction_index)
                    switch_reason = term_progress.switch_reason()
                    if switch_reason:
                        log_event("info", f"{keyword}：{switch_reason}，切换搜索词")
                        if direction_index + 1 < len(queries):
                            if search_progress:
                                search_progress.advance(direction_index + 1)
                        elif search_progress:
                            search_progress.mark_complete()
                        break
                if term_progress.switch_reason():
                    break
                if not can_continue():
                    break

        if search_progress and can_continue():
            search_progress.mark_complete()
        progress = sent + unverified if send else eligible
        label = "发送" if send else "筛选"
        summary = f"本次{label} {progress} / {eligible_target} 个，已判定 {done} 个，确认打招呼 {sent} 个"
        if unverified:
            summary += f"，待核实 {unverified} 个"
        if not send:
            summary += "（暂不自动发送）"
        write_state(running=False, finished_at=time.strftime("%Y-%m-%d %H:%M:%S"),
                    done=done, sent=sent, summary=summary, current={})
        if run_id is not None:
            deliver_workflow.finish_run(ROOT, run_id, "finished", eligible=eligible, contacted=sent)
        log_event("success", summary)
        return 0
    except Stopped:
        summary = f"已停止，本轮可投递 {eligible} 个，已判定 {done} 个，已打招呼 {sent} 个"
        write_state(running=False, finished_at=time.strftime("%Y-%m-%d %H:%M:%S"),
                    done=done, sent=sent, summary=summary, error="", current={})
        if run_id is not None:
            deliver_workflow.finish_run(ROOT, run_id, "stopped", eligible=eligible, contacted=sent)
        log_event("warn", summary)
        return 0
    except (TimeoutError, RuntimeError) as exc:
        message = str(exc)
        write_state(running=False, finished_at=time.strftime("%Y-%m-%d %H:%M:%S"),
                    done=done, sent=sent, error=message, current={})
        if run_id is not None:
            deliver_workflow.finish_run(ROOT, run_id, "failed", message, eligible=eligible, contacted=sent)
        log_event("error", f"本轮已停止：{message}")
        return 1
    finally:
        if STOP_PATH.exists():
            STOP_PATH.unlink()



def _run_qiancheng(
    limit: int, timeout: float, send: bool, eligible_target: int | None,
    run_id: str | None, context: dict | None, auto_send_levels: list[str] | None = None,
) -> int:
    """前程无忧一轮：搜索 → 逐条开详情读 JD → 判档 → 点「立即投递」。

    注意：前程无忧的「立即投递」是**一键生效、没有二次确认、不能撤回**的，
    点了就是把简历投出去。所以只有结论允许正式申请、档位在用户所选发送类型中，
    且没有人工确认标记时才会点；发送类型为空就只判不投。

    列表不带 JD，要逐条开 /all/<jobId>.html。本分支只实现正式投递，
    沟通及跟随话术尚未接入；搜索结果需按卡片地区筛选。
    """
    config = context["config"] if context else deliver_config.load(ROOT)
    selected = deliver_config.send_levels_for_run(config, send, selected=auto_send_levels)
    send = bool(selected)
    city = str(config.get("city") or "").strip()
    if not city:
        raise RuntimeError("还没填城市：前程无忧的结果不按城市收敛，得靠这个筛")
    eligible_target = _run_target(config, eligible_target)
    limit = max(1, min(limit, MAX_JUDGED_PER_RUN))
    STARTED = time.strftime("%Y-%m-%d %H:%M:%S")
    write_state(
        running=True, started_at=STARTED, finished_at="", done=0, eligible=0, sent=0,
        limit=limit, send=send, auto_send_levels=selected,
        **_target_state(eligible_target, selected, 0, 0, 0),
        current={}, error="", summary="",
        run_id=run_id, mode="delivery", review_job_id="",
    )
    if run_id is None and STOP_PATH.exists():
        STOP_PATH.unlink()

    queries = search_queries(config)
    if not config.get("directions") or not queries:
        raise RuntimeError("还没有确认过的找岗方向，先在页面里确认并保存")

    try:
        pages = seeker.list_pages(seeker.DEFAULT_ENDPOINT)
    except OSError:
        raise RuntimeError("应聘专用浏览器没开：先启动它并登录前程无忧") from None
    page = next((p for p in pages if "51job.com" in str(p.get("url") or "")), None)
    if page is None:
        raise RuntimeError("应聘专用浏览器没有停在前程无忧页面，先点「打开应聘页」")
    ws_url = page["webSocketDebuggerUrl"]
    if _login_wall(ws_url):
        raise RuntimeError("前程无忧还没登录：先在应聘专用浏览器窗口里扫码登录，再开始")

    judgement_inputs = _judgement_inputs(config, run_id, context)
    salary_band = judgement_inputs["salary_accept_k"]
    send_limit = eligible_target
    allow_send = send

    search_progress = _open_search_progress(config, queries, context, selected)
    start_term_index = search_progress.term_index if search_progress else 0
    seen: set[str] = _progress_seen(search_progress)
    done = eligible = sent = unverified = 0

    def can_continue() -> bool:
        if done >= limit:
            return False
        return ((sent + unverified) if send else eligible) < eligible_target

    try:
        for direction_index in range(start_term_index, len(queries)):
            if not can_continue():
                break
            if search_progress:
                search_progress.advance(direction_index)
            keyword = queries[direction_index]
            term_progress = SearchTermProgress(
                search_progress.levels_for(direction_index) if search_progress else None
            )
            write_state(search_query=keyword, search_direction_index=direction_index + 1,
                        search_direction_count=len(queries))
            page_no = 1
            page_signatures: set[frozenset[str]] = set()
            while True:
                if not can_continue():
                    break
                if STOP_PATH.exists():
                    raise Stopped
                data = qiancheng.navigate(ws_url, qiancheng.build_url(keyword, page_no))
                if not data.get("ok"):
                    raise RuntimeError(data.get("error") or f"前程无忧第 {page_no} 页没打开")
                page_ids = frozenset(str(job.get("job_id") or "") for job in (data.get("jobs") or [])
                                     if job.get("job_id"))
                if page_ids and page_ids in page_signatures:
                    raise RuntimeError(f"前程无忧搜索词「{keyword}」第 {page_no} 页重复返回旧岗位，分页未确认，本轮已停止")
                if page_ids:
                    page_signatures.add(page_ids)
                jobs = [j for j in (data.get("jobs") or []) if str(j.get("area") or "").startswith(city)]
                log_event("info",
                          f"搜索词 {direction_index + 1}/{len(queries)}：{keyword} · 第 {page_no} 页 "
                          f"{len(data.get('jobs') or [])} 个岗位，其中 {city} {len(jobs)} 个")
                if not data.get("jobs") and data.get("exhausted"):
                    break
                if not data.get("jobs"):
                    raise RuntimeError(f"前程无忧第 {page_no} 页没有可读岗位，也未显示搜索耗尽，本轮已停止")
                for card in jobs:
                    if not can_continue():
                        break
                    if STOP_PATH.exists():
                        raise Stopped
                    job_id = str(card.get("job_id") or "").strip()
                    if not job_id or job_id in seen:
                        continue
                    seen.add(job_id)
                    title = str(card.get("title") or "").strip()
                    if deliver_config.below_salary_floor(card.get("salary") or "", salary_band):
                        log_event(
                            "info",
                            f"{title}：{card.get('salary') or '薪资未知'} 低于底线 {salary_band[0]}K，跳过",
                        )
                        _progress_mark(search_progress, job_id)
                        continue
                    if PACING_ENABLED:
                        pause(random.uniform(*LIEPIN_PACE_OPEN))
                    detail = qiancheng.open_job(ws_url, job_id)
                    if not detail.get("ok") or not detail.get("has_jd"):
                        log_event("warn", f"{title}：详情页没读到 JD，跳过")
                        continue
                    if detail.get("applied"):
                        log_event("info", f"{title}：平台显示已经投过，跳过")
                        _progress_mark(search_progress, job_id)
                        continue
                    jd_text = str(detail.get("jd_text") or "").strip()
                    if not jd_text:
                        log_event("info", f"{title}：JD 是空的，跳过")
                        continue

                    job = {
                        "job_id": f"qiancheng:{job_id}",
                        "platform": "qiancheng",
                        "title": title,
                        "company": card.get("company") or detail.get("company") or "",
                        "salary": card.get("salary") or "",
                        "location": card.get("area") or "",
                        "experience": card.get("experience") or "",
                        "degree": card.get("education") or "",
                        "tags": [],
                        "jd_text": jd_text,
                        "scraped_at": time.strftime("%Y-%m-%d %H:%M:%S"),
                        "job_url": qiancheng.job_url(job_id),
                        "hr_name": "",
                        **judgement_inputs,
                    }
                    write_state(current={"title": job["title"], "company": job["company"]})
                    task = job_tasks.create(ROOT, job)
                    if task["status"] == "judged":
                        verdict = task["verdict"]
                        job_store.persist_missing_verdict(ROOT, task["job"], verdict)
                        log_event("info", f"{job['title']}：这条以前判过，直接用旧结论")
                    else:
                        write_state(current={"title": job["title"], "company": job["company"],
                                             "task_id": task["task_id"], "waiting": True})
                        task = wait_verdict(task["task_id"], timeout)
                        verdict = task["verdict"]

                    level = verdict["level"]
                    done += 1
                    term_progress.record(level)
                    if message := term_progress.milestone_message():
                        log_event("info", f"{keyword}：{message}")
                    if level in ELIGIBLE_LEVELS:
                        saved = job_store.get(ROOT, job["job_id"])
                        if (saved and saved["status"] in {"new", "queued"}
                                and saved["contact_status"] in {"", "pending"}):
                            eligible += 1
                    write_state(done=done, eligible=eligible,
                                current={"title": job["title"], "level": level},
                                **_target_state(eligible_target, selected, eligible, sent, unverified))
                    log_event("info", f"{job['title']} · {level} · 已判定")

                    unverified_note = ""
                    if (job_tasks.formal_application_decision(verdict) == "PASS"
                            and _should_auto_send(verdict, selected, allow_send=allow_send,
                                                  sent=sent, unverified=unverified, send_limit=send_limit)):
                        if PACING_ENABLED:
                            pause(random.uniform(*LIEPIN_PACE_GREET))
                        if STOP_PATH.exists():
                            raise Stopped
                        if job_store.reserve_contact(ROOT, job["job_id"]):
                            result = qiancheng.apply_job(ws_url, expected_job_id=job_id)
                            if result.get("identity_mismatch") or result.get("unsupported_action"):
                                note = result.get("error") or "岗位页面与待投岗位不一致，未点击投递"
                                job_store.record_contact(ROOT, job["job_id"], "pending", note)
                                raise RuntimeError(f"{note}；本轮已停止，请核对岗位页面及操作类型。")
                            elif result.get("already"):
                                job_store.record_contact(ROOT, job["job_id"], "contacted", "平台显示已投递过。")
                                job_store.update_fields(ROOT, job["job_id"], {"status": "applied"})
                            elif result.get("ok") and result.get("applied"):
                                job_store.record_contact(ROOT, job["job_id"], "contacted", confirmed_now=True)
                                job_store.update_fields(ROOT, job["job_id"], {"status": "applied"})
                                sent += 1
                                write_state(sent=sent, **_target_state(eligible_target, selected, eligible, sent, unverified))
                                log_event("success", f"{job['title']} · 已投递")
                            else:
                                note = result.get("error") or "投递结果待核实"
                                job_store.record_contact(ROOT, job["job_id"], "unverified", note)
                                unverified += 1
                                write_state(**_target_state(eligible_target, selected, eligible, sent, unverified))
                                log_event("warn", f"{job['title']}：{note}")
                                unverified_note = note
                    _progress_mark(search_progress, job_id, level, term_index=direction_index)
                    if unverified_note:
                        raise RuntimeError(f"{job['title']}：{unverified_note}；本轮已停止，请核实该次投递结果。")
                    switch_reason = term_progress.switch_reason()
                    if switch_reason:
                        log_event("info", f"{keyword}：{switch_reason}，切换搜索词")
                        if direction_index + 1 < len(queries):
                            if search_progress:
                                search_progress.advance(direction_index + 1)
                        elif search_progress:
                            search_progress.mark_complete()
                        break
                if term_progress.switch_reason():
                    break
                if not can_continue():
                    break
                if data.get("has_next") is False:
                    break
                total_pages = data.get("total_pages")
                known_total = type(total_pages) is int and total_pages > 0
                if known_total and page_no >= total_pages:
                    break
                if data.get("has_next") is not True and not known_total:
                    raise RuntimeError(f"前程无忧搜索词「{keyword}」第 {page_no} 页无法确认分页状态，本轮已停止")
                page_no += 1

        if search_progress and can_continue():
            search_progress.mark_complete()
        label = "投递" if send else "筛选"
        summary = f"本次{label} {sent + unverified if send else eligible} / {eligible_target} 个，已判定 {done} 个，确认投递 {sent} 个"
        if unverified:
            summary += f"，投递待核实 {unverified} 个"
        if not send:
            summary += "（暂不自动投递）"
        write_state(running=False, finished_at=time.strftime("%Y-%m-%d %H:%M:%S"),
                    done=done, sent=sent, summary=summary, current={})
        if run_id is not None:
            deliver_workflow.finish_run(ROOT, run_id, "finished", eligible=eligible, contacted=sent)
        log_event("success", summary)
        return 0
    except Stopped:
        summary = f"已停止，本轮进度 {sent + unverified if send else eligible} / {eligible_target} 个，已判定 {done} 个，确认投递 {sent} 个"
        if unverified:
            summary += f"，投递待核实 {unverified} 个"
        write_state(running=False, finished_at=time.strftime("%Y-%m-%d %H:%M:%S"),
                    done=done, sent=sent, summary=summary, error="", current={})
        if run_id is not None:
            deliver_workflow.finish_run(ROOT, run_id, "stopped", eligible=eligible, contacted=sent)
        log_event("warn", summary)
        return 0
    except (TimeoutError, RuntimeError) as exc:
        message = str(exc)
        write_state(running=False, finished_at=time.strftime("%Y-%m-%d %H:%M:%S"),
                    done=done, sent=sent, error=message, current={})
        if run_id is not None:
            deliver_workflow.finish_run(ROOT, run_id, "failed", message, eligible=eligible, contacted=sent)
        log_event("error", f"本轮已停止：{message}")
        return 1
    finally:
        if STOP_PATH.exists():
            STOP_PATH.unlink()


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--limit", type=int, default=70, help="整轮最多判定几个岗位（所有方向合计，最多 70）")
    ap.add_argument("--eligible-target", type=int, help="兼容参数：每次目标数，与配置 batch_limit 为同一目标")
    ap.add_argument("--timeout", type=float, default=0.0, help="可选的单岗等待秒数；默认0不限时")
    ap.add_argument("--send", action="store_true", help="兼容旧发送开关；显式发送类型以 --auto-send-levels 为准")
    ap.add_argument("--auto-send-levels", help="发送档位 JSON 数组；[] 暂不自动发送，显式列表优先于 --send")
    ap.add_argument("--run-id", help="网页启动的找岗轮次")
    ap.add_argument("--review-job-id", help="只按当前 JD 复评这个历史岗位")
    args = ap.parse_args()
    try:
        target = max(1, min(args.eligible_target, 50)) if args.eligible_target is not None else None
        selected = None
        if args.auto_send_levels is not None:
            selected = deliver_config.normalize_auto_send_levels(json.loads(args.auto_send_levels))
            if selected is None:
                raise ValueError("--auto-send-levels 必须是 JSON 数组，关闭请用 []")
        return run(max(1, args.limit), job_tasks.normalize_wait_timeout(args.timeout), bool(args.send), target, args.run_id,
                   review_job_id=args.review_job_id, auto_send_levels=selected)
    except Exception as exc:  # noqa: BLE001 - 启动阶段的错误也要写给页面看
        message = str(exc) if isinstance(exc, (RuntimeError, TimeoutError)) else f"{type(exc).__name__}: {exc}"
        write_state(running=False, error=message, finished_at=time.strftime("%Y-%m-%d %H:%M:%S"))
        log_event("error", f"投递没跑起来：{exc}")
        return 1


if __name__ == "__main__":
    sys.exit(main())
