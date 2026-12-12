from __future__ import annotations

import argparse
import json
from pathlib import Path

from .browser_session import find_existing_debug_browser, load_config as load_browser_config
from .browser_session import prepare_session
from .config_wizard import run_wizard
from .detail_wizard import run_detail_wizard
from .candidate_flow import run_candidate_flow
from .detail_screening import load_detail_config
from .live_boss import LiveBossAdapter, LiveBossError, inspect_live_cards
from .local_evaluator import evaluate_detail_locally
from .manual_review import run_manual_review
from .review_queue import write_review_queue
from .prefilter import load_config as load_prefilter_config
from . import ai_commands
from .ai_queue import AIQueue
from .config_files import ensure_local_configs


ROOT = Path(__file__).resolve().parents[2]


def main() -> None:
    parser = argparse.ArgumentParser(description="懒人求职学习项目")
    parser.add_argument(
        "command",
        nargs="?",
        choices=("login", "configure", "detail-config", "inspect", "screen", "manual-review", "web",
                 *ai_commands.COMMANDS),
        default="login",
        help="login: 准备专用 Edge；configure: 配置卡片预筛规则；detail-config: 配置详情初筛要求；inspect: 只读检查当前牛人卡片；screen: 读取卡片并打开详情做本地初筛；manual-review: 打开通过初筛的人并等待人工发送；web: 启动网页桥接服务",
    )
    parser.add_argument(
        "--limit",
        type=int,
        default=10,
        help="screen 一次最多处理当前页面的候选人数，默认 10",
    )
    parser.add_argument(
        "--start-from",
        default="",
        help="从当前可见列表中指定姓名或候选人 ID 开始处理",
    )
    parser.add_argument(
        "--stop-on-review",
        action="store_true",
        help="遇到 REVIEW 时暂停；默认继续处理剩余卡片并记录 REVIEW",
    )
    parser.add_argument(
        "--web-port",
        type=int,
        default=8770,
        help="web 桥接服务端口，默认 8770（AI 子命令的 --port 是 Agent 接口端口，两者不能同名）",
    )
    ai_commands.add_arguments(parser)
    args = parser.parse_args()
    ensure_local_configs(ROOT)

    if args.command in ai_commands.COMMANDS:
        try:
            ai_commands.run(args, ROOT)
        except (ValueError, OSError, KeyError) as exc:
            raise SystemExit(f"操作未完成：{exc}") from None
        return

    if args.command == "configure":
        run_wizard()
        return
    if args.command == "detail-config":
        run_detail_wizard()
        return
    if args.command == "web":
        from .web_bridge import serve

        serve(args.web_port)
        return

    config = load_browser_config(ROOT / "config.json")
    if args.command == "inspect":
        browser_config = config["browser"]
        browser = find_existing_debug_browser(
            str(browser_config.get("host", "127.0.0.1")),
            range(
                int(browser_config.get("port_scan_start", 9222)),
                int(browser_config.get("port_scan_end", 9250)) + 1,
            ),
        )
        if browser is None:
            raise SystemExit("没有找到专用 Edge 的 CDP 连接，请先运行 login 并手动登录。")
        from .prefilter import load_config

        try:
            summary = inspect_live_cards(browser, load_config(ROOT / "config" / "prefilter.json"))
        except LiveBossError as exc:
            raise SystemExit(f"只读检查暂停：{exc}") from exc
        print(json.dumps(summary, ensure_ascii=False, indent=2))
        return

    if args.command == "screen":
        if args.limit < 1:
            raise SystemExit("--limit 必须大于 0")
        browser_config = config["browser"]
        browser = find_existing_debug_browser(
            str(browser_config.get("host", "127.0.0.1")),
            range(
                int(browser_config.get("port_scan_start", 9222)),
                int(browser_config.get("port_scan_end", 9250)) + 1,
            ),
        )
        if browser is None:
            raise SystemExit(
                "没有找到专用 Edge 的 CDP 连接，请先双击 START_HERE.cmd，登录并打开 BOSS 牛人页面。"
            )

        prefilter_config = load_prefilter_config(ROOT / "config" / "prefilter.json")
        detail_config = load_detail_config(ROOT / "config" / "detail_screening.json")
        log_path = ROOT / "data" / "screening_log.csv"
        queue_path = ROOT / "data" / "review_queue.csv"
        ai_queue = AIQueue(args.db or ROOT / "data" / "resume_assistant.sqlite3")
        enqueued = 0
        duplicates = 0

        def save_for_ai(record):
            nonlocal enqueued, duplicates
            saved = ai_queue.enqueue_record(record, detail_config)
            if saved:
                if saved[1]:
                    enqueued += 1
                else:
                    duplicates += 1
        print(f"已连接：{browser.endpoint}")
        print(f"本次最多处理 {args.limit} 份当前可见候选人。不会刷新页面，也不会发送消息。")
        print("如果页面不是目标牛人列表，请先在专用 Edge 中手动切换到正确页面。\n")
        try:
            with LiveBossAdapter(browser) as adapter:
                records = run_candidate_flow(
                    adapter,
                    prefilter_config,
                    detail_config,
                    evaluate_detail_locally,
                    max_candidates=args.limit,
                    start_from=args.start_from or None,
                    stop_on_review=args.stop_on_review,
                    log_path=log_path,
                    on_record=save_for_ai,
                )
        except (LiveBossError, ValueError) as exc:
            raise SystemExit(f"筛选暂停：{exc}") from exc

        print("\n筛选结果：")
        for index, record in enumerate(records, 1):
            decision = record.ai_result.decision if record.ai_result else "-"
            reason = record.ai_result.reason if record.ai_result else record.prefilter.reason
            print(
                f"{index}. {record.card.candidate_name or record.candidate_id} | "
                f"{record.action} | 详情={decision} | "
                f"{record.duration_seconds:.1f}s | {reason}"
            )
            if record.ai_result and record.ai_result.evidence:
                print(f"   证据：{'、'.join(record.ai_result.evidence)}")
            if record.ai_result and record.ai_result.missing:
                print(f"   待确认：{'、'.join(record.ai_result.missing)}")
        total = sum(record.duration_seconds for record in records)
        written_queue = write_review_queue(queue_path, records)
        print(f"\n本轮完成 {len(records)} 份，累计耗时约 {total:.1f}s。")
        print(f"审计记录：{log_path}")
        print(f"人工审核表：{written_queue}")
        print(f"AI 待办库：本次新增 {enqueued} 条，重复 {duplicates} 条；{ai_queue.path}")
        print("入库后由 ai-worker 或外部 Agent 独立判断；本地初筛结果不等于 AI 结果。")
        print("DETAIL_PASS 只表示建议进入人工确认；招呼和跟随话术仍需你手动操作。")
        return

    if args.command == "manual-review":
        browser_config = config["browser"]
        browser = find_existing_debug_browser(
            str(browser_config.get("host", "127.0.0.1")),
            range(
                int(browser_config.get("port_scan_start", 9222)),
                int(browser_config.get("port_scan_end", 9250)) + 1,
            ),
        )
        if browser is None:
            raise SystemExit(
                "没有找到专用 Edge 的 CDP 连接，请先双击 START_HERE.cmd，登录并打开 BOSS 牛人页面。"
            )
        prefilter_config = load_prefilter_config(ROOT / "config" / "prefilter.json")
        detail_config = load_detail_config(ROOT / "config" / "detail_screening.json")
        log_path = ROOT / "data" / "screening_log.csv"
        queue_path = ROOT / "data" / "review_queue.csv"
        pending_queue_path = ROOT / "data" / "review_queue_pending.csv"
        if pending_queue_path.exists():
            queue_path = pending_queue_path
        try:
            with LiveBossAdapter(browser) as adapter:
                cards = adapter.visible_cards()
        except LiveBossError as exc:
            raise SystemExit(f"人工确认准备暂停：{exc}") from exc
        handled = run_manual_review(browser, cards, detail_config, log_path, queue_path)
        print(f"\n本次处理 {handled} 位候选人。招呼和跟随发送均由你手动完成。")
        return

    browser, mode = prepare_session(config)
    print(f"专用 Edge 已准备：{browser.endpoint}（{mode}）")
    print("请在这个专用 Edge 窗口中手动完成登录。")
    print("当前项目不会读取简历或自动发送消息。")
    input("登录完成后按 Enter 结束本次检查：")


if __name__ == "__main__":
    main()
