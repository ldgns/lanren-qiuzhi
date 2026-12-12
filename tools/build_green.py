"""打绿色版：官方嵌入式 Python + 源码，双击 `懒人求职.cmd` 即可运行。

为什么不用 PyInstaller 的 exe：Windows 11 的「智能应用控制」（SAC）会拦截
没有数字签名的可执行文件，自打包的 exe 一律被挡，而且没有「仍要运行」按钮。
`python.exe` 由 Python 软件基金会签名，SAC 放行，所以改用「嵌入式解释器 + 源码」
这种分发形态，代价是目录里能看到 python\\，好处是解压即用、不用装环境。
"""

from __future__ import annotations

import shutil
import zipfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
EMBED = ROOT / "vendor" / "python-3.13.10-embed-amd64.zip"
OUT = ROOT / "dist_green" / "懒人求职-绿色版"
PTH_NAME = "python313._pth"
# 源站、本机草稿、Agent 工作记忆和 Python 缓存都不该进包。
# 特别是 skill/**/.workbuddy/memory 可能含本机路径、业务记录等私人内容。
SKIP_DIRS = {"__pycache__", "site-source", "pending", ".workbuddy"}


def copy_tree(src: Path, dst: Path) -> None:
    for path in src.rglob("*"):
        if path.is_dir():
            continue
        if any(part in SKIP_DIRS for part in path.relative_to(src).parts):
            continue
        target = dst / path.relative_to(src)
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(path, target)


#: 只打包运行时真正会用到的脚本：投递/搜索脚本由服务端子进程调起，
#: mcp_server.py 是「接入 Agent」的入口。打包/诊断工具留在源码仓库里，
#: 进了安装包只会让人多点错。
TOOLS_FILES = (
    "deliver_run.py",
    "job_seeker.py",
    "launch_job_seeker.py",
    "mcp_server.py",
    "zhaopin.py",
    "liepin.py",
    "qiancheng.py",
    "cdp_shot.py",
    "boss_fill.py",
    "boss_probe.py",
    "prune_history.py",
    "sync_review_queue.mjs",
    "build_review_queue.mjs",
)


def copy_tools(dst: Path) -> None:
    dst.mkdir(parents=True, exist_ok=True)
    for name in TOOLS_FILES:
        source = ROOT / "tools" / name
        if source.exists():
            shutil.copy2(source, dst / name)


def main() -> int:
    if not EMBED.exists():
        print(f"缺少 {EMBED.relative_to(ROOT)}")
        print("先下载官方嵌入式包放到 vendor\\：")
        print("https://www.python.org/ftp/python/3.13.10/python-3.13.10-embed-amd64.zip")
        return 1

    if OUT.exists():
        shutil.rmtree(OUT)

    python_dir = OUT / "python"
    python_dir.mkdir(parents=True)
    with zipfile.ZipFile(EMBED) as archive:
        archive.extractall(python_dir)

    # 嵌入式解释器默认只找自带的标准库；把源码目录和 site-packages 加进去。
    pth = python_dir / PTH_NAME
    lines = pth.read_text(encoding="utf-8").splitlines()
    for extra in (r"..\src", r"Lib\site-packages"):
        if extra not in lines:
            lines.insert(2, extra)
    pth.write_text("\r\n".join(lines) + "\r\n", encoding="utf-8")

    site_packages = python_dir / "Lib" / "site-packages"
    site_packages.mkdir(parents=True, exist_ok=True)
    for wheel in sorted((ROOT / "vendor").glob("*.whl")):
        with zipfile.ZipFile(wheel) as archive:
            for name in archive.namelist():
                if name.endswith("/") or ".dist-info/" in name:
                    continue
                archive.extract(name, site_packages)
        print(f"内置 {wheel.name}")

    copy_tree(ROOT / "src", OUT / "src")
    copy_tree(ROOT / "web", OUT / "web")
    copy_tree(ROOT / "prompts", OUT / "prompts")
    (OUT / "assets").mkdir(exist_ok=True)
    for name in ("app.png", "app.ico", "stop.png", "stop.ico"):
        shutil.copy2(ROOT / "assets" / name, OUT / "assets" / name)
    copy_tools(OUT / "tools")
    # 只带 Skill 说明和引用资料；copy_tree 会排除本机 .workbuddy 工作记忆。
    copy_tree(ROOT / "skill", OUT / "skill")
    (OUT / "docs").mkdir(parents=True, exist_ok=True)
    shutil.copy2(ROOT / "docs" / "AGENT_API.md", OUT / "docs" / "AGENT_API.md")
    shutil.copy2(ROOT / "config.json", OUT / "config.json")
    shutil.copytree(ROOT / "config" / "examples", OUT / "config" / "examples")

    for name in ("懒人求职.cmd", "懒人求职.pyw", "停止懒人求职.cmd"):
        shutil.copy2(ROOT / "packaging" / "green" / name, OUT / name)
    shutil.copy2(ROOT / "README.md", OUT / "使用说明.txt")

    archive_path = OUT.parent / "懒人求职-绿色版.zip"
    with zipfile.ZipFile(archive_path, "w", zipfile.ZIP_DEFLATED, compresslevel=6) as archive:
        for path in sorted(OUT.rglob("*")):
            if path.is_file():
                archive.write(path, Path("懒人求职-绿色版") / path.relative_to(OUT))
    print(f"完成：{archive_path}（{archive_path.stat().st_size / 1048576:.1f} MB）")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
