@echo off
title CommitMaster - Test certificate
rem Only needed to install dist\CommitMaster-test.msix on your own PC. Never give this to users:
rem the Microsoft Store version needs no certificate.
rem   Install_Certificate.bat           trust the test certificate for app installation
rem   Install_Certificate.bat remove    stop trusting it
setlocal
set "CERT=%~dp0dist\CommitMaster-TestCert.cer"
if not exist "%CERT%" (
    echo %CERT% was not found. Run: python build_msix.py --test-sign
    pause
    exit /b 1
)
net session >nul 2>&1
if errorlevel 1 (
    echo Right-click this file and choose "Run as administrator".
    pause
    exit /b 1
)
set "ACTION=Import-Certificate -FilePath $env:CERT -CertStoreLocation Cert:\LocalMachine\TrustedPeople | Out-Null; 'The test certificate is trusted for installing apps.'"
if /i "%~1"=="remove" set "ACTION=$t=(New-Object Security.Cryptography.X509Certificates.X509Certificate2 $env:CERT).Thumbprint; Get-ChildItem Cert:\LocalMachine\TrustedPeople,Cert:\LocalMachine\Root | Where-Object Thumbprint -eq $t | Remove-Item; 'The test certificate is no longer trusted.'"
powershell -NoProfile -Command "$ErrorActionPreference='Stop'; %ACTION%"
pause
