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
  echo Build failed.
  pause
  exit /b 1
)

rem 防止工作区继承了 Low Mandatory Level 导致编译产物以低完整性运行而无法写入 %LOCALAPPDATA%
icacls widget-host.exe /setintegritylevel Medium >nul 2>nul

echo Build succeeded!
exit /b 0
