@echo off
rem Opens the admin terminal for this computer. For a cloud server, run:
rem   Launch_Admin_Terminal.bat --server https://your-server
title CommitMaster admin terminal
cd /d "%~dp0"
python admin_terminal.py %*
echo.
pause
