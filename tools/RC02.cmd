@echo off
setlocal
chcp 65001 >nul
set "APP=%LOCALAPPDATA%\ShipPilotApp"
set "PY=%APP%\releases\1.1.1\runtime\python.exe"
if not exist "%PY%" goto invalid
if not exist "%APP%\ShipPilot.exe" goto invalid
echo 正在核验安装文件，请保留此窗口，等待下方显示结果。
"%APP%\ShipPilot.exe" --verify 1.1.1
if errorlevel 1 goto invalid
"%PY%" -I -B -X utf8 -u "%~dp0rc_launcher.py" %*
set "RESULT=%ERRORLEVEL%"
if not defined RC02_BATCH pause
exit /b %RESULT%
:invalid
echo 未找到 ShipPilot 1.1.1 或安装文件校验异常，请联系运维核对版本和完整性。
if not defined RC02_BATCH pause
exit /b 2
