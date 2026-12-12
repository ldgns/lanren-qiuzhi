"""懒人求职停止器（打包成 exe）。双击 = 结束后台服务。"""

import sys

try:
    from launcher_common import message_box, stop

    stop()
except Exception as exc:  # noqa: BLE001
    try:
        message_box(f"停止失败：\n{type(exc).__name__}: {exc}")
    except Exception:
        pass
    sys.exit(1)
