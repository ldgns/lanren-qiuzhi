@echo off
rem 启动控制台：复用本机无窗口解释器，不经过打包 exe。
setlocal
cd /d "%~dp0..\.."

set "ZHIDA_PYTHONW="
if exist "%~dp0..\..\.venv\Scripts\pythonw.exe" set "ZHIDA_PYTHONW=%~dp0..\..\.venv\Scripts\pythonw.exe"
if not defined ZHIDA_PYTHONW if exist "%~dp0..\..\.buildvenv\Scripts\pythonw.exe" set "ZHIDA_PYTHONW=%~dp0..\..\.buildvenv\Scripts\pythonw.exe"
if not defined ZHIDA_PYTHONW if exist "%WINDIR%\pyw.exe" set "ZHIDA_PYTHONW=%WINDIR%\pyw.exe"
if not defined ZHIDA_PYTHONW for %%V in (314 313 312 311 310) do if not defined ZHIDA_PYTHONW if exist "%LOCALAPPDATA%\Programs\Python\Python%%V\pythonw.exe" set "ZHIDA_PYTHONW=%LOCALAPPDATA%\Programs\Python\Python%%V\pythonw.exe"
if not defined ZHIDA_PYTHONW for %%P in (pyw.exe pythonw.exe) do if not defined ZHIDA_PYTHONW if not "%%~$PATH:P"=="" set "ZHIDA_PYTHONW=%%~$PATH:P"

if not defined ZHIDA_PYTHONW (
  echo 未找到 pyw.exe 或 pythonw.exe，请先安装 Python 3.11 或更新版本。
  echo 也可按 README.md 在项目目录手动运行：
  echo python -m resume_assistant web --web-port 8770
  pause
  exit /b 1
)

start "" "%ZHIDA_PYTHONW%" "%~dp0..\..\launcher.pyw"
endlocal
exit /b 0
