#!/usr/bin/env bash
# LazyPCUser launcher (macOS/Linux)
set -e
cd "$(dirname "$0")"
export PYTHONIOENCODING=utf-8

if [ ! -d .venv ]; then
  echo "Creating virtual environment..."
  python3 -m venv .venv
fi

# shellcheck disable=SC1091
source .venv/bin/activate
pip install --upgrade pip >/dev/null
pip install -r requirements.txt
# No playwright install needed: browser-use 0.13 drives your installed
# Chrome/Edge/Chromium directly. Set BROWSER_EXECUTABLE in .env to override.

if [ ! -f .env ]; then
  cp .env.example .env
  echo "Created .env from .env.example - set OLLAMA_MODEL to a model you have pulled."
fi

echo "Starting LazyPCUser at http://127.0.0.1:8765 ..."
python main.py
