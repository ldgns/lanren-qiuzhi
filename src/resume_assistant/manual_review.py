from __future__ import annotations

from pathlib import Path
import time

from .audit_log import update_latest_screening_log
from .browser_session import DebugBrowser
from .detail_screening import DetailScreeningConfig
from .live_boss import LiveBossAdapter, LiveBossError
from .prefilter import CandidateCard
from .review_queue import load_approved_rows, update_queue_row


def _copy_to_clipboard(text: str) -> bool:
    """Best-effort Windows clipboard copy without adding a dependency."""
    if not text:
        return False
    try:
        import subprocess

        subprocess.run(
            ["powershell", "-NoProfile", "-Command", "Set-Clipboard -Value $input"],
            input=text,
            text=True,
            check=True,
            capture_output=True,
            timeout=5,
        )
        return True
    except (OSError, subprocess.SubprocessError):
        return False


def run_manual_review(
    browser: DebugBrowser,
    cards: list[CandidateCard],
    detail_config: DetailScreeningConfig,
    log_path: str | Path,
    queue_path: str | Path,
) -> int:
    """Open user-approved review rows one by one and wait for manual sending."""

    rows = load_approved_rows(queue_path)
    if not rows:
        print("没有找到你标记为‘合适’的候选人。请先打开 data/review_queue.csv，在 user_decision 列填写‘合适’。")
        return 0

    by_id = {card.candidate_id: card for card in cards}
    handled = 0
    print(f"找到 {len(rows)} 位你标记为‘合适’的候选人。脚本不会点击发送按钮。\n")
    with LiveBossAdapter(browser) as adapter:
        for row in rows:
            candidate_id = row.get("candidate_id", "")
            card = by_id.get(candidate_id)
            name = row.get("candidate_name") or candidate_id
            if card is None:
                print(f"跳过 {name}：当前页面找不到对应卡片，请保持原筛选页面。")
                continue

            try:
                adapter.open_detail(card)
                print(f"\n候选人：{name}")
                print("详情已打开。请你在 BOSS 页面手动点击‘打招呼’并确认发送。")
                input("完成后按 Enter 继续；如果没有发送，直接输入 n 再按 Enter：")
                greeting_sent = True
                if input("刚才是否确实发送成功？y / n [y]: ").strip().lower() in {"n", "no", "否"}:
                    greeting_sent = False

                updates = {
                    "greeting_attempted": True,
                    "greeting_sent": greeting_sent,
                    "greeting_status": "CONFIRMED_SENT" if greeting_sent else "NOT_SENT",
                }

                if greeting_sent and detail_config.followup.enabled:
                    wait_seconds = detail_config.timing.post_manual_greeting_wait_seconds
                    if wait_seconds:
                        time.sleep(wait_seconds)
                    message = detail_config.followup.message
                    copied = _copy_to_clipboard(message)
                    print("\n跟随话术草稿：")
                    print(message)
                    if copied:
                        print("话术已复制到剪贴板，请粘贴到 BOSS 输入框。")
                    input("你手动发送跟随话术后按 Enter；未发送则输入 n：")
                    followup_sent = input("刚才是否确实发送成功？y / n [y]: ").strip().lower() not in {
                        "n", "no", "否"
                    }
                    updates.update(
                        {
                            "followup_attempted": True,
                            "followup_sent": followup_sent,
                            "followup_status": "CONFIRMED_SENT" if followup_sent else "NOT_SENT",
                        }
                    )

                if update_latest_screening_log(log_path, candidate_id, **updates):
                    update_queue_row(queue_path, candidate_id, **updates)
                    handled += 1
                    print("已更新本地审计记录。")
                else:
                    print("未找到对应审计行，未修改日志。")
            except (LiveBossError, EOFError) as exc:
                print(f"处理 {name} 时暂停：{exc}")
            finally:
                try:
                    adapter.close_detail()
                except LiveBossError as exc:
                    print(f"关闭 {name} 的详情失败：{exc}")
    return handled

