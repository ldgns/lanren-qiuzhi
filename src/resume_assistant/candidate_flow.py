from __future__ import annotations

from dataclasses import dataclass
import random
import time
from pathlib import Path
from typing import Callable, Protocol, Sequence

from .audit_log import append_screening_log, new_log_row
from .detail_screening import (
    CandidateDetail,
    DetailScreeningConfig,
    DetailScreeningResult,
)
from .prefilter import CandidateCard, PrefilterConfig, PrefilterResult, evaluate_card


#: 「看完上一位，隔多久再看下一位」的停顿。固定值一眼就是机器，所以随机。
#: 简历长（>= 2000 字）看成 3~6 秒，短的就快一点 2~4.5 秒。想再宽一点改
#: config/detail_screening.json 的 timing.pacing_*_range 即可，这里只是兜底。
PACING_LONG_TEXT = 2000
PACING_SHORT_RANGE = (2.0, 4.5)
PACING_LONG_RANGE = (3.0, 6.0)

#: 疲劳：连续跑满半小时后，每一次再多停 1~2 秒；之后每满半小时再叠一层。
#: 封顶 6 秒，免得跑到下午变成十几秒一个，把整轮拖死。
PACING_FATIGUE_AFTER_SECONDS = 1800.0
PACING_FATIGUE_BONUS_RANGE = (1.0, 2.0)
PACING_FATIGUE_CAP_SECONDS = 6.0

#: 走神：低概率多停几秒。真人不会一直保持同一个节奏，
#: 这一下能把间隔从窄带里拽出来，分布更像人。
PACING_DRIFT_CHANCE = 0.12
PACING_DRIFT_RANGE = (2.0, 6.0)

#: 测试里关掉，免得每跑一个候选人就真等好几秒。
PACING_ENABLED = True


