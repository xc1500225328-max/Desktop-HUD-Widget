# 桌面仪表 · 便携版单文件打包脚本
# ============================================================================
# 产出 dist/DesktopHUD-Portable.exe：一个 EXE 双击即用，内含 Python 运行时、
# 采集服务、WebView2 宿主、前端页面、图标与语音包。目标机无需安装 Python。
#
# 用法：
#   powershell -ExecutionPolicy Bypass -File tools\build-portable.ps1
#   powershell ... -SkipServerBuild     # 复用已有 .build\dist\server
#   powershell ... -SkipWidgetBuild     # 复用已有 widget-host.exe
#   powershell ... -Python "C:\...\python.exe"   # 指定解释器（CI 无 py 启动器时用）
# ============================================================================

[CmdletBinding()]
param(
    [switch]$SkipServerBuild,
    [switch]$SkipWidgetBuild,
    [switch]$KeepStage,
    [string]$Python = ''
)

$ErrorActionPreference = 'Stop'
Set-StrictMode -Version Latest

$Root    = Split-Path -Parent (Split-Path -Parent $MyInvocation.MyCommand.Path)
Set-Location $Root

$BuildDir = Join-Path $Root '.build'
$VenvPy   = Join-Path $BuildDir 'venv\Scripts\python.exe'
$DistDir  = Join-Path $Root 'dist'
$StageDir = Join-Path $BuildDir 'stage'
$WorkDir  = Join-Path $BuildDir 'portable'

# 部分环境变量会把 pip / 内网资源绕到不可用代理上，构建期一律禁用
foreach ($n in 'HTTP_PROXY','HTTPS_PROXY','http_proxy','https_proxy') {
    [Environment]::SetEnvironmentVariable($n, $null, 'Process')
}

function Step($msg) { Write-Host "`n=== $msg ===" -ForegroundColor Cyan }
function Fail($msg) { Write-Host "`n[失败] $msg" -ForegroundColor Red; exit 1 }

