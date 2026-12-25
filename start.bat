@echo off
setlocal DisableDelayedExpansion
cd /d "%~dp0"

rem Probe psutil with console Python so cmd receives the exit status.
rem Prefer pythonw.exe: some third-party cleanup code kills every process named python.
py -3.12 -c "import psutil" >nul 2>nul
if not errorlevel 1 (
  set "PYARGS=-3.12"
  goto :launcher
)
py -3 -c "import psutil" >nul 2>nul
if not errorlevel 1 (
  set "PYARGS=-3"
  goto :launcher
)
python -c "import psutil" >nul 2>nul
if errorlevel 1 goto :missing
set "PY=python"
set "PYARGS="
goto :windowed_sibling

:launcher
rem Prefer the windowed launcher to avoid third-party python.exe cleanup.
where /q pyw.exe
if not errorlevel 1 (
  set "PY=pyw.exe"
  goto :launch
)
set "PY=py"

:windowed_sibling
rem Use pythonw.exe next to the interpreter that passed the psutil check.
set "PYW="
for /f "delims=" %%P in ('%PY% %PYARGS% -c "import sys; print(sys.executable)" 2^>nul') do if exist "%%~dpPpythonw.exe" set "PYW=%%~dpPpythonw.exe"
if defined PYW (
  set "PY=%PYW%"
  set "PYARGS="
)

:launch
echo Starting desktop dashboard with "%PY%" %PYARGS%...
start "Desktop Dashboard" /min "%PY%" %PYARGS% "%~dp0server.py"
exit /b %errorlevel%

:missing
echo Python with psutil not found. Install Python 3.12, then run: py -3.12 -m pip install psutil
pause
exit /b 1
