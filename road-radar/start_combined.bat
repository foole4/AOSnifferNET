@echo off
setlocal
set "ROAD_RADAR_COMBINED=1"
call "%~dp0start.bat" %*
exit /b %errorlevel%
