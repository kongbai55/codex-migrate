@echo off
chcp 65001 >nul
set PYTHONUTF8=1
cd /d "%~dp0"
where py >nul 2>&1
if %errorlevel%==0 (
  py -3 -B gpt_migrate.py
  goto end
)
where python >nul 2>&1
if %errorlevel%==0 (
  python -B gpt_migrate.py
  goto end
)
echo Python 3.9 or newer is required.
echo Install it from https://www.python.org/downloads/
:end
echo.
pause
