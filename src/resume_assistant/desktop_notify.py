"""Windows 系统通知；全局提醒不退回站内卡片或自绘浮窗。"""

from __future__ import annotations

import base64
import html
import subprocess
import sys
import time
from pathlib import Path

SCRIPT = Path(__file__).resolve()

#: 借用 PowerShell 已注册的 AppID，否则 Toast 不会显示。
_APP_ID = "{1AC14E77-02E7-4E5D-B744-2EB1AE5198B7}\\WindowsPowerShell\\v1.0\\powershell.exe"


def notify_card(title: str, message: str = "", seconds: float = 15.0) -> bool:
    """永远用自绘大卡片提醒：系统 Toast 的高度由 Windows 定死，改不了。

    卡片由独立进程画，不依赖浏览器，也不受控制台开没开影响。
    """
    return _notify_process(title, message, seconds)


def notify(title: str, message: str = "", seconds: float = 6.0) -> bool:
    """非阻塞地发 Windows Toast；失败返回 False，不用自绘窗口冒充系统通知。"""
    del seconds  # 由 Windows 通知中心控制显示时长。
    return sys.platform == "win32" and _notify_windows(title, message)


def _notify_windows(title: str, message: str) -> bool:
    script = f"""
[Windows.UI.Notifications.ToastNotificationManager, Windows.UI.Notifications, ContentType = WindowsRuntime] | Out-Null
[Windows.Data.Xml.Dom.XmlDocument, Windows.Data.Xml.Dom.XmlDocument, ContentType = WindowsRuntime] | Out-Null
$xml = New-Object Windows.Data.Xml.Dom.XmlDocument
$xml.LoadXml('<toast><visual><binding template="ToastGeneric"><text>{_xml(title)}</text><text>{_xml(_line(message, 0))}</text><text>{_xml(_line(message, 1))}</text></binding></visual></toast>')
$toast = [Windows.UI.Notifications.ToastNotification]::new($xml)
[Windows.UI.Notifications.ToastNotificationManager]::CreateToastNotifier('{_APP_ID}').Show($toast)
"""
    encoded = base64.b64encode(script.encode("utf-16-le")).decode("ascii")
    try:
        subprocess.Popen(
            [
                "powershell", "-NoProfile", "-NonInteractive",
                "-WindowStyle", "Hidden", "-EncodedCommand", encoded,
            ],
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000),
            close_fds=True,
        )
        return True
    except Exception:
        return False


def _line(message: str, index: int) -> str:
    """把正文按句号/分号拆成两行，Toast 里更好读，也能把卡片撑高一点。"""
    parts = [part.strip() for part in str(message or "").replace("；", "。").split("。") if part.strip()]
    if not parts:
        return ""
    return parts[index] if index < len(parts) else ""


def _xml(text: str) -> str:
    """转义成 XML 文本，同时把单引号处理成 PowerShell 单引号字面量可用的形式。"""
    return html.escape(str(text or ""), quote=False).replace("'", "''")


def _log(line: str) -> None:
    """把弹窗过程写进 data/notify.log：没有控制台时这是唯一的排查线索。"""
    try:
        path = SCRIPT.parents[2] / "data" / "notify.log"
        path.parent.mkdir(parents=True, exist_ok=True)
        with path.open("a", encoding="utf-8") as handle:
            handle.write(f"{time.strftime('%H:%M:%S')} {line}\n")
    except Exception:  # noqa: BLE001 - 日志失败不影响提醒
        pass


def _notify_process(title: str, message: str, seconds: float) -> bool:
    """兜底：起一个独立进程画卡片（没有 tkinter 时会静默失败）。"""
    try:
        return _spawn([sys.executable, str(SCRIPT), str(title), str(message), str(seconds)])
    except Exception:
        return False


def _spawn(argv: list[str]) -> bool:
    subprocess.Popen(
        argv,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000),
        close_fds=True,
    )
    return True


def show(title: str, message: str = "", seconds: float = 6.0) -> None:
    """仅供显式调用 notify_card 时显示自绘卡片。"""
    try:
        import tkinter as tk
    except Exception as exc:  # noqa: BLE001 - 没有 tkinter 也要留下痕迹
        _log(f"tkinter 不可用：{type(exc).__name__}: {exc}")
        return

    width, margin_right, margin_bottom = 640, 24, 48
    root = tk.Tk()
    root.overrideredirect(True)
    root.attributes("-topmost", True)
    try:
        root.attributes("-alpha", 0.97)
    except tk.TclError:
        pass

    frame = tk.Frame(root, bg="#1b2430", highlightthickness=1,
                     highlightbackground="#2f4457")
    frame.pack(fill="both", expand=True)
    tk.Frame(frame, bg="#f3c77b", width=4).pack(side="left", fill="y")

    body = tk.Frame(frame, bg="#1b2430")
    body.pack(side="left", fill="both", expand=True, padx=20, pady=16)
    tk.Label(
        body, text=title or "懒人求职", fg="#ffffff", bg="#1b2430",
        font=("Microsoft YaHei UI", 15, "bold"), anchor="w", justify="left",
        wraplength=width - 140,
    ).pack(fill="x")
    if message:
        tk.Label(
            body, text=message, fg="#b7c7d8", bg="#1b2430",
            font=("Microsoft YaHei UI", 12), anchor="w", justify="left",
            wraplength=width - 140,
        ).pack(fill="x", pady=(8, 0))

    close = tk.Label(body, text="×", fg="#7d8fa3", bg="#1b2430",
                     font=("Microsoft YaHei UI", 15), cursor="hand2")
    close.place(relx=1.0, y=6, anchor="ne", x=-2)
    close.bind("<Button-1>", lambda _event: root.destroy())

    root.update_idletasks()
    height = max(root.winfo_height(), 150)
    screen_w, screen_h = root.winfo_screenwidth(), root.winfo_screenheight()
    root.geometry(
        f"{width}x{height}+{screen_w - width - margin_right}+{screen_h - height - margin_bottom}"
    )
    root.update_idletasks()
    # 再抬一次：浏览器全屏时，光靠创建时的 -topmost 偶尔会被压住。
    root.lift()
    root.attributes("-topmost", True)
    _log(f"显示「{title}」geometry={root.geometry()} screen={screen_w}x{screen_h}")

    def check() -> None:
        _log(
            f"after 300ms mapped={root.winfo_ismapped()} viewable={root.winfo_viewable()} "
            f"size={root.winfo_width()}x{root.winfo_height()} "
            f"at {root.winfo_rootx()},{root.winfo_rooty()}"
        )

    root.after(300, check)
    root.after(int(max(1.0, seconds) * 1000), root.destroy)
    root.mainloop()


if __name__ == "__main__":
    args = sys.argv[1:]
    show(
        args[0] if args else "懒人求职",
        args[1] if len(args) > 1 else "",
        float(args[2]) if len(args) > 2 else 6.0,
    )
