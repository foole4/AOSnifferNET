@echo off
setlocal
cd /d "%~dp0.." || exit /b 1

where msbuild.exe >nul 2>&1
if not errorlevel 1 (
    set "MSBUILD=msbuild.exe"
    goto build
)

set "VSWHERE=%ProgramFiles(x86)%\Microsoft Visual Studio\Installer\vswhere.exe"
if not exist "%VSWHERE%" goto missing
for /f "usebackq delims=" %%I in (`"%VSWHERE%" -latest -products * -requires Microsoft.Component.MSBuild -find MSBuild\Current\Bin\MSBuild.exe`) do set "MSBUILD=%%I"
if not defined MSBUILD goto missing

:build
"%MSBUILD%" "AOSnifferNET.sln" -restore -p:RestorePackagesConfig=true -p:Configuration=Release "-p:Platform=Any CPU" -p:LangVersion=7.3
if errorlevel 1 exit /b 1

set "SNIFFER=%CD%\AOSnifferNET\bin\Release\AOSnifferNET.exe"
if not exist "%SNIFFER%" (
    echo Build output not found: "%SNIFFER%"
    exit /b 1
)
echo Built "%SNIFFER%"
echo Run road-radar\start_recorded.bat to launch the sniffer and read its output.
exit /b 0

:missing
echo MSBuild was not found. Install Visual Studio or Build Tools with MSBuild
echo and the .NET Framework 4.8 Developer Pack.
exit /b 1
