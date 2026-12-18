@echo off
chcp 65001 >nul
setlocal
set PYTHONUTF8=1
where py >nul 2>&1
if errorlevel 1 goto python
py -3 -B -c "import sys; sys.exit(sys.version_info < (3,9))"
if errorlevel 1 goto python
py -3 -B "%~dp0gpt_migrate_gui.py"
set "gpt_gui_exit=%errorlevel%"
goto result
:python
where python >nul 2>&1
if errorlevel 1 goto unavailable
python -B -c "import sys; sys.exit(sys.version_info < (3,9))"
if errorlevel 1 goto unavailable
python -B "%~dp0gpt_migrate_gui.py"
set "gpt_gui_exit=%errorlevel%"
goto result
:unavailable
set "gpt_gui_exit=1"
:result
if "%gpt_gui_exit%"=="0" exit /b 0
echo.
echo 无法启动图形窗口。请使用带 Tcl/Tk 的 Python 3.9 或以上，或运行同目录的 启动_Windows.bat 打开终端模式。
pause
exit /b %gpt_gui_exit%
