#!/usr/bin/env pwsh
<#
 桌面仪表 · 性能采样工具（零依赖，PowerShell 5.1+ / pwsh 7+ 均可）

 用途：对 server.py 与 WebView2（widget-host 渲染层）做固定时长稳态采样，
       输出「占单核百分比」与常驻内存，用于改造前后对比。

 用法：
   pwsh -NoProfile -File tools/perf-sample.ps1
   pwsh -NoProfile -File tools/perf-sample.ps1 -Seconds 60 -Label after -ReportDir .perf-reports
   pwsh -NoProfile -File tools/perf-sample.ps1 -ListOnly        # 只列出将采样的进程

 输出：控制台表格 + <ReportDir>/<Label>.md

 说明：
   - 「占单核百分比」= 采样窗口内该进程 CPU 时间增量 / 窗口时长 * 100。
     24 逻辑核机器上，100% 表示吃满一个整核，占整机约 4%。
   - WebView2 按 parent 关系归属到具体的宿主进程，避免把浏览器/其它
     WebView 应用的进程混算进来。
   - server 与 widget-host 通过「可执行文件路径包含目标目录」来识别，
     路径取不到（权限不足）时退回按进程名匹配。
#>

[CmdletBinding()]
param(
    [int]$Seconds = 60,
    [string]$Label = 'sample',
    [string]$ReportDir = '.perf-reports',
    [string]$Root = '',
    [switch]$ListOnly
)

$ErrorActionPreference = 'Stop'

if (-not $Root) {
    # 默认取本脚本所在目录的上一级，即项目根目录
    $Root = Split-Path (Split-Path $PSCommandPath -Parent) -Parent
}
$Root = (Resolve-Path $Root).Path

function Get-CpuTimes {
    param([int[]]$Ids)
    $map = @{}
    foreach ($id in $Ids) {
        $p = Get-Process -Id $id -ErrorAction SilentlyContinue
        if ($p) { $map[$id] = [double]$p.TotalProcessorTime.TotalSeconds }
    }
    return $map
}

function Get-WsMb {
    param([int]$Id)
    $p = Get-Process -Id $Id -ErrorAction SilentlyContinue
    if ($p) { return [math]::Round($p.WorkingSet64 / 1MB, 1) }
    return 0
}

# ---------- 1. 发现目标进程 ----------
Write-Host "项目根目录 : $Root"

$serverProcs = @()
$hostProcs = @()

# 采集服务：exe 可能是项目内的 server.exe，也可能是系统 Python 解释器跑 server.py，
# 所以 exe 路径与命令行都要看。
$pyProcs = Get-CimInstance Win32_Process -Filter "Name='python.exe' OR Name='pythonw.exe' OR Name='server.exe'" -ErrorAction SilentlyContinue
foreach ($p in $pyProcs) {
    $exe = ""
    $cmd = ""
    if ($p.ExecutablePath) { $exe = $p.ExecutablePath }
    if ($p.CommandLine) { $cmd = $p.CommandLine }
    $inRootExe = $exe -and $exe.StartsWith($Root, [StringComparison]::OrdinalIgnoreCase)
    $inRootCmd = $cmd -and $cmd.IndexOf($Root, [StringComparison]::OrdinalIgnoreCase) -ge 0
    if (-not ($inRootExe -or $inRootCmd)) { continue }
    # 只认采集服务本体，排除 mcp_bridge / 其它辅助脚本
    if ($exe -match 'server\.exe$' -or $cmd -match 'server\.py') {
        $serverProcs += [pscustomobject]@{ Id = [int]$p.ProcessId; Name = $p.Name }
    }
}
$serverProcs = $serverProcs | Sort-Object Id -Unique

foreach ($p in Get-Process -Name 'widget-host' -ErrorAction SilentlyContinue) {
    $path = try { $p.Path } catch { '' }
    $hit = $false
    if ($path -and $path.StartsWith($Root, [StringComparison]::OrdinalIgnoreCase)) { $hit = $true }
    if (-not $hit -and $p.MainWindowTitle) {
        # 取不到路径时（权限不足）退回按主窗口标题识别
        if ($p.MainWindowTitle -match '桌面仪表|Desktop ?HUD') { $hit = $true }
    }
    if ($hit) { $hostProcs += $p }
}

