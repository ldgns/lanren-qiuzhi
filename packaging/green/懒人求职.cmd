@echo off
rem 绿色版入口：用包里自带的 python，不依赖系统有没有装 Python。
setlocal
cd /d "%~dp0"

if not exist "%~dp0python\pythonw.exe" (
  echo 缺少 python 目录，压缩包可能没解压完整。
  pause
  exit /b 1
)

rem 已经在跑就只打开控制台，避免起第二个实例
"%~dp0python\python.exe" -c "import socket,sys;s=socket.socket();s.settimeout(0.6);sys.exit(0 if s.connect_ex(('127.0.0.1',8770))==0 else 1)" 2>nul
if not errorlevel 1 (
  echo 服务已经在运行，直接打开控制台。
  start "" http://127.0.0.1:8770/console
  exit /b 0
)

echo 正在启动懒人求职...
rem 交给 懒人求职.pyw：它会判断服务是不是旧进程，必要时先停再起
start "" "%~dp0python\pythonw.exe" "%~dp0懒人求职.pyw"

for /l %%i in (1,1,30) do (
  "%~dp0python\python.exe" -c "import socket,sys;s=socket.socket();s.settimeout(0.4);sys.exit(0 if s.connect_ex(('127.0.0.1',8770))==0 else 1)" 2>nul
  if not errorlevel 1 goto :open
  ping -n 2 127.0.0.1 >nul
)

echo 启动超时：30 秒内端口没有响应。
echo 先双击「停止懒人求职.cmd」，再试一次；仍不行就把这个窗口的报错发出来。
pause
exit /b 1

:open
rem 浏览器由 懒人求职.pyw 打开，这里不重复开第二个标签
echo.
echo 已启动：http://127.0.0.1:8770/console
echo 关闭本窗口不影响服务；要停止请双击「停止懒人求职.cmd」。
rem 不留窗口：两秒后自动关掉（只有出错时才停住让人看）
ping -n 3 127.0.0.1 >nul
exit /b 0
