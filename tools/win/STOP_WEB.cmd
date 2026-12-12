@echo off
rem 停止后台服务：和桌面「停止」图标走同一个入口。
setlocal
cd /d "%~dp0..\.."

set "ZHIDA_PYTHONW="
if exist "%~dp0..\..\.venv\Scripts\pythonw.exe" set "ZHIDA_PYTHONW=%~dp0..\..\.venv\Scripts\pythonw.exe"
if not defined ZHIDA_PYTHONW if exist "%~dp0..\..\.buildvenv\Scripts\pythonw.exe" set "ZHIDA_PYTHONW=%~dp0..\..\.buildvenv\Scripts\pythonw.exe"
if not defined ZHIDA_PYTHONW if exist "%WINDIR%\pyw.exe" set "ZHIDA_PYTHONW=%WINDIR%\pyw.exe"
if not defined ZHIDA_PYTHONW for %%V in (314 313 312 311 310) do if not defined ZHIDA_PYTHONW if exist "%LOCALAPPDATA%\Programs\Python\Python%%V\pythonw.exe" set "ZHIDA_PYTHONW=%LOCALAPPDATA%\Programs\Python\Python%%V\pythonw.exe"
if not defined ZHIDA_PYTHONW for %%P in (pyw.exe pythonw.exe) do if not defined ZHIDA_PYTHONW if not "%%~$PATH:P"=="" set "ZHIDA_PYTHONW=%%~$PATH:P"

if not defined ZHIDA_PYTHONW (
  echo 未找到 pythonw.exe，无法停止。可在任务管理器里结束 pythonw.exe。
  pause
  exit /b 1
)

start "" "%ZHIDA_PYTHONW%" "%~dp0..\..\stopper.pyw"
endlocal
exit /b 0
