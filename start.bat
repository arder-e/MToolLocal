@echo off
cd /d "%~dp0"
rem Prefer local Python 3.12 with tkinter (pythonw = no console window)
set "PYW=%LOCALAPPDATA%\Programs\Python\Python312\pythonw.exe"
if exist "%PYW%" (
  start "" "%PYW%" "%~dp0gui.py"
  exit /b 0
)
where py >nul 2>nul
if not errorlevel 1 (
  py -3 -c "import tkinter" >nul 2>nul
  if not errorlevel 1 (
    start "" pyw -3 "%~dp0gui.py"
    exit /b 0
  )
)
where pythonw >nul 2>nul
if not errorlevel 1 (
  start "" pythonw "%~dp0gui.py"
  exit /b 0
)
echo Python 3 with tkinter not found. Install Python 3.12 x64 with tcl/tk.
pause
exit /b 1
