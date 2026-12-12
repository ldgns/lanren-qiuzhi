from __future__ import annotations

import json
from pathlib import Path

from .ai_queue import AIQueue
from .review_queue import apply_ai_results


COMMANDS = ("db-init", "ai-status", "ai-worker", "agent-api", "ai-claim",
            "ai-submit", "ai-heartbeat", "ai-retry", "ai-export", "ai-sync")


def add_arguments(parser):
    parser.add_argument("--db", default="", help="数据库文件，默认 data/resume_assistant.sqlite3")
    parser.add_argument("--worker-config", default="", help="检测脚本配置文件路径")
    parser.add_argument("--once", action="store_true", help="检测脚本只处理一个任务后退出")
    parser.add_argument("--worker-id", default="local-agent", help="领取任务的 Agent 名称")
    parser.add_argument("--lease-seconds", type=int, default=300, help="任务租约秒数")
    parser.add_argument("--out", default="", help="领取任务或导出的 JSON 文件路径")
    parser.add_argument("--result-file", default="", help="AI 结果 JSON 文件路径")
    parser.add_argument("--task-file", default="", help="ai-claim 生成的任务 JSON 文件路径")
    parser.add_argument("--job-id", type=int, help="需要重试的失败任务 ID")
    parser.add_argument("--port", type=int, default=8765, help="本地 Agent 接口端口")


def print_json(value):
    print(json.dumps(value, ensure_ascii=False, indent=2))


def write_json(path: str, value, *, exclusive=False):
    target = Path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    with target.open("x" if exclusive else "w", encoding="utf-8") as handle:
        json.dump(value, handle, ensure_ascii=False, indent=2)


def run(args, root: Path):
    queue = AIQueue(args.db or root / "data" / "resume_assistant.sqlite3")
    if args.command == "db-init":
        print(f"数据库已准备：{queue.path}")
    elif args.command == "ai-status":
        print_json(queue.stats())
    elif args.command == "ai-worker":
        from .ai_worker import WorkerConfig, watch
        config = WorkerConfig.load(args.worker_config or root / "config" / "ai_worker.json")
        watch(queue, config, once=args.once)
    elif args.command == "agent-api":
        from .agent_api import serve
        serve(queue, root / "data" / "agent_api_token.txt", args.port)
    elif args.command == "ai-claim":
        # Never overwrite a previously claimed task and strand its lease.
        if args.out and Path(args.out).exists():
            raise ValueError("--out 已存在，请换一个任务文件名")
        task = queue.claim(args.worker_id, args.lease_seconds)
        if args.out:
            try:
                write_json(args.out, task, exclusive=True)
            except OSError:
                if task:
                    queue.fail(task["job_id"], task["lease_token"], "任务文件写入失败")
                raise
            print_json({"task_file": str(Path(args.out).resolve()), "has_task": task is not None})
        else:
            print_json(task)
    elif args.command in ("ai-submit", "ai-heartbeat"):
        if not args.task_file:
            raise ValueError("需要 --task-file")
        task = json.loads(Path(args.task_file).read_text(encoding="utf-8-sig"))
        if not isinstance(task, dict):
            raise ValueError("任务文件为空或格式错误")
        if args.command == "ai-heartbeat":
            until = queue.heartbeat(task["job_id"], task["lease_token"], args.lease_seconds)
            print_json({"job_id": task["job_id"], "lease_until": until})
        else:
            if not args.result_file:
                raise ValueError("需要 --result-file")
            answer = json.loads(Path(args.result_file).read_text(encoding="utf-8-sig"))
            if not isinstance(answer, dict) or answer.get("job_id") != task["job_id"]:
                raise ValueError("结果的 job_id 与领取的任务不一致")
            queue.complete(task["job_id"], task["lease_token"], answer.get("result"))
            print_json({"job_id": task["job_id"], "status": "done"})
    elif args.command == "ai-retry":
        if args.job_id is None:
            raise ValueError("需要 --job-id")
        queue.retry(args.job_id)
        print_json({"job_id": args.job_id, "status": "pending"})
    elif args.command == "ai-export":
        rows = queue.list_jobs(args.limit)
        for row in rows:
            raw = row.pop("result_json")
            row["result"] = json.loads(raw) if raw else None
        if args.out:
            write_json(args.out, rows)
            print(f"已导出 {len(rows)} 个任务：{Path(args.out).resolve()}")
        else:
            print_json(rows)
    elif args.command == "ai-sync":
        queue_path = root / "data" / "review_queue.csv"
        pending = queue_path.with_name("review_queue_pending.csv")
        if pending.exists() and pending.stat().st_mtime > queue_path.stat().st_mtime:
            queue_path = pending
        jobs = []
        for row in queue.list_jobs(args.limit):
            if row["status"] == "done" and row["result_json"]:
                jobs.append({
                    "candidate_id": row["candidate_id"],
                    "result": json.loads(row["result_json"]),
                })
        if not jobs:
            print("AI 待办库中还没有已完成的结果，无需回写。")
            return
        summary = apply_ai_results(queue_path, jobs)
        print(f"已把 {summary['updated']} 条 AI 结论写回审核队列：{summary['queue_path']}")
        if summary["unmatched"]:
            print("以下候选人在审核队列中未找到（可能未进入本轮审核表）：")
            print_json(summary["unmatched"])
        print("请在审核表确认结果后手动发送招呼。")
