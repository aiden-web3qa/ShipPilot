@echo off
setlocal
cd /d "%~dp0"
call prepare.cmd
if errorlevel 1 exit /b 1
"%P1_PY%" -m tools.verify_field %*
set RESULT=%errorlevel%
if "%~1"=="" pause
exit /b %RESULT%
