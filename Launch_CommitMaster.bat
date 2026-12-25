@echo off
rem Runs CommitMaster from the source code in this folder.
cd /d "%~dp0"
where pythonw >nul 2>&1
if errorlevel 1 (
    echo Python was not found. Install Python 3.10 or newer from python.org, then run: pip install -r requirements.txt
    pause
    exit /b 1
)
start "" pythonw app.py
