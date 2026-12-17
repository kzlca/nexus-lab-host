@echo off
setlocal
set "SCRIPT_DIR=%~dp0"
for %%I in ("%SCRIPT_DIR%..") do set "KIT_ROOT=%%~fI"
set "APP_SOURCE=%KIT_ROOT%\runtime\gui\nexus-host-app\nexus-host-app.exe"
set "ENGINE_SOURCE=%KIT_ROOT%\runtime\engine\nexus-host-runtime\nexus-host-runtime.exe"
if not exist "%APP_SOURCE%" (
  echo This is not a complete standalone Windows Host App package.
  echo Build the Windows runtime first, then rebuild the Host App ZIP.
  pause
  exit /b 1
)
if not exist "%ENGINE_SOURCE%" (
  echo The NEXUS LAB service runtime is missing: "%ENGINE_SOURCE%"
  pause
  exit /b 1
)
set "TARGET=%LOCALAPPDATA%\Programs\NEXUS LAB Host"
if not exist "%TARGET%" mkdir "%TARGET%"
robocopy "%KIT_ROOT%" "%TARGET%" /E /XD .git .venv
if errorlevel 8 (
  echo Could not copy NEXUS LAB Host files.
  pause
  exit /b 1
)
powershell -NoProfile -ExecutionPolicy Bypass -File "%TARGET%\scripts\install_nexus_host_windows.ps1" -InstallRoot "%TARGET%"
if errorlevel 1 (
  echo Files installed, but could not create the Start Menu shortcut.
  pause
  exit /b 1
)
echo Installed standalone NEXUS LAB Host. Find it in the Windows Start Menu.
endlocal
pause
