@echo off
setlocal
cd /d "%~dp0.."
call prepare.cmd
if errorlevel 1 exit /b 1
set "P1_REPORT_30=%CD%\artifacts\extra30"
set "P1_EXTRA_REPORT=%P1_REPORT_30%"
if not exist "%P1_REPORT_30%" mkdir "%P1_REPORT_30%"
"%P1_PY%" -m pytest -q --tb=short tests/review_contention.py tests/recovery_matrix.py tests/trace_matrix.py "--junitxml=%P1_REPORT_30%\extended.xml"
exit /b %errorlevel%
