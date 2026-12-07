@echo off
setlocal
set "ROAD_RADAR_OVERLAY=route"
call "%~dp0start.bat" %*
exit /b %errorlevel%
