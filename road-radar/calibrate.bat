@echo off
setlocal
set "ROAD_RADAR_OVERLAY=calibrate"
call "%~dp0start.bat" %*
exit /b %errorlevel%
