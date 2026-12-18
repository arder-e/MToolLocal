@echo off
cd /d "%~dp0"
rem Build a single-file Windows EXE (needs Python 3.12 with tkinter and PyInstaller: pip install pyinstaller)
set "PY=python"
where python >nul 2>nul || set "PY=py -3"
%PY% -m PyInstaller --noconfirm --clean --onefile --windowed ^
  --name MToolLocal ^
  --icon icon.ico ^
  --add-data "icon.ico;." ^
  --add-data "web;web" ^
  --collect-submodules core ^
  gui.py
if errorlevel 1 (
  echo Build failed.
  pause
  exit /b 1
)
echo Built: dist\MToolLocal.exe
pause
