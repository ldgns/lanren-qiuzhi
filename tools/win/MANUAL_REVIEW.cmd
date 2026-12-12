@echo off
cd /d "%~dp0..\.."
node tools\sync_review_queue.mjs
if errorlevel 1 (
  echo Excel 审核表同步失败，已停止。
  pause
  exit /b 1
)
python -m src.resume_assistant manual-review
pause
