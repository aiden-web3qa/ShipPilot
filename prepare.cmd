@echo off
cd /d "%~dp0"
set "PYTHONUTF8=1"
set "P1_PY=.venv\Scripts\python.exe"
if exist "%P1_PY%" (
    "%P1_PY%" -c "import fastapi,uvicorn,psycopg,cryptography,rfc8785,jwt,av,PIL,zxingcpp,celery,redis,networkx,websockets,fakeredis,lightgbm,sklearn,onnx,onnxruntime,asn1crypto" 2>nul
    if not errorlevel 1 goto pg
)
if defined P1_PYTHON (
    "%P1_PYTHON%" -m venv .venv
) else (
    py -3.12 -m venv .venv
)
if errorlevel 1 (
    echo Python 3.12 required. See README.md or set P1_PYTHON to python.exe.
    exit /b 1
)
"%P1_PY%" -m pip install -r requirements.lock
if errorlevel 1 exit /b 1
:pg
if defined P1_PG_BIN exit /b 0
if exist "node_modules\@ffprobe-installer\win32-x64\ffprobe.exe" if exist "node_modules\@embedded-postgres\windows-x64\native\bin\postgres.exe" exit /b 0
call npm.cmd ci --ignore-scripts --no-fund --no-audit
exit /b %errorlevel%
