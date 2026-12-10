param(
    [switch]$Silent
)

$ErrorActionPreference = 'SilentlyContinue'
$identity = [Security.Principal.WindowsIdentity]::GetCurrent()
$principal = New-Object Security.Principal.WindowsPrincipal($identity)
if (-not $principal.IsInRole([Security.Principal.WindowsBuiltInRole]::Administrator)) {
    $argList = @('-NoProfile', '-ExecutionPolicy', 'Bypass', '-File', ('"' + $MyInvocation.MyCommand.Path + '"'))
    if ($Silent) { $argList += '-Silent' }
    Start-Process -FilePath 'powershell.exe' -Verb RunAs -ArgumentList $argList
    exit 0
}

Unregister-ScheduledTask -TaskName 'DesktopDashboardSensor' -Confirm:$false -ErrorAction SilentlyContinue
Stop-Process -Name 'sensor-probe' -Force -ErrorAction SilentlyContinue
if (-not $Silent) {
    Write-Host '已关闭并移除内置传感器后台服务。'
    Start-Sleep -Seconds 2
}
exit 0
