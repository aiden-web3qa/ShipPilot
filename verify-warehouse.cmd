@echo off
setlocal
cd /d "%~dp0"
set "PYTHONUTF8=1"
if not exist ".venv\Scripts\python.exe" (
  echo Run prepare.cmd first. 1>&2
  exit /b 2
)
".venv\Scripts\python.exe" -B -m tools.verify_warehouse %*
exit /b %errorlevel%
