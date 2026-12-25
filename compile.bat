@echo off
setlocal enabledelayedexpansion
cd /d "%~dp0"
set "CSC=C:\Windows\Microsoft.NET\Framework64\v4.0.30319\csc.exe"

if not exist "!CSC!" (
  echo .NET Framework 4.x csc.exe not found
  pause
  exit /b 1
)

echo Compiling widget-host.exe...
"!CSC!" /nologo /optimize+ /target:winexe /platform:x64 /win32icon:icons\app.ico /win32manifest:widget-host.manifest /out:widget-host.exe /r:System.dll /r:System.Drawing.dll /r:System.Windows.Forms.dll /r:System.Web.Extensions.dll /r:System.Management.dll widget-host.cs

if errorlevel 1 (
  echo Build failed. If widget-host.exe is running, close it first.
  pause
  exit /b 1
)

rem Prevent Low Mandatory Level inheritance on build output
icacls widget-host.exe /setintegritylevel Medium >nul 2>nul

echo Build succeeded!
exit /b 0
