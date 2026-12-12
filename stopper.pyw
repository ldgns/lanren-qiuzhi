"""双击「停止懒人求职」走这里：结束后台服务进程。"""

import os
import sys

ROOT = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(ROOT, "src"))

try:
    from resume_assistant.desktop_launcher import message_box, stop

    stop()
except Exception as exc:  # noqa: BLE001
    try:
        message_box(f"停止失败：\n{type(exc).__name__}: {exc}", "懒人求职")
    except Exception:
        pass
    sys.exit(1)
