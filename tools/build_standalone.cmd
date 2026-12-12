@echo off
rem 打独立版：一个 exe 自带 Python 和页面，别人不用装环境。
rem 只打包 config\examples，绝不把本机 config\*.json（含招聘条件/话术）塞进 exe。
setlocal
cd /d "%~dp0.."

if not exist ".buildvenv\Scripts\python.exe" (
  echo 正在创建打包环境...
  python -m venv .buildvenv || goto :fail
)
".buildvenv\Scripts\python.exe" -m pip install -q --disable-pip-version-check pyinstaller || goto :fail

echo 正在打包主程序...
".buildvenv\Scripts\pyinstaller.exe" --noconfirm --onefile --noconsole --clean ^
  --name LanrenQiuzhi --icon "%CD%\assets\app.ico" --paths "%CD%\src" ^
  --add-data "%CD%\src;src" --add-data "%CD%\web;web" --add-data "%CD%\config\examples;config\examples" ^
  --add-data "%CD%\prompts;prompts" --add-data "%CD%\assets;assets" --add-data "%CD%\config.json;." ^
  --distpath dist_app --workpath build_app --specpath build_app tools\standalone_entry.py || goto :fail

copy /y "dist_app\LanrenQiuzhi.exe" "懒人求职.exe" >nul

echo 正在打包停止器...
".buildvenv\Scripts\pyinstaller.exe" --noconfirm --onefile --noconsole ^
  --name LanrenQiuzhiStop --icon "%CD%\assets\stop.ico" --paths "%CD%\tools" ^
  --distpath dist_app --workpath build_app --specpath build_app tools\app_stop.py || goto :fail

copy /y "dist_app\LanrenQiuzhiStop.exe" "停止懒人求职.exe" >nul

echo.
echo 打包完成：懒人求职.exe（双击起服务）、停止懒人求职.exe（起不来或要退出时用）
echo 首次运行会在 exe 旁边铺出 web\ config\ prompts\ data\。
echo 分发：把这两个 exe 和「使用说明.txt」压进一个 zip 即可。
pause
exit /b 0

:fail
echo.
echo 打包失败，请检查上面的报错。
pause
exit /b 1
