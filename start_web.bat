@echo off
cd /d "%~dp0"
rem Legacy web console (browser UI). Kept as fallback; use start.bat for the desktop GUI.
set "PY=python"
where python >nul 2>nul || set "PY=py -3"
%PY% -c "import sys; print('Python', sys.version.split()[0])" || (
  echo Python 3 not found. Install it and add it to PATH.
  pause
  exit /b 1
)
echo Starting MToolLocal web console: http://127.0.0.1:8766
%PY% app.py
pause
