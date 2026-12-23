@echo off
rem Sets up Shortlist on first run, then starts it.
cd /d "%~dp0"
if not exist .venv\Scripts\python.exe (
  py -3 -m venv .venv 2>nul || python -m venv .venv || goto nopython
)
.venv\Scripts\python.exe -c "import sys; sys.exit(sys.version_info < (3, 10))" || goto oldpython
.venv\Scripts\python.exe -m pip install -q --disable-pip-version-check -r requirements.txt || exit /b 1
if not defined PORT set PORT=8000
echo Shortlist is starting at http://localhost:%PORT% (Ctrl+C to stop)
.venv\Scripts\python.exe -m uvicorn app.main:app --host 127.0.0.1 --port %PORT%
exit /b
:oldpython
echo Shortlist needs Python 3.10 or newer. Install it, delete the .venv folder, then try again.
exit /b 1
:nopython
echo Install Python 3.10 or newer from https://www.python.org/downloads/ first.
exit /b 1
