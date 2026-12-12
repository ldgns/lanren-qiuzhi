@echo off
rem Weekly cleanup: delete candidate history older than 7 days
rem Called by Windows Task Scheduler; can also be run manually.
setlocal
chcp 65001 >nul
set PYTHONIOENCODING=utf-8
cd /d "%~dp0.."

set "PY="
if exist "%~dp0..\.venv\Scripts\python.exe" set "PY=%~dp0..\.venv\Scripts\python.exe"
if not defined PY if exist "%~dp0..\.buildvenv\Scripts\python.exe" set "PY=%~dp0..\.buildvenv\Scripts\python.exe"
if not defined PY for %%V in (314 313 312 311) do if not defined PY if exist "%LOCALAPPDATA%\Programs\Python\Python%%V\python.exe" set "PY=%LOCALAPPDATA%\Programs\Python\Python%%V\python.exe"
if not defined PY set "PY=python"

echo [%date% %time%] start >> "data\prune_history.log"
"%PY%" tools\prune_history.py --days 7 >> "data\prune_history.log" 2>&1
echo [%date% %time%] exit %ERRORLEVEL% >> "data\prune_history.log"
endlocal
