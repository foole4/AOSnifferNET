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
set "TEST_ARGS="
if defined ROAD_RADAR_TEST set "TEST_ARGS=--test-walk"
if defined ROAD_RADAR_TEST_HOLD set "TEST_ARGS=--test-walk --test-hold"
if defined ROAD_RADAR_TEST_MANUAL set "TEST_ARGS=--test-manual --no-browser"
if defined ROAD_RADAR_COMBINED set "TEST_ARGS=--test-combined"
set "OVERLAY_ARGS="
if defined ROAD_RADAR_OVERLAY set "OVERLAY_ARGS=--overlay %ROAD_RADAR_OVERLAY%"
if "%~1"=="--demo" (
    py -3 server.py --demo %OVERLAY_ARGS% %TEST_ARGS%
) else (
    py -3 server.py --sniffer "%SNIFFER%" %OVERLAY_ARGS% %TEST_ARGS%
)
exit /b %errorlevel%
