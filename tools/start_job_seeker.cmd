@echo off
rem Start the dedicated job-seeker Edge (port 9238, separate profile).
rem Double-click this file. Do NOT run it from an agent/sandbox shell,
rem otherwise the browser may be killed together with that shell.
setlocal
cd /d "%~dp0.."

set "PY="
if exist "%~dp0..\.venv\Scripts\python.exe" set "PY=%~dp0..\.venv\Scripts\python.exe"
if not defined PY if exist "%~dp0..\.buildvenv\Scripts\python.exe" set "PY=%~dp0..\.buildvenv\Scripts\python.exe"
if not defined PY for %%V in (314 313 312 311) do if not defined PY if exist "%LOCALAPPDATA%\Programs\Python\Python%%V\python.exe" set "PY=%LOCALAPPDATA%\Programs\Python\Python%%V\python.exe"
if not defined PY set "PY=python"

"%PY%" tools\launch_job_seeker.py
echo.
timeout /t 4 >nul
endlocal
