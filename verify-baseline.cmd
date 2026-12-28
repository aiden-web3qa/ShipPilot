@echo off
setlocal
cd /d "%~dp0"
set "PYTHONUTF8=1"
set "PYTHONDONTWRITEBYTECODE=1"
if not exist ".venv\Scripts\python.exe" (
  echo Run prepare.cmd first. See README.md.
  exit /b 1
)
if not exist "node_modules\@embedded-postgres\windows-x64\native\bin\postgres.exe" (
  echo Missing PostgreSQL runtime. Run prepare.cmd first.
  exit /b 1
)
if not exist ".local\node_modules\playwright\package.json" (
  echo Install the local Playwright dependency. See README.md.
  exit /b 1
)
set "NODE_PATH=%CD%\.local\node_modules"
set "P1_PG_BIN=%CD%\node_modules\@embedded-postgres\windows-x64\native\bin"
set "P1_FFPROBE=%CD%\node_modules\@ffprobe-installer\win32-x64\ffprobe.exe"
call npm.cmd run build
if errorlevel 1 exit /b 1
".venv\Scripts\python.exe" -B -m pytest -q -W error tests/test_baseline_gate.py
if errorlevel 1 exit /b 1
".venv\Scripts\python.exe" -B -u -m tools.verify_baseline %*
exit /b %errorlevel%
