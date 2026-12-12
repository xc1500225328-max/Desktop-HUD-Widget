param(
  [string]$Root = "E:\AI\桌面仪表"
)
$ErrorActionPreference = 'Stop'
$dir = Join-Path $Root "avatars"

# 只取与本机 Agent id 精确同名的角色（用户指定：不做张冠李戴的替补映射）
$map = @(
  @{ id = 'claude';    url = 'https://img.xn--pssy23gqgbz2d718b.com/assets/portraits/claude.webp' },
  @{ id = 'codex';     url = 'https://img.xn--pssy23gqgbz2d718b.com/assets/portraits/codex/2b79fefd1461054586390dd2.webp' },
  @{ id = 'deepseek';  url = 'https://img.xn--pssy23gqgbz2d718b.com/assets/portraits/deepseek.webp' },
  @{ id = 'doubao';    url = 'https://img.xn--pssy23gqgbz2d718b.com/assets/portraits/doubao.webp' },
  @{ id = 'kimi';      url = 'https://img.xn--pssy23gqgbz2d718b.com/assets/portraits/kimi.webp' },
  @{ id = 'qwen';      url = 'https://img.xn--pssy23gqgbz2d718b.com/assets/portraits/qwen.webp' },
  @{ id = 'zcode';     url = 'https://img.xn--pssy23gqgbz2d718b.com/assets/portraits/zcode.webp' },
  @{ id = 'opencode';  url = 'https://img.xn--pssy23gqgbz2d718b.com/assets/portraits/opencode.webp' },
  @{ id = 'workbuddy'; url = 'https://img.xn--pssy23gqgbz2d718b.com/assets/portraits/workbuddy/9a5e1bacc86fba330628496b.webp' }
)

$ok = 0
foreach ($m in $map) {
  $out = Join-Path $dir ("portrait_" + $m.id + ".webp")
  try {
    Invoke-WebRequest -Uri $m.url -OutFile $out -UseBasicParsing -TimeoutSec 45
    $sz = (Get-Item $out).Length
    Write-Output ("OK   {0,-11} {1,9} bytes -> {2}" -f $m.id, $sz, (Split-Path $out -Leaf))
    $ok++
  } catch {
    Write-Output ("FAIL {0,-11} {1}" -f $m.id, $_.Exception.Message)
  }
}
Write-Output ""
Write-Output ("完成 {0} / {1}" -f $ok, $map.Count)
