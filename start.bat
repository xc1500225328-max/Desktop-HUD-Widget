@echo off
cd /d "%~dp0"

rem 依次检查能成功 import psutil 的 Python 环境（避免选到缺 psutil 或缺 3.12 的解释器）
set "PY="
py -3.12 -c "import psutil" >nul 2>nul && set "PY=py -3.12"
if not defined PY (
  py -3 -c "import psutil" >nul 2>nul && set "PY=py -3"
)
if not defined PY (
  python -c "import psutil" >nul 2>nul && set "PY=python"
)
if not defined PY (
  echo Python with psutil not found. Install Python 3.12, then run: py -3.12 -m pip install psutil
  pause
  exit /b 1
)

echo Starting desktop dashboard (%PY%)...
start "Desktop Dashboard" /min %PY% "%~dp0server.py"
exit /b 0