# WebView2：只有 browser 进程的 parent 是宿主，gpu/renderer/utility 的 parent 是 browser，
# 所以要沿 parent 链递归收集整个渲染树。
$wv2 = @()
if ($hostProcs.Count -gt 0) {
    $allWv2 = Get-CimInstance Win32_Process -Filter "Name='msedgewebview2.exe'" -ErrorAction SilentlyContinue
    $roots = @($hostProcs | ForEach-Object { $_.Id })
    $collected = New-Object 'System.Collections.Generic.HashSet[int]'
    $frontier = $roots
    while ($frontier.Count -gt 0) {
        $next = @()
        foreach ($w in $allWv2) {
            $pid2 = [int]$w.ProcessId
            if ($collected.Contains($pid2)) { continue }
            if ($frontier -contains [int]$w.ParentProcessId) {
                [void]$collected.Add($pid2)
                $next += $pid2
            }
        }
        $frontier = $next
    }
    $wv2 = $allWv2 | Where-Object { $collected.Contains([int]$_.ProcessId) } | ForEach-Object {
        $type = 'browser'
        if ($_.CommandLine -match '--type=([a-z\-]+)') { $type = $matches[1] }
        [pscustomobject]@{
            Id   = [int]$_.ProcessId
            Type = $type
            Cmd  = $_.CommandLine
        }
    }
}

if ($serverProcs.Count -eq 0) {
    Write-Host "[警告] 未发现项目内的采集服务进程（server.py / server.exe）。" -ForegroundColor Yellow
    Write-Host "       服务可能未启动，或运行的是便携版解包目录（不在本项目目录下）。" -ForegroundColor Yellow
}
if ($hostProcs.Count -eq 0) {
    Write-Host "[警告] 未发现 widget-host 进程，WebView2 渲染层将无法采样。" -ForegroundColor Yellow
}

$targets = @()
foreach ($p in $serverProcs) { $targets += [pscustomobject]@{ Id = $p.Id; Group = 'server'; Label = $p.ProcessName } }
foreach ($p in $hostProcs)   { $targets += [pscustomobject]@{ Id = $p.Id; Group = 'host';   Label = 'widget-host' } }
foreach ($w in $wv2)         { $targets += [pscustomobject]@{ Id = $w.Id; Group = 'webview'; Label = "webview2:$($w.Type)" } }

if ($targets.Count -eq 0) {
    Write-Host "[错误] 没有任何可采样的目标进程。" -ForegroundColor Red
    exit 1
}

Write-Host ""
Write-Host "将采样的进程："
$targets | Sort-Object Group, Label | Format-Table Id, Group, Label -AutoSize

if ($ListOnly) { exit 0 }

# ---------- 2. 采样 ----------
$ids = $targets | ForEach-Object { $_.Id }
$t0 = Get-CpuTimes -Ids $ids
$ws0 = @{}
foreach ($t in $targets) { $ws0[$t.Id] = Get-WsMb -Id $t.Id }

$ncpu = (Get-CimInstance Win32_ComputerSystem).NumberOfLogicalProcessors
if (-not $ncpu) { $ncpu = [Environment]::ProcessorCount }

Write-Host ""
Write-Host ("开始采样 {0} 秒（逻辑核 {1} 个）…" -f $Seconds, $ncpu) -ForegroundColor Cyan
$stopwatch = [System.Diagnostics.Stopwatch]::StartNew()
$nextTick = 0
while ($stopwatch.Elapsed.TotalSeconds -lt $Seconds) {
    Start-Sleep -Milliseconds 500
    $elapsed = [int]$stopwatch.Elapsed.TotalSeconds
    if ($elapsed -ge $nextTick + 10) {
        $nextTick = $elapsed
        Write-Host ("  {0}/{1}s" -f $elapsed, $Seconds) -NoNewline
        Write-Host "`r" -NoNewline
    }
}
$wall = $stopwatch.Elapsed.TotalSeconds
Write-Host ("采样完成，实际窗口 {0:N1} 秒。        " -f $wall)

