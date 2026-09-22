@echo off
REM LazyPCUser tray launcher (no console window)
setlocal
cd /d "%~dp0"
chcp 65001 >nul
set PYTHONIOENCODING=utf-8

if not exist .venv (
  echo Creating virtual environment first...
  python -m venv .venv || goto :err
  call .venv\Scripts\activate.bat
  python -m pip install --upgrade pip >nul
  pip install -r requirements.txt || goto :err
)

start "" ".venv\Scripts\pythonw.exe" tray_app.py
goto :eof

:err
echo.
echo Setup failed - see messages above.
pause
