@echo off
title CommitMaster - Build
cd /d "%~dp0"
echo Step 1 of 2: portable program (dist\CommitMaster-User.exe and dist\CommitMaster.zip)
python build_exe.py
if errorlevel 1 goto failed
echo.
echo Step 2 of 2: Microsoft Store package (dist\CommitMaster.msix) and a test copy for this PC
python build_msix.py --test-sign
if errorlevel 1 goto failed
echo.
echo Finished. Everything is in the dist folder.
pause
exit /b 0

:failed
echo.
echo The build stopped. The reason is shown above; nothing after that point was built.
pause
exit /b 1
