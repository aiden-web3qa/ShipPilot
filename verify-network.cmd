@echo off
setlocal
cd /d "%~dp0"
set "SHIP_HUB_HOME="
call prepare.cmd
if errorlevel 1 exit /b 1
"%P1_PY%" -m tools.verify_network %*
set RESULT=%errorlevel%
if "%~1"=="" pause
exit /b %RESULT%