$t1 = Get-CpuTimes -Ids $ids

# ---------- 3. 汇总 ----------
$rows = @()
foreach ($t in $targets) {
    if (-not $t1.ContainsKey($t.Id) -or -not $t0.ContainsKey($t.Id)) { continue }
    $delta = $t1[$t.Id] - $t0[$t.Id]
    $pct = if ($wall -gt 0) { $delta / $wall * 100 } else { 0 }
    $rows += [pscustomobject]@{
        Id         = $t.Id
        Group      = $t.Group
        Label      = $t.Label
        DeltaSec   = [math]::Round($delta, 2)
        PctOf1Core = [math]::Round($pct, 1)
        WsMb       = (Get-WsMb -Id $t.Id)
    }
}

$rows = $rows | Sort-Object Group, Label

$sumByGroup = $rows | Group-Object Group | ForEach-Object {
    [pscustomobject]@{
        Group      = $_.Name
        Procs      = $_.Count
        PctOf1Core = [math]::Round((($_.Group | Measure-Object PctOf1Core -Sum).Sum), 1)
        WsMb       = [math]::Round((($_.Group | Measure-Object WsMb -Sum).Sum), 1)
    }
} | Sort-Object Group

$totalPct = [math]::Round((($rows | Measure-Object PctOf1Core -Sum).Sum), 1)
$totalWs  = [math]::Round((($rows | Measure-Object WsMb -Sum).Sum), 1)

Write-Host ""
Write-Host "=== 逐进程 ===" -ForegroundColor Cyan
$rows | Format-Table Id, Group, Label, DeltaSec, PctOf1Core, WsMb -AutoSize | Out-String | Write-Host

Write-Host "=== 按组汇总 ===" -ForegroundColor Cyan
$sumByGroup | Format-Table Group, Procs, PctOf1Core, WsMb -AutoSize | Out-String | Write-Host

Write-Host ("合计：{0}% 单核    {1} MB    （占整机 {2}%）" -f $totalPct, $totalWs, [math]::Round($totalPct / $ncpu, 2)) -ForegroundColor Green

# ---------- 4. 写报告 ----------
if (-not (Test-Path $ReportDir)) { New-Item -ItemType Directory -Path $ReportDir -Force | Out-Null }
$outFile = Join-Path $ReportDir "$Label.md"

$md = @()
$md += "# 性能采样 · $Label"
$md += ""
$md += "- 采样时间：$(Get-Date -Format 'yyyy-MM-dd HH:mm:ss')"
$md += "- 采样窗口：$([math]::Round($wall,1)) 秒"
$md += "- 逻辑核数：$ncpu"
$md += "- 项目目录：``$Root``"
$md += ""
$md += '## 逐进程'
$md += ''
$md += '| PID | 组 | 进程 | CPU 秒增量 | 占单核 % | 内存 MB |'
$md += '|---|---|---|---|---|---|'
foreach ($r in $rows) {
    $md += "| $($r.Id) | $($r.Group) | $($r.Label) | $($r.DeltaSec) | $($r.PctOf1Core) | $($r.WsMb) |"
}
$md += ''
$md += '## 按组汇总'
$md += ''
$md += '| 组 | 进程数 | 占单核 % | 内存 MB |'
$md += '|---|---|---|---|'
foreach ($g in $sumByGroup) {
    $md += "| $($g.Group) | $($g.Procs) | $($g.PctOf1Core) | $($g.WsMb) |"
}
$md += ''
$md += "**合计 $totalPct% 单核 / $totalWs MB，占整机 $([math]::Round($totalPct / $ncpu, 2))%**"
$md += ''
$md | Set-Content $outFile -Encoding utf8

Write-Host ""
Write-Host "报告已写入：$outFile" -ForegroundColor Green
