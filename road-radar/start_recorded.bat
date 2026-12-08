@echo off
setlocal
cd /d "%~dp0"
where py >nul 2>&1
if errorlevel 1 (
    echo Install Python 3.10 or newer with the Windows Python Launcher.
    exit /b 1
)
if "%~1"=="--demo" goto data
set "SNIFFER=%~1"
if not defined SNIFFER set "SNIFFER=..\AOSnifferNET\bin\Release\AOSnifferNET.exe"
if not exist "%SNIFFER%" (
    echo AOSnifferNET.exe was not found. Build Release or pass the full executable path.
    exit /b 1
)
:data
if exist "ao-bin-dumps\cluster" if exist "ao-bin-dumps\templates" goto run
where git >nul 2>&1
if errorlevel 1 (
    echo Install Git for Windows or place ao-bin-dumps next to this script.
    exit /b 1
)
git clone --depth 1 https://github.com/ao-data/ao-bin-dumps.git ao-bin-dumps
if errorlevel 1 exit /b 1
:run
if "%~1"=="--demo" (
    py -3 server.py --demo --recorded
) else (
    py -3 server.py --sniffer "%SNIFFER%" --recorded
)
exit /b %errorlevel%
