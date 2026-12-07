@echo off
setlocal
set "ROAD_RADAR_TEST_HOLD=1"
call "%~dp0start.bat" %*
exit /b %errorlevel%
