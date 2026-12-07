@echo off
setlocal
set "ROAD_RADAR_TEST=1"
call "%~dp0start.bat" %*
exit /b %errorlevel%
