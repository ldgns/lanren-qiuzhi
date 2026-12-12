"""双击图标走这里：启动服务并打开控制台，全程不弹黑窗口。"""

import os
import sys

ROOT = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(ROOT, "src"))

try:
    from resume_assistant.desktop_launcher import message_box, start

    start()
except Exception as exc:  # noqa: BLE001 - 没有控制台时，静默失败最要命
    try:
        message_box(
            f"启动器出错了：\n{type(exc).__name__}: {exc}\n\n项目目录：{ROOT}",
            "懒人求职",
        )
    except Exception:
        pass
    sys.exit(1)
