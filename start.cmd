@echo off
setlocal
cd /d "%~dp0"
call prepare.cmd
if errorlevel 1 goto failed
if /I "%~1"=="--smoke" (
    "%P1_PY%" -m pilot --smoke
) else if /I "%~1"=="--engineering" (
    "%P1_PY%" -m pilot --open --engineering
) else (
    "%P1_PY%" -m pilot --open
)
if not errorlevel 1 exit /b 0
:failed
echo Start failed. See README.md.
if /I not "%~1"=="--smoke" pause
exit /b 1
