@echo off
chcp 65001 >nul
rem 重新打包桌面版 exe（只在「启动器自身的逻辑」改动时才需要跑）
cd /d "%~dp0.."

if not exist ".buildvenv\Scripts\python.exe" (
  echo 正在创建打包环境...
  python -m venv .buildvenv || goto :fail
)
".buildvenv\Scripts\python.exe" -m pip install -q --disable-pip-version-check pyinstaller || goto :fail

echo 正在打包...
".buildvenv\Scripts\pyinstaller.exe" --noconfirm --onefile --noconsole --paths tools ^
  --name ResumeAssistant --icon "%~dp0..\assets\app.ico" ^
  --distpath dist_app --workpath build_app --specpath build_app tools\app_start.py || goto :fail
".buildvenv\Scripts\pyinstaller.exe" --noconfirm --onefile --noconsole --paths tools ^
  --name ResumeAssistantStop --icon "%~dp0..\assets\stop.ico" ^
  --distpath dist_app --workpath build_app --specpath build_app tools\app_stop.py || goto :fail

copy /y "dist_app\ResumeAssistant.exe" "懒人求职.exe" >nul
if not exist "tools\bin" mkdir "tools\bin"
copy /y "dist_app\ResumeAssistantStop.exe" "tools\bin\停止服务.exe" >nul
rmdir /s /q build_app dist_app

echo.
echo 打包完成：懒人求职.exe（tools\bin\停止服务.exe 是应急用的后台停止器）
echo 把它们复制到桌面即可（或直接用项目里已生成的这两个）。
pause
exit /b 0

:fail
echo.
echo 打包失败，请检查上面的报错。
pause
exit /b 1
