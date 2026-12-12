@echo off
cd /d "%~dp0..\.."
python -m src.resume_assistant screen --limit 10
if errorlevel 1 (
  pause
  exit /b 1
)
node tools\build_review_queue.mjs
pause
