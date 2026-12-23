#!/bin/sh
# Sets up Shortlist on first run, then starts it.
set -e
cd "$(dirname "$0")"
if [ ! -x .venv/bin/python ]; then
  python3 -c 'import sys; sys.exit(sys.version_info < (3, 10))' || {
    echo "Shortlist needs Python 3.10 or newer: https://www.python.org/downloads/"; exit 1; }
  python3 -m venv .venv
fi
.venv/bin/python -m pip install -q --disable-pip-version-check -r requirements.txt
echo "Shortlist is starting at http://localhost:${PORT:-8000} (Ctrl+C to stop)"
exec .venv/bin/python -m uvicorn app.main:app --host 127.0.0.1 --port "${PORT:-8000}"
