@echo off
cd /d "%~dp0..\.."
node tools\build_review_queue.mjs
pause
