@echo off
setlocal
cd /d "%~dp0"
call prepare.cmd
if errorlevel 1 exit /b 1
"%P1_PY%" -m tools.verify_endurance %*
set RESULT=%errorlevel%
if "%~1"=="" pause
exit /b %RESULT%
