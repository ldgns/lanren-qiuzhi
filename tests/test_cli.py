"""命令行入口必须能启动。

曾经踩过：给 web 命令加了 `--port`，而 AI 子命令也注册了 `--port`，
argparse 在启动时直接抛 ArgumentError —— 所有命令都跑不了，但单元测试
从不经过 main()，所以直到手工执行才暴露。
"""
import os
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


def _run(*args):
    env = {**os.environ, "PYTHONPATH": str(ROOT / "src")}
    return subprocess.run(
        [sys.executable, "-m", "resume_assistant", *args],
        cwd=ROOT,
        capture_output=True,
        text=True,
        encoding="utf-8",
        env=env,
        timeout=60,
    )


def test_help_lists_web_port():
    result = _run("--help")

    assert result.returncode == 0, result.stderr
    assert "--web-port" in result.stdout
    assert "web" in result.stdout


def test_ai_subcommand_help_works():
    result = _run("ai-status", "--help")

    assert result.returncode == 0, result.stderr
    assert "--port" in result.stdout
