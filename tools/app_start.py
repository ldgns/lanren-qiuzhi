"""懒人求职启动器（打包成 exe）。双击 = 起服务 + 打开控制台。"""

import sys

try:
    from launcher_common import message_box, start

    if not start():
        sys.exit(1)
except Exception as exc:  # noqa: BLE001 - 无控制台，必须弹窗
    try:
        message_box(f"启动器出错：\n{type(exc).__name__}: {exc}")
    except Exception:
        pass
    sys.exit(1)
