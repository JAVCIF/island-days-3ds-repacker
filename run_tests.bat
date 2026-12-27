@echo off
setlocal
cd /d "%~dp0"
py -3 -m pip install -r requirements-dev.txt
if errorlevel 1 exit /b 1
py -3 -m pytest tests
pause
