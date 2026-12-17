@echo off
setlocal
set "SCRIPT_DIR=%~dp0"
for %%I in ("%SCRIPT_DIR%..") do set "KIT_ROOT=%%~fI"
set "APP=%KIT_ROOT%\runtime\gui\nexus-host-app\nexus-host-app.exe"
if not exist "%APP%" (
  echo NEXUS LAB Host runtime is missing: "%APP%"
  pause
  exit /b 1
)
start "" "%APP%" %*
endlocal
