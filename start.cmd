@echo off
setlocal
cd /d "%~dp0"
if not exist ".venv\Scripts\python.exe" (
  echo Install dependencies first. See README.md.
  pause
  exit /b 1
)
set "TIRAZH_CODEX=0"
set "TIRAZH_TG_SESSION="
set "TIRAZH_BOT_TOKEN="
set "TIRAZH_PORT=8787"
set "TIRAZH_DATA=%CD%\data"
echo http://127.0.0.1:8787/
".venv\Scripts\python.exe" app.py
if errorlevel 1 pause
