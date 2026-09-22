@echo off
REM LazyPCUser launcher (Windows)
setlocal
cd /d "%~dp0"
chcp 65001 >nul
set PYTHONIOENCODING=utf-8

if not exist .venv (
  echo Creating virtual environment...
  python -m venv .venv || goto :err
)

call .venv\Scripts\activate.bat
python -m pip install --upgrade pip >nul
pip install -r requirements.txt || goto :err
REM No playwright install needed: browser-use 0.13 drives your installed
REM Chrome/Edge/Chromium directly. Set BROWSER_EXECUTABLE in .env to override.

if not exist .env (
  copy .env.example .env >nul
  echo Created .env from .env.example - set OLLAMA_MODEL to a model you have pulled.
)

echo.
echo Starting LazyPCUser at http://127.0.0.1:8765 ...
start "" http://127.0.0.1:8765
python main.py
goto :eof

:err
echo.
echo Setup failed - see messages above.
pause
