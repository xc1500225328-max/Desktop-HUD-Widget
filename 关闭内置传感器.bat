@echo off
powershell -NoProfile -ExecutionPolicy Bypass -File "%~dp0sensors\remove-sensor-task.ps1"
exit /b %errorlevel%
