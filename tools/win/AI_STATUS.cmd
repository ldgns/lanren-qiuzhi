@echo off
cd /d "%~dp0..\.."
python -m src.resume_assistant ai-status
pause
