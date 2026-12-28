@echo off
setlocal
cd /d "%~dp0"
call prepare.cmd
if errorlevel 1 exit /b 1
"%P1_PY%" -m pilot.net_server %*
exit /b %errorlevel%
