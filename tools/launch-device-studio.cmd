@echo off
setlocal
set "python=%~dp0..\local\.venv\Scripts\pythonw.exe"
if not exist "%python%" (
    echo Python virtual environment is missing. See README.md for setup.
    pause
    exit /b 1
)
start "" "%python%" -X utf8 "%~dp0device-studio-gui.py" --mode device --operate-usb %*
