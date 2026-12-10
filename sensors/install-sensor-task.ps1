param(
    [switch]$Silent
)

$ErrorActionPreference = 'Stop'
$scriptDir = Split-Path -Parent $MyInvocation.MyCommand.Path
$exe = Join-Path $scriptDir 'sensor-probe.exe'
$statusFile = Join-Path $scriptDir 'install-status.txt'

function Write-Status([string]$msg) {
    try {
        [System.IO.File]::WriteAllText($statusFile, ((Get-Date -Format 'yyyy-MM-dd HH:mm:ss ') + $msg), [System.Text.Encoding]::UTF8)
    } catch {}
    if (-not $Silent) { Write-Host $msg }
}

$identity = [Security.Principal.WindowsIdentity]::GetCurrent()
$principal = New-Object Security.Principal.WindowsPrincipal($identity)
$isAdmin = $principal.IsInRole([Security.Principal.WindowsBuiltInRole]::Administrator)

if (-not $isAdmin) {
    $argList = @('-NoProfile', '-ExecutionPolicy', 'Bypass')
    if ($Silent) { $argList += @('-WindowStyle', 'Hidden') }
    $argList += @('-File', ('"' + $MyInvocation.MyCommand.Path + '"'))
    if ($Silent) { $argList += '-Silent' }
    try {
        Start-Process -FilePath 'powershell.exe' -Verb RunAs -ArgumentList $argList
    } catch {
        Write-Status ("UAC 授权被取消或失败: " + $_.Exception.Message)
        if (-not $Silent) { Start-Sleep -Seconds 3 }
        exit 1
    }
    exit 0
}

if (-not (Test-Path $exe)) {
    Write-Status ("未找到传感器采集器: " + $exe)
    if (-not $Silent) { Read-Host '按回车退出' }
    exit 1
}

try {
    Stop-Process -Name 'sensor-probe' -Force -ErrorAction SilentlyContinue
    Start-Sleep -Milliseconds 300

    $userName = $identity.Name
    $action = New-ScheduledTaskAction -Execute $exe -Argument '--serve 8766 --interval 2000' -WorkingDirectory $scriptDir
    $trigger = New-ScheduledTaskTrigger -AtLogOn
    $taskPrincipal = New-ScheduledTaskPrincipal -UserId $userName -LogonType Interactive -RunLevel Highest
    $settings = New-ScheduledTaskSettingsSet `
        -AllowStartIfOnBatteries `
        -DontStopIfGoingOnBatteries `
        -ExecutionTimeLimit (New-TimeSpan -Days 0) `
        -RestartCount 3 `
        -RestartInterval (New-TimeSpan -Minutes 1)

    Register-ScheduledTask -TaskName 'DesktopDashboardSensor' -Action $action -Trigger $trigger -Principal $taskPrincipal -Settings $settings -Force | Out-Null
    try {
        Start-ScheduledTask -TaskName 'DesktopDashboardSensor'
    } catch {}

    function Test-Probe {
        try {
            $resp = Invoke-WebRequest -UseBasicParsing -TimeoutSec 2 -Uri 'http://127.0.0.1:8766/sensors.json'
            return ($resp.Content | ConvertFrom-Json)
        } catch {
            return $null
        }
    }

    $data = $null
    for ($i = 0; $i -lt 8; $i++) {
        Start-Sleep -Milliseconds 500
        $data = Test-Probe
        if ($data -ne $null) { break }
    }

    if ($data -eq $null) {
        Start-Process -FilePath $exe -ArgumentList '--serve 8766 --interval 2000' -WorkingDirectory $scriptDir -WindowStyle Hidden
        for ($i = 0; $i -lt 10; $i++) {
            Start-Sleep -Milliseconds 500
            $data = Test-Probe
            if ($data -ne $null) { break }
        }
    }

    if ($data -ne $null) {
        $tCount = @($data.temps).Count
        $fCount = @($data.fans).Count
        $pCount = @($data.power).Count
        Write-Status ("OK: 内置传感器已启动 (127.0.0.1:8766)，已检测到 温度=$tCount 项 / 风扇=$fCount 项 / 功耗=$pCount 项。")
        if (-not $Silent) { Start-Sleep -Seconds 3 }
        exit 0
    } else {
        Write-Status "WARN: 计划任务已注册，但 127.0.0.1:8766 暂未响应，请查看 sensors\sensor-probe.log"
        if (-not $Silent) { Read-Host '按回车退出' }
        exit 2
    }
} catch {
    Write-Status ("ERROR: " + $_.Exception.Message)
    if (-not $Silent) { Read-Host '按回车退出' }
    exit 1
}