# 工作区若曾被沙箱工具贴过 Low Mandatory Level（低完整性继承），新生成的 EXE 会继承
# 低完整性标签，启动后会被 Windows MIC 降权到 Low Integrity，导致无法写入 %LOCALAPPDATA%
#（WebView2 报 hr=0x800700AA，便携启动器也写不进 %LOCALAPPDATA%\DesktopHUD）。
# 这里显式把产物完整性标签设为 Medium；若构建进程本身处于低完整性沙箱无法提权，则明确告警。
function Ensure-MediumIntegrity([string]$FilePath) {
    if (-not (Test-Path $FilePath)) { return }
    $prevEap = $ErrorActionPreference
    $ErrorActionPreference = 'Continue'
    try {
        & icacls $FilePath /setintegritylevel Medium 2>&1 | Out-Null
        $acl = (& icacls $FilePath 2>&1) -join "`n"
        if ($acl -match 'Low Mandatory Level') {
            Write-Host "  [警告] $FilePath 仍带有 Low Mandatory Level（当前终端可能处于低完整性沙箱），" -ForegroundColor Yellow
            Write-Host "         请在普通终端执行：icacls `"$FilePath`" /setintegritylevel Medium" -ForegroundColor Yellow
        }
    } catch {
        # 非 NTFS 或无 icacls 环境忽略
    } finally {
        $ErrorActionPreference = $prevEap
    }
}

# ---------------------------------------------------------------- 前置检查
Step '检查构建工具链'

$Csc = Join-Path $env:WINDIR 'Microsoft.NET\Framework64\v4.0.30319\csc.exe'
if (-not (Test-Path $Csc)) { Fail "未找到 .NET Framework 4.x 编译器：$Csc" }
Write-Host "csc : $Csc"

if (-not (Test-Path $VenvPy)) {
    # 解释器来源优先级：显式 -Python > py 启动器（本机） > PATH 里的 python
    # CI（windows-latest）没有 py launcher，必须能走通 -Python 或 python
    $basePy = $Python
    if ([string]::IsNullOrEmpty($basePy)) {
        $pyCmd = Get-Command py -ErrorAction SilentlyContinue
        if ($pyCmd) {
            Write-Host '构建用虚拟环境不存在，正在创建（py -3.12）...'
            & py -3.12 -m venv (Join-Path $BuildDir 'venv')
            if ($LASTEXITCODE -ne 0) { Fail '创建虚拟环境失败，请确认已安装 Python 3.12。' }
        } else {
            $basePy = (Get-Command python -ErrorAction SilentlyContinue).Source
            if ([string]::IsNullOrEmpty($basePy)) { Fail '未找到 Python。请安装 Python 3.12，或用 -Python 指定解释器路径。' }
        }
    }
    if (-not [string]::IsNullOrEmpty($basePy)) {
        Write-Host "构建用虚拟环境不存在，正在创建（$basePy）..."
        & $basePy -m venv (Join-Path $BuildDir 'venv')
        if ($LASTEXITCODE -ne 0) { Fail "创建虚拟环境失败：$basePy" }
    }
}
Write-Host "venv: $VenvPy"
Ensure-MediumIntegrity $VenvPy
Ensure-MediumIntegrity (Join-Path $BuildDir 'venv\Scripts\pythonw.exe')

# venv 可能刚建好（CI 场景）或缺少依赖，这里统一补齐，幂等
$needInstall = $false
try {
    & $VenvPy -c "import psutil, PyInstaller" 2>$null | Out-Null
    if ($LASTEXITCODE -ne 0) { $needInstall = $true }
} catch { $needInstall = $true }
if ($needInstall) {
    Step '安装构建依赖（psutil / pyinstaller）'
    # 国内环境走清华源明显更快；CI 上清华源同样可用，统一用镜像更稳
    $mirror = 'https://pypi.tuna.tsinghua.edu.cn/simple'
    & $VenvPy -m pip install --quiet --disable-pip-version-check --no-cache-dir `
        --timeout 60 --retries 3 -i $mirror psutil pyinstaller 2>&1 |
        Select-Object -Last 3 | ForEach-Object { Write-Host $_ }
    if ($LASTEXITCODE -ne 0) { Fail '安装构建依赖失败（psutil / pyinstaller）。' }
}

# ---------------------------------------------------------------- server.exe
if ($SkipServerBuild) {
    Step '跳过采集服务构建（-SkipServerBuild）'
    if (-not (Test-Path (Join-Path $BuildDir 'dist\server\server.exe'))) {
        Fail '未找到 .build\dist\server\server.exe，无法跳过。'
    }
} else {
    Step '构建采集服务 server.exe（PyInstaller 冻结）'
    # PyInstaller 的 INFO 日志走 stderr，在 ErrorActionPreference=Stop 下会被
    # 当成终止错误，所以子进程调用期间临时放宽，靠 $LASTEXITCODE 判成败。
    $prevEap = $ErrorActionPreference
    $ErrorActionPreference = 'Continue'
    try {
        & $VenvPy -m PyInstaller --noconfirm --clean --onedir --noconsole --name server `
            --distpath (Join-Path $BuildDir 'dist') `
            --workpath (Join-Path $BuildDir 'work') `
            --specpath (Join-Path $BuildDir 'spec') `
            --hidden-import psutil --hidden-import agent_bus --hidden-import mcp_manager --hidden-import orca_coop_observer `
            --exclude-module tkinter --exclude-module unittest --exclude-module pydoc `
            server.py 2>&1 | Select-Object -Last 3 | ForEach-Object { Write-Host $_ }
        $pyiExit = $LASTEXITCODE
    } finally {
        $ErrorActionPreference = $prevEap
    }
    if ($pyiExit -ne 0) { Fail "PyInstaller 构建失败（退出码 $pyiExit）。" }
}
$ServerDir = Join-Path $BuildDir 'dist\server'
if (-not (Test-Path (Join-Path $ServerDir 'server.exe'))) { Fail 'server.exe 未生成。' }
Ensure-MediumIntegrity (Join-Path $ServerDir 'server.exe')
Ensure-MediumIntegrity (Join-Path $Root 'sensors\sensor-probe.exe')

# ------------------------------------------------------------ widget-host.exe
if ($SkipWidgetBuild) {
    Step '跳过宿主构建（-SkipWidgetBuild）'
    if (-not (Test-Path (Join-Path $Root 'widget-host.exe'))) { Fail '未找到 widget-host.exe，无法跳过。' }
} else {
    Step '编译 WebView2 宿主 widget-host.exe'
    # 运行中的宿主会锁住输出文件。这里必须走宿主自己的优雅退出路径，
    # 不能用 CloseMainWindow（Host.OnClosed 会在 1.2 秒后重建窗口，等于重启）
    # 更不能用 Stop-Process -Force（WebView2 控制器来不及释放单例锁，
    # 2026-12-15 实测导致用户数据目录被锁死、仪表再也起不来）。
    $running = Get-Process -Name 'widget-host' -ErrorAction SilentlyContinue
    if ($running) {
        Write-Host '检测到 widget-host 正在运行，正在请求优雅退出...' -ForegroundColor Yellow
        $hostExeRunning = $running | Select-Object -First 1 -ExpandProperty Path
        $signaled = $false
        if ($hostExeRunning -and (Test-Path $hostExeRunning)) {
            # 用正在运行的那份 exe 发信号，版本不一致时也能命中同一个具名事件
            $p = Start-Process -FilePath $hostExeRunning -ArgumentList '--shutdown' -PassThru -Wait
            $signaled = ($p.ExitCode -eq 0)
            Write-Host "  --shutdown 退出码: $($p.ExitCode)"
        } else {
            Write-Host '  [警告] 取不到运行中宿主的路径，无法发信号' -ForegroundColor DarkYellow
        }

        # 轮询等待真正退出，绝不中途强杀
        $deadline = (Get-Date).AddSeconds(30)
        while ((Get-Date) -lt $deadline) {
            if (-not (Get-Process -Name 'widget-host' -ErrorAction SilentlyContinue)) { break }
            Start-Sleep -Milliseconds 500
        }
        $stillRunning = Get-Process -Name 'widget-host' -ErrorAction SilentlyContinue
        if ($stillRunning) {
            Write-Host "`n[中止] widget-host 未在 30 秒内退出：" -ForegroundColor Red
            $stillRunning | ForEach-Object { Write-Host ("  pid={0}  {1}" -f $_.Id, $_.Path) -ForegroundColor Red }
            Write-Host '请从系统托盘右键「✕ 退出」后重新构建。' -ForegroundColor Yellow
            Write-Host '（强制结束进程会损坏 WebView2 用户数据目录，故此处不做兜底强杀。）' -ForegroundColor Yellow
            exit 1
        }
        Write-Host '  宿主已干净退出，可以覆盖输出文件' -ForegroundColor Green
    }
    $outExe = Join-Path $Root 'widget-host.exe'
    $prevEap = $ErrorActionPreference
    $ErrorActionPreference = 'Continue'
    try {
        & $Csc /nologo /optimize+ /target:winexe /platform:x64 `
            "/win32icon:$(Join-Path $Root 'icons\app.ico')" `
            "/win32manifest:$(Join-Path $Root 'widget-host.manifest')" `
            "/out:$outExe" `
            /r:System.dll /r:System.Drawing.dll /r:System.Windows.Forms.dll `
            /r:System.Web.Extensions.dll /r:System.Management.dll `
            (Join-Path $Root 'widget-host.cs') 2>&1 | ForEach-Object { Write-Host $_ }
        $cscExit = $LASTEXITCODE
    } finally {
        $ErrorActionPreference = $prevEap
    }
    if ($cscExit -ne 0 -or -not (Test-Path $outExe)) {
        Fail 'widget-host.exe 编译失败（若正在运行请先退出托盘程序）。'
    }
    Ensure-MediumIntegrity $outExe
}

# ---------------------------------------------------------------- 组装目录
Step '组装便携运行目录'

if (Test-Path $StageDir) { Remove-Item $StageDir -Recurse -Force }
New-Item -ItemType Directory -Path $StageDir -Force | Out-Null

# 1) 冻结后的采集服务（含 Python 运行时），直接展开到根目录
Copy-Item (Join-Path $ServerDir '*') $StageDir -Recurse -Force

# 2) 宿主 + 前端 + 资源
$payloadFiles = @(
    'widget-host.exe', 'WebView2Loader.dll', 'widget-host.manifest',
    'widget.html', 'dashboard.html', 'portrait.html', 'mcp.html', 'settings.html',
    'config.json', 'README.md', 'LICENSE', 'THIRD-PARTY-NOTICES.md',
    'start.bat', 'stop.bat'
)
foreach ($f in $payloadFiles) {
    $src = Join-Path $Root $f
    if (Test-Path $src) { Copy-Item $src $StageDir -Force }
    else { Write-Host "  [跳过] 缺少 $f" -ForegroundColor DarkYellow }
}

foreach ($d in 'icons','avatars','sounds','sensors') {
    $src = Join-Path $Root $d
    if (Test-Path $src) { Copy-Item $src $StageDir -Recurse -Force }
}

# 3) 便携版不应包含运行期本机数据
foreach ($junk in 'widget-host.json','portrait_data.json','messages-journal.json',
                  'server.log','server.log.1','server.pid','server.port','widget-host.log') {
    $p = Join-Path $StageDir $junk
    if (Test-Path $p) { Remove-Item $p -Force }
}

$stageFiles = Get-ChildItem $StageDir -Recurse -File
$stageSize = ($stageFiles | Measure-Object Length -Sum).Sum
Write-Host ("打包内容：{0} 个文件，{1:N1} MB" -f $stageFiles.Count, ($stageSize / 1MB))

# ---------------------------------------------------------------- 压缩载荷
Step '压缩载荷'

if (Test-Path $WorkDir) { Remove-Item $WorkDir -Recurse -Force }
New-Item -ItemType Directory -Path $WorkDir -Force | Out-Null
$zipPath = Join-Path $WorkDir 'payload.zip'

Add-Type -AssemblyName System.IO.Compression.FileSystem
[System.IO.Compression.ZipFile]::CreateFromDirectory(
    $StageDir, $zipPath,
    [System.IO.Compression.CompressionLevel]::Optimal,
    $false)
$zipSize = (Get-Item $zipPath).Length
Write-Host ("载荷压缩后：{0:N1} MB（压缩率 {1:N0}%）" -f ($zipSize / 1MB), (100 * (1 - $zipSize / $stageSize)))

# -------------------------------------------------------------- 编译启动器
Step '编译便携版启动器'

$StubExe = Join-Path $WorkDir 'stub.exe'
$prevEap = $ErrorActionPreference
$ErrorActionPreference = 'Continue'
try {
    & $Csc /nologo /optimize+ /target:winexe /platform:x64 `
        "/win32icon:$(Join-Path $Root 'icons\app.ico')" `
        "/out:$StubExe" `
        /r:System.dll /r:System.Windows.Forms.dll `
        /r:System.IO.Compression.dll /r:System.IO.Compression.FileSystem.dll `
        (Join-Path $Root 'tools\portable-launcher.cs') 2>&1 | ForEach-Object { Write-Host $_ }
    $stubExit = $LASTEXITCODE
} finally {
    $ErrorActionPreference = $prevEap
}
if ($stubExit -ne 0 -or -not (Test-Path $StubExe)) { Fail '启动器编译失败。' }

# ------------------------------------------------- 拼接：stub + zip + 尾标
Step '生成单文件 DesktopHUD-Portable.exe'

if (-not (Test-Path $DistDir)) { New-Item -ItemType Directory -Path $DistDir -Force | Out-Null }
$OutExe = Join-Path $DistDir 'DesktopHUD-Portable.exe'
if (Test-Path $OutExe) { Remove-Item $OutExe -Force }

$out = [System.IO.File]::Create($OutExe)
try {
    $stubBytes = [System.IO.File]::ReadAllBytes($StubExe)
    $out.Write($stubBytes, 0, $stubBytes.Length)

    $zipStream = [System.IO.File]::OpenRead($zipPath)
    try {
        $buf = New-Object byte[] (128 * 1024)
        $written = 0L
        while (($read = $zipStream.Read($buf, 0, $buf.Length)) -gt 0) {
            $out.Write($buf, 0, $read)
            $written += $read
        }
    } finally { $zipStream.Dispose() }

    $magic = [System.Text.Encoding]::ASCII.GetBytes('DDSFX001')
    $lenBytes = [BitConverter]::GetBytes([Int64]$written)
    $out.Write($magic, 0, $magic.Length)
    $out.Write($lenBytes, 0, $lenBytes.Length)
} finally { $out.Dispose() }

Ensure-MediumIntegrity $OutExe

if (-not $KeepStage) {
    Remove-Item $StageDir -Recurse -Force -ErrorAction SilentlyContinue
}

$finalSize = (Get-Item $OutExe).Length
Write-Host ''
Write-Host ('产物：{0}' -f $OutExe) -ForegroundColor Green
Write-Host ('体积：{0:N1} MB' -f ($finalSize / 1MB)) -ForegroundColor Green
Write-Host ''
Write-Host '目标机要求：Windows 10 1809+ / Windows 11，需 WebView2 Runtime（Win11 已内置）。' -ForegroundColor Gray
Write-Host '首次运行解压到：%LOCALAPPDATA%\DesktopHUD\app' -ForegroundColor Gray
