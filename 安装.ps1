param([switch]$AutoStart, [string]$DesktopDir, [string]$ProgramsDir,
                  [string]$StartupDir, [string]$RegRoot)
$ErrorActionPreference = 'Stop'
$root = Split-Path -Parent $MyInvocation.MyCommand.Path
$ws = New-Object -ComObject WScript.Shell
$ver = '0.2.0'

# ---- 长路径检查（>200 字符直接拒绝并提示，避免 WinError 206）----
if ($root.Length -gt 200) {
  Write-Host ''
  Write-Host '【安装路径过长】' -ForegroundColor Red
  Write-Host "当前路径 $($root.Length) 字符：$root" -ForegroundColor Red
  Write-Host 'Windows 默认 260 字符路径上限会触发 WinError 206。' -ForegroundColor Yellow
  Write-Host '请把安装包解压到更短的目录（例如 D:\MemoryBase）后重新安装。' -ForegroundColor Yellow
  exit 2
}

# ---- WebView2 运行时检测（缺失只提示：不联网下载、不阻断非交互安装）----
$wvKeys = @(
  'HKLM:\SOFTWARE\WOW6432Node\Microsoft\EdgeUpdate\Clients\{F3017226-FE2A-4295-8BDF-00C3A9A7E4C5}',
  'HKLM:\SOFTWARE\Microsoft\EdgeUpdate\Clients\{F3017226-FE2A-4295-8BDF-00C3A9A7E4C5}',
  'HKCU:\Software\Microsoft\EdgeUpdate\Clients\{F3017226-FE2A-4295-8BDF-00C3A9A7E4C5}'
)
$wvVer = $null
foreach ($k in $wvKeys) {
  try { $pv = (Get-ItemProperty -Path $k -Name pv -ErrorAction Stop).pv } catch { $pv = $null }
  if ($pv -and $pv -ne '0.0.0.0') { $wvVer = $pv; break }
}
if (-not $wvVer -and ${env:ProgramFiles(x86)}) {
  $wvRoot = Join-Path ${env:ProgramFiles(x86)} 'Microsoft\EdgeWebView\Application'
  if (Test-Path $wvRoot) {
    $hit = Get-ChildItem $wvRoot -Directory -ErrorAction SilentlyContinue |
      Where-Object { Test-Path (Join-Path $_.FullName 'msedgewebview2.exe') } | Select-Object -First 1
    if ($hit) { $wvVer = $hit.Name }
  }
}
if ($wvVer) {
  Write-Host "WebView2 运行时：$wvVer"
} else {
  Write-Host ''
  Write-Host '============================================================' -ForegroundColor Yellow
  Write-Host ' 未检测到 WebView2 运行时' -ForegroundColor Yellow
  Write-Host ' 通感仍可正常使用，但界面会退回 Edge 窗口模式（带系统标题栏）。' -ForegroundColor Yellow
  Write-Host ' 安装 WebView2 后可获得无边框界面。本安装器不自动联网下载，' -ForegroundColor Yellow
  Write-Host ' 需要时请手动打开官方 Evergreen 下载页：' -ForegroundColor Yellow
  Write-Host ' https://go.microsoft.com/fwlink/p/?LinkId=2124703' -ForegroundColor Cyan
  Write-Host '============================================================' -ForegroundColor Yellow
  Write-Host ''
  $interactive = $true
  try { if ([Console]::IsInputRedirected) { $interactive = $false } } catch { $interactive = $false }
  if ($interactive) {
    $ans = Read-Host '仍要继续安装吗？(Y/n)'
    if ($ans -match '^(n|no)$') { Write-Host '已取消安装。'; exit 1 }
  } else {
    Write-Host '（非交互安装：仅警告，继续）'
  }
}

function New-Link($lnkPath, $target, $icon, $desc, $arguments) {
  $s = $ws.CreateShortcut($lnkPath)
  $s.TargetPath = $target
  if ($arguments) { $s.Arguments = $arguments }
  $s.WorkingDirectory = $root
  if ($icon) { $s.IconLocation = $icon }
  $s.Description = $desc
  $s.Save()
}

$icon = Join-Path $root 'desktop\tray.ico'
$exe = Join-Path $root '通感.exe'
$cmd = Join-Path $root '启动通感.cmd'
if (Test-Path $exe) { $launch = $exe; $launchArgs = '--open' }
else { $launch = $cmd; $launchArgs = '' }
$bg = Join-Path $root '后台常驻.cmd'

