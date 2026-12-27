@echo off
setlocal
cd /d "%~dp0"

if not exist "resources\ctrtool.exe" (
  echo [ERROR] Missing resources\ctrtool.exe
  echo Copy the Windows x64 ctrtool.exe into the resources folder first.
  pause
  exit /b 1
)

py -3 -m pip install -r requirements-build.txt
if errorlevel 1 goto :error

py -3 -m PyInstaller --noconfirm --clean IslandDays3DSRepacker.spec
if errorlevel 1 goto :error

echo.
echo Build complete: dist\IslandDays3DSRepacker.exe
pause
exit /b 0

:error
echo.
echo Build failed.
pause
exit /b 1
