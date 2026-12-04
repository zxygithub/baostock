@echo off
REM ============================================================================
REM BaoStock Windows launcher
REM Usage: baostock_download.bat <command> [options]
REM Commands: init | full | update | check | status | logs | help
REM
REM Default Python is python3.10 env. Edit PYTHON below to change it.
REM ============================================================================
setlocal

set "PYTHON=C:\Users\cuizy52127\AppData\Local\miniconda3\envs\python3.10\python.exe"
set "SCRIPT_DIR=%~dp0"
set "RUNNER=%SCRIPT_DIR%scripts\win_runner.py"

if not exist "%PYTHON%" (
    echo [ERROR] Python not found: %PYTHON%
    echo Please edit the PYTHON variable at the top of this file.
    pause
    exit /b 1
)

"%PYTHON%" "%RUNNER%" %*

echo.
echo [DONE] exit code: %errorlevel%
pause
exit /b %errorlevel%