def pacing_seconds(
    text_length: int,
    timing: object | None = None,
    elapsed_seconds: float = 0.0,
) -> float:
    """翻到下一位之前停多久。

    区间优先取 ``timing``（即 config 里配的值），没配就退回上面的常量。
    在此基础上叠两层扰动：跑得越久越慢（疲劳），偶尔多停几秒（走神）。
    """
    if not PACING_ENABLED:
        return 0.0
    short = getattr(timing, "pacing_short_range", PACING_SHORT_RANGE)
    long = getattr(timing, "pacing_long_range", PACING_LONG_RANGE)
    low, high = long if text_length >= PACING_LONG_TEXT else short
    wait = random.uniform(low, high)

    # 每满半小时抽一次 1~2 秒叠上去，抽几次由已跑时长决定。
    steps = int(max(elapsed_seconds, 0.0) // PACING_FATIGUE_AFTER_SECONDS)
    if steps:
        extra = sum(
            random.uniform(*PACING_FATIGUE_BONUS_RANGE) for _ in range(steps)
        )
        wait += min(extra, PACING_FATIGUE_CAP_SECONDS)

    if random.random() < PACING_DRIFT_CHANCE:
        wait += random.uniform(*PACING_DRIFT_RANGE)

    return wait


class CandidateBrowserAdapter(Protocol):
    """The small browser surface needed by the screening flow.

    A live BOSS adapter will implement these methods with CDP or another
    browser connector. Keeping this protocol separate makes the decision logic
    testable without opening a real account or page.
    """

    def visible_cards(self) -> Sequence[CandidateCard]:
        """Return the cards currently visible in the candidate list."""

    def open_detail(self, card: CandidateCard) -> None:
        """Click one card and wait until its detail view is ready."""

    def read_detail(self) -> CandidateDetail:
        """Read job-related fields from the open detail view."""

    def close_detail(self) -> None:
        """Close the detail view before processing the next card."""


DetailEvaluator = Callable[
    [CandidateDetail, DetailScreeningConfig],
    DetailScreeningResult | dict | str,
]

#: 遇到 REVIEW 时的外部裁决器。返回 ``"continue"`` 继续下一位，``"stop"`` 结束本轮。
#: 由调用方决定等待方式（网页端等按钮或超时，命令行端直接停）。
ReviewHandler = Callable[["ScreeningRecord"], str]

#: 本地初筛通过后，把记录交给 AI 并**原地等待结论**的回调。
#: 返回结论（``DetailScreeningResult`` / dict / str），超时或没有结论返回 ``None``。
#: 调用它时详情弹窗仍然开着，所以拿到 PASS 可以立刻在同一页面上打招呼。
AIWaiter = Callable[["ScreeningRecord"], "DetailScreeningResult | dict | str | None"]


@dataclass(frozen=True)
class ScreeningRecord:
    candidate_id: str
    card: CandidateCard
    prefilter: PrefilterResult
    detail: CandidateDetail | None = None
    ai_result: DetailScreeningResult | None = None
    action: str = ""
    error: str = ""
    duration_seconds: float = 0.0
    #: SENT / NOT_CONFIRMED / DRAFT_READY / NOT_CONFIGURED ...
    followup_status: str = ""


def _followup_label(state: str) -> str:
    """把内部状态压成日志里能看懂的短标签，同时保留失败原因。"""
    if not state:
        return ""
    if state == "SENT":
        return "CONFIRMED_SENT"
    if state.startswith("NOT_CONFIRMED"):
        reason = state.split(":", 1)[-1].strip()
        return f"NOT_SENT: {reason}" if reason else "NOT_SENT"
    return state


def _maybe_followup(
    adapter: CandidateBrowserAdapter,
    card: CandidateCard,
    config: DetailScreeningConfig,
) -> str:
    """打招呼成功后自动发跟随话术；未配置或不启用时只保留草稿。"""
    plan = config.followup
    if not plan.enabled or not plan.message.strip():
        return "NOT_CONFIGURED"
    if plan.send_after != "AFTER_GREETING":
        return "DRAFT_READY"
    send = getattr(adapter, "send_followup", None)
    if not callable(send):
        return "NOT_SUPPORTED"
    try:
        outcome = send(card.candidate_id, plan.message) or {}
    except Exception as exc:  # noqa: BLE001 - 发送失败只记录，不影响本轮
        return f"FAILED: {type(exc).__name__}: {exc}"
    return "SENT" if outcome.get("sent") else f"NOT_CONFIRMED: {outcome.get('state', '')}"


def _maybe_greet(
    adapter: CandidateBrowserAdapter,
    card: CandidateCard,
    detail_config: DetailScreeningConfig,
    sent_so_far: int,
    evaluator_source: str = "local",
) -> tuple[str, str, bool]:
    """Turn a PASS into a real greeting, but only when explicitly enabled.

    Returns ``(action, note, sent)``.  ``auto_greet.enabled`` defaults to
    ``False`` so a fresh checkout never messages anybody; the operator opts in
    once the evaluator is trusted.
    """
    policy = detail_config.auto_greet
    if not policy.enabled:
        return "DETAIL_PASS", "", False
    # 「没拿到 AI 结论就不往下走」：本地兜底规则也会给 PASS，但它没有读过
    # JD，AI 又可能超时/报错/未配置。这种情况宁可不发，把记录留在待发状态，
    # 也不要冒用 AI 的结论去联系真人。
    if policy.require_ai and evaluator_source != "ai":
        return (
            "DETAIL_PASS_GREET_PENDING",
            "未拿到 AI 结论，暂不发送，留在待发队列",
            False,
        )
    greet = getattr(adapter, "greet", None)
    if not callable(greet):
        return "DETAIL_PASS_GREET_SKIPPED", "当前适配器不支持自动发送", False
    if policy.max_per_run and sent_so_far >= policy.max_per_run:
        return (
            "DETAIL_PASS_GREET_SKIPPED",
            f"已达本轮上限 {policy.max_per_run}",
            False,
        )
    try:
        outcome = greet(card, policy.verify_seconds) or {}
    except Exception as exc:  # noqa: BLE001 - adapter errors vary by browser
        return "DETAIL_PASS_GREET_FAILED", f"{type(exc).__name__}: {exc}", False
    state = str(outcome.get("state", ""))
    if outcome.get("sent"):
        return "DETAIL_PASS_GREETED", f"已发送（{state}）", True
    if state == "already_contacted":
        return "DETAIL_PASS_ALREADY_CONTACTED", "之前已沟通过，未重复发送", False
    return "DETAIL_PASS_GREET_FAILED", f"发送未确认（{state}）", False


def run_candidate_flow(
    adapter: CandidateBrowserAdapter,
    prefilter_config: PrefilterConfig,
    detail_config: DetailScreeningConfig,
    evaluate_detail: DetailEvaluator,
    *,
    max_candidates: int | None = None,
    max_greets: int | None = None,
    start_from: str | None = None,
    stop_on_review: bool = True,
    log_path: str | Path | None = None,
    on_record: Callable[[ScreeningRecord], None] | None = None,
    evaluator_source: str = "local",
    review_handler: ReviewHandler | None = None,
    ai_wait: AIWaiter | None = None,
    skip_ids: set[str] | None = None,
    should_pause: Callable[[], bool] | None = None,
) -> list[ScreeningRecord]:
    """Run the two-stage flow without sending messages.

    Stage one is a cheap deterministic card decision. Only ``OPEN_DETAIL``
    cards are opened. Stage two delegates the already-extracted detail text to
    a caller-provided evaluator (an AI agent, local model, or human review).
    ``REVIEW`` pauses by default so uncertain cases are not silently rejected.

    ``evaluator_source`` records where the verdict came from.  Only ``"ai"``
    is allowed to trigger an automatic greeting (see
    ``DetailScreeningConfig.auto_greet.require_ai``): a local-rule PASS is a
    suggestion, not an authorization to contact a real person.
    """
    cards = list(adapter.visible_cards())
    # 断点续跑：上一轮已经看过的人直接跳过，从没看过的开始。
    if skip_ids:
        cards = [card for card in cards if card.candidate_id not in skip_ids]
    if start_from:
        needle = start_from.strip().casefold()
        start_index = next(
            (
                index
                for index, card in enumerate(cards)
                if needle in card.candidate_name.casefold()
                or needle == card.candidate_id.casefold()
            ),
            None,
        )
        if start_index is None:
            raise ValueError(f"当前可见候选人中没有找到起始对象：{start_from}")
        cards = cards[start_index:]
    if max_candidates is not None:
        if max_candidates < 1:
            raise ValueError("max_candidates must be positive")
        cards = cards[:max_candidates]

    records: list[ScreeningRecord] = []
    greet_sent_count = 0
    #: 上一位读到的简历字数，用来决定下一位之前停多久。
    last_text_length: int | None = None
    #: 本轮起点，用来算「已经跑了多久」，跑得越久间隔越松。
    flow_started = time.perf_counter()
    for card in cards:
        # 页面被外部刷过（筛选可能被重置）就停下，等人工确认后再继续。
        if should_pause is not None and should_pause():
            break
        # 「本轮人数」= 要发满几个招呼：发够了就停，不再继续看后面的人。
        if max_greets is not None and greet_sent_count >= max_greets:
            break
        card_started = time.perf_counter()
        candidate_id = card.candidate_id
        prefilter = evaluate_card(card, prefilter_config)
        if prefilter.decision == "SKIP":
            skip_action = (
                "SKIP_COLLEAGUE_CONTACT"
                if prefilter_config.skip_colleague_contacted and card.colleague_contacted
                else "SKIP_CARD"
            )
            record = ScreeningRecord(
                    candidate_id=candidate_id,
                    card=card,
                    prefilter=prefilter,
                    action=skip_action,
                    duration_seconds=round(time.perf_counter() - card_started, 3),
                )
            records.append(record)
            if log_path is not None:
                append_screening_log(
                    log_path,
                    new_log_row(
                        candidate_id=candidate_id,
                        candidate_name=card.candidate_name,
                        card_decision=prefilter.decision,
                        greeting_status="NOT_ATTEMPTED",
                        followup_status="NOT_ATTEMPTED",
                        reason=prefilter.reason,
                        evidence="; ".join(prefilter.matched_keywords),
                        duration_seconds=record.duration_seconds,
                    ),
                )
            continue

        detail: CandidateDetail | None = None
        ai_result: DetailScreeningResult | None = None
        error = ""
        greet_note = ""
        followup_state = ""
        action = "ERROR"
        try:
            if last_text_length is not None:
                time.sleep(
                    pacing_seconds(
                        last_text_length,
                        detail_config.timing,
                        time.perf_counter() - flow_started,
                    )
                )
            adapter.open_detail(card)
            detail = adapter.read_detail()
            last_text_length = len(detail.context_text())
            # 详情页右栏出现「同事沟通进度」或「XX 向Ta发起沟通」= 同事已经聊过。
            # 这种不用再看条件、也不用打招呼，直接跳过（看完就关，不留记录）。
            if prefilter_config.skip_colleague_contacted and detail.colleague_contacted:
                signal = detail.colleague_contact_signal or "同事沟通"
                record = ScreeningRecord(
                    candidate_id=candidate_id,
                    card=card,
                    prefilter=prefilter,
                    detail=detail,
                    action="SKIP_COLLEAGUE_CONTACT",
                    duration_seconds=round(time.perf_counter() - card_started, 3),
                )
                records.append(record)
                if log_path is not None:
                    append_screening_log(
                        log_path,
                        new_log_row(
                            candidate_id=candidate_id,
                            candidate_name=card.candidate_name,
                            card_decision=prefilter.decision,
                            greeting_status="NOT_ATTEMPTED",
                            followup_status="NOT_ATTEMPTED",
                            reason=f"同事已沟通（详情页：{signal}），跳过",
                            duration_seconds=record.duration_seconds,
                        ),
                    )
                if on_record is not None:
                    on_record(record)
                continue
            # Give the page and the evaluator a short, configurable stability
            # window. This is not a human-simulation or send mechanism.
            if detail_config.timing.detail_review_wait_seconds:
                time.sleep(detail_config.timing.detail_review_wait_seconds)
            ai_result = DetailScreeningResult.from_value(
                evaluate_detail(detail, detail_config)
            )
            action = {
                "PASS": "DETAIL_PASS",
                "REVIEW": "DETAIL_REVIEW",
                "REJECT": "DETAIL_REJECT",
            }[ai_result.decision]
            # 本地初筛通过后，如果接了 AI 队列，就**在这里原地等结论**：
            # 详情弹窗不关、人不切走，这样 AI 判完可以直接在同一个页面上
            # 打招呼，不必事后再把这个人翻出来。
            if ai_wait is not None and ai_result.decision == "PASS":
                waiting_record = ScreeningRecord(
                    candidate_id=candidate_id,
                    card=card,
                    prefilter=prefilter,
                    detail=detail,
                    ai_result=ai_result,
                    action=action,
                )
                decided = ai_wait(waiting_record)
                if decided is not None:
                    ai_result = DetailScreeningResult.from_value(decided)
                    action = {
                        "PASS": "DETAIL_PASS",
                        "REVIEW": "DETAIL_REVIEW",
                        "REJECT": "DETAIL_REJECT",
                    }[ai_result.decision]
                    # 这条结论来自 AI，才允许触发自动打招呼。
                    evaluator_source = "ai"
            if ai_result.decision == "PASS":
                action, greet_note, greet_sent = _maybe_greet(
                    adapter, card, detail_config, greet_sent_count, evaluator_source
                )
                if greet_sent:
                    greet_sent_count += 1
                    followup_state = _maybe_followup(adapter, card, detail_config)
        except Exception as exc:  # pragma: no cover - adapter errors vary by browser
            error = f"{type(exc).__name__}: {exc}"
        finally:
            try:
                adapter.close_detail()
            except Exception as exc:  # pragma: no cover - adapter errors vary by browser
                if not error:
                    error = f"close_detail failed: {type(exc).__name__}: {exc}"
                # 关窗失败只是收尾问题，不能把它算成"这个人处理出错"：
                # 否则已经判定为 REJECT/已发送的人会被显示成「出错」。
                if ai_result is None:
                    action = "ERROR"

        record = ScreeningRecord(
                candidate_id=candidate_id,
                card=card,
                prefilter=prefilter,
                detail=detail,
                ai_result=ai_result,
                action=action,
                error=error,
                duration_seconds=round(time.perf_counter() - card_started, 3),
                followup_status=followup_state,
            )
        records.append(record)
        if log_path is not None:
            detail_decision = ai_result.decision if ai_result is not None else ""
            if detail_decision == "PASS":
                greeting_status = {
                    "DETAIL_PASS_GREETED": "CONFIRMED_SENT",
                    "DETAIL_PASS_GREET_FAILED": "NOT_SENT",
                    "DETAIL_PASS_GREET_SKIPPED": "NOT_SENT",
                    "DETAIL_PASS_GREET_PENDING": "PENDING_AI_RESULT",
                }.get(action, "MANUAL_APPROVAL_REQUIRED")
                followup_status = _followup_label(followup_state) or (
                    "DRAFT_READY" if detail_config.followup.enabled else "NOT_CONFIGURED"
                )
            elif detail_decision == "REVIEW":
                greeting_status = "BLOCKED_REVIEW"
                followup_status = "BLOCKED_REVIEW"
            elif detail_decision == "REJECT":
                greeting_status = "NOT_ATTEMPTED"
                followup_status = "NOT_ATTEMPTED"
            else:
                greeting_status = "ERROR"
                followup_status = "ERROR"
            reason = ai_result.reason if ai_result is not None else error
            if greet_note:
                reason = f"{reason}｜打招呼：{greet_note}" if reason else f"打招呼：{greet_note}"
            append_screening_log(
                log_path,
                new_log_row(
                    candidate_id=candidate_id,
                    candidate_name=card.candidate_name,
                    card_decision=prefilter.decision,
                    detail_decision=detail_decision,
                    greeting_status=greeting_status,
                    followup_status=followup_status,
                    reason=reason,
                    evidence="; ".join(ai_result.evidence) if ai_result is not None else "",
                    duration_seconds=record.duration_seconds,
                    error=error,
                ),
            )
        # Persist each completed record immediately rather than waiting for the
        # full batch. The sink controls eligibility and can safely resume later.
        if on_record is not None:
            on_record(record)
        if action == "DETAIL_REVIEW":
            # 有人接管就交给他裁决（网页端等按钮或超时），没人接管沿用旧行为。
            if review_handler is not None:
                if review_handler(record) == "stop":
                    break
                continue
            if stop_on_review:
                break

    return records