$desktop = if ($DesktopDir) { $DesktopDir } else { [Environment]::GetFolderPath('Desktop') }
$startup = if ($StartupDir) { $StartupDir } else { [Environment]::GetFolderPath('Startup') }
New-Link (Join-Path $desktop '通感.lnk') $launch $icon '通感 · 本地经验库' $launchArgs
$progDir = if ($ProgramsDir) { $ProgramsDir } else { [Environment]::GetFolderPath('Programs') }
$sm = Join-Path $progDir '通感'
New-Item -ItemType Directory -Force -Path $sm | Out-Null
New-Link (Join-Path $sm '通感.lnk') $launch $icon '通感 · 本地经验库' $launchArgs
# 升级兼容：清掉旧名「记忆基」的桌面 / 开始菜单 / 启动目录快捷方式。
# 只删 TargetPath 指向本安装的（用户自建的同名异指 lnk 保留）。
# 启动目录必须清：0.1.0 的「记忆基（后台常驻）.lnk」留着会与新版双自启、双托盘。
function Remove-OldLink($lnkPath) {
  if (-not (Test-Path $lnkPath)) { return }
  try {
    if ($ws.CreateShortcut($lnkPath).TargetPath.StartsWith($root, 'OrdinalIgnoreCase')) { Remove-Item $lnkPath -Force }
  } catch {}
}
Remove-OldLink (Join-Path $desktop '记忆基.lnk')
Remove-OldLink (Join-Path $startup '记忆基（后台常驻）.lnk')
$oldSm = Join-Path $progDir '记忆基'
if (Test-Path $oldSm) {
  Get-ChildItem $oldSm -Filter *.lnk | ForEach-Object { Remove-OldLink $_.FullName }
  if (-not (Get-ChildItem $oldSm -Force | Select-Object -First 1)) { Remove-Item $oldSm -Force }
}
if ($AutoStart) {
  if (Test-Path $exe) { New-Link (Join-Path $startup '通感（后台常驻）.lnk') $exe $icon '通感后台常驻' '' }
  else { New-Link (Join-Path $startup '通感（后台常驻）.lnk') $bg $icon '通感后台常驻' '' }
  Write-Host '已开启开机自启（登录后后台常驻）。'
}

# ---- 写入 HKCU 卸载登记项 ----
$regBase = if ($RegRoot) { $RegRoot } else { 'HKCU:\Software\Microsoft\Windows\CurrentVersion' }
$uninst = Join-Path $regBase 'Uninstall\MemoryBase'
New-Item -Path $uninst -Force | Out-Null
Set-ItemProperty -Path $uninst -Name DisplayName -Value '通感 · 本地经验库'
Set-ItemProperty -Path $uninst -Name DisplayVersion -Value $ver
Set-ItemProperty -Path $uninst -Name Publisher -Value '通感'
Set-ItemProperty -Path $uninst -Name InstallLocation -Value $root
Set-ItemProperty -Path $uninst -Name DisplayIcon -Value $icon
Set-ItemProperty -Path $uninst -Name UninstallString -Value ('powershell -NoProfile -ExecutionPolicy Bypass -File "' + (Join-Path $root '卸载.ps1') + '"')
Set-ItemProperty -Path $uninst -Name QuietUninstallString -Value ('powershell -NoProfile -ExecutionPolicy Bypass -File "' + (Join-Path $root '卸载.ps1') + '" -Quiet')
New-ItemProperty -Path $uninst -Name NoModify -Value 1 -PropertyType DWord -Force | Out-Null
New-ItemProperty -Path $uninst -Name NoRepair -Value 1 -PropertyType DWord -Force | Out-Null
Write-Host '已写入控制面板卸载登记项（HKCU\\...\\Uninstall\\MemoryBase）。'

# ---- 删除旧版 Run\MemoryBase（升级兼容：只删指向本安装的旧自启）----
$runKey = Join-Path $regBase 'Run'
$runVal = $null
try { $runVal = (Get-ItemProperty -Path $runKey -Name MemoryBase -ErrorAction Stop).MemoryBase } catch { $runVal = $null }
if ($runVal) {
  $runTarget = $runVal
  if ($runTarget -match '^\s*"([^"]+)"') { $runTarget = $matches[1] }
  else { $runTarget = ($runTarget -split '\s+')[0] }
  $runLeaf = ''
  try { $runLeaf = Split-Path -Leaf $runTarget } catch {}
  $runOurs = $false
  if ($runTarget -and $runTarget.StartsWith($root, 'OrdinalIgnoreCase')) { $runOurs = $true }
  if ($runLeaf -match '^(记忆基|通感)(\.exe|\.lnk)?$') { $runOurs = $true }
  if ($runOurs) {
    Remove-ItemProperty -Path $runKey -Name MemoryBase -Force -ErrorAction SilentlyContinue
    if (Get-ItemProperty -Path $runKey -Name MemoryBase -ErrorAction SilentlyContinue) {
      Write-Host 'Run\MemoryBase 删除失败'
    } else {
      Write-Host '已删除旧版开机自启 Run\MemoryBase'
    }
  } else {
    Write-Host "保留非本安装的 Run\MemoryBase：$runVal"
  }
}

Write-Host "安装完成：桌面 / 开始菜单已创建 '通感'。双击即可启动。"
