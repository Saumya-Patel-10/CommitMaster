@echo off
title CommitMaster Central Server
cd /d "%~dp0"
echo ========================================================
echo   CommitMaster Central Server
echo ========================================================
echo.

echo Starting server on port 8000...
echo Accessible on localhost and LAN.
echo.
python server.py --host 0.0.0.0 --port 8000
pause
