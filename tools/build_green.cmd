@echo off
rem 打绿色版：官方嵌入式 Python + 源码，解压双击 懒人求职.cmd 就能用。
rem 需要先把 python-3.13.10-embed-amd64.zip 放到 vendor\（链接见 tools\build_green.py）。
setlocal
cd /d "%~dp0.."

set "PY=python"
if exist ".buildvenv\Scripts\python.exe" set "PY=.buildvenv\Scripts\python.exe"

"%PY%" tools\build_green.py || goto :fail

echo.
echo 产物：dist_green\懒人求职-绿色版\ 和 dist_green\懒人求职-绿色版.zip
pause
exit /b 0

:fail
echo.
echo 打包失败，请检查上面的报错。
pause
exit /b 1
