@echo off
powershell -NoProfile -ExecutionPolicy Bypass -File "%~dp0sensors\install-sensor-task.ps1"
exit /b %errorlevel%
