@echo off
REM Stop the desktop widget host (wallpaper-layer card).
taskkill /F /IM widget-host.exe >nul 2>&1
exit /b 0
