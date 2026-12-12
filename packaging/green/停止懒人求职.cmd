@echo off
rem 停掉绿色版后台服务：读 data\web.pid 后结束进程。
setlocal
cd /d "%~dp0"

if not exist "data\web.pid" (
  echo 服务没有在运行。
  pause
  exit /b 0
)

set /p PID=<"data\web.pid"
if "%PID%"=="" (
  echo 没读到进程号，可以在任务管理器里结束 pythonw.exe。
  pause
  exit /b 1
)

taskkill /PID %PID% /F >nul 2>&1
if errorlevel 1 (
  echo 进程 %PID% 已经不在了，顺手清理标记。
) else (
  echo 已停止。
)
del "data\web.pid" >nul 2>&1
ping -n 3 127.0.0.1 >nul
exit /b 0
