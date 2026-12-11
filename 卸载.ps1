param([switch]$PurgeData, [switch]$Quiet, [string]$InstallRoot, [string]$DesktopDir,
          [string]$StartupDir, [string]$ProgramsDir, [string]$LocalAppData, [string]$RegRoot)
$ErrorActionPreference = 'SilentlyContinue'
$root = if ($InstallRoot) { $InstallRoot } else { Split-Path -Parent $MyInvocation.MyCommand.Path }
$ws = New-Object -ComObject WScript.Shell
$regBase = if ($RegRoot) { $RegRoot } else { 'HKCU:\Software\Microsoft\Windows\CurrentVersion' }
if (-not $LocalAppData) { $LocalAppData = $env:LOCALAPPDATA }
function Say($m) { if (-not $Quiet) { Write-Host $m } }

# 1) 结束本安装目录下的进程（服务 / 窗口 / 托盘），只匹配本目录命令行
$esc = [Regex]::Escape($root)
$killed = 0
Get-CimInstance Win32_Process | Where-Object {
  $_.CommandLine -and $_.CommandLine -match $esc -and $_.Name -match '^(python|pythonw|记忆基|通感)'
} | ForEach-Object {
  try { Stop-Process -Id $_.ProcessId -Force -ErrorAction Stop; $killed++ }
  catch { Say "结束进程失败：$($_.ProcessId)" }
}
Say "已结束本安装相关进程：$killed 个"
# 等端口释放
Start-Sleep -Milliseconds 800

# 2) 只删除 TargetPath 位于本安装目录内的快捷方式
function Remove-OurLink($lnkPath) {
  if (-not (Test-Path $lnkPath)) { return }
  $t = ''
  try { $t = $ws.CreateShortcut($lnkPath).TargetPath } catch { $t = '' }
  if ($t -and $t.StartsWith($root, 'OrdinalIgnoreCase')) {
    Remove-Item $lnkPath -Force
    Say "已删除本安装快捷方式：$lnkPath"
  } else {
    Say "保留非本安装快捷方式：$lnkPath -> $t"
  }
}
$desktop = if ($DesktopDir) { $DesktopDir } else { [Environment]::GetFolderPath('Desktop') }
$startup = if ($StartupDir) { $StartupDir } else { [Environment]::GetFolderPath('Startup') }
$smDir = if ($ProgramsDir) { Join-Path $ProgramsDir '通感' } else { Join-Path ([Environment]::GetFolderPath('Programs')) '通感' }
Remove-OurLink (Join-Path $desktop '通感.lnk')
Remove-OurLink (Join-Path $startup '通感（后台常驻）.lnk')
# 旧名残留（升级兼容：删掉上一版「记忆基」快捷方式）
Remove-OurLink (Join-Path $desktop '记忆基.lnk')
Remove-OurLink (Join-Path $startup '记忆基（后台常驻）.lnk')
$oldSmDir = if ($ProgramsDir) { Join-Path $ProgramsDir '记忆基' } else { Join-Path ([Environment]::GetFolderPath('Programs')) '记忆基' }
if (Test-Path $oldSmDir) {
  Get-ChildItem $oldSmDir -Filter *.lnk | ForEach-Object { Remove-OurLink $_.FullName }
  if (-not (Get-ChildItem $oldSmDir -Force | Select-Object -First 1)) { Remove-Item $oldSmDir -Force }
}
if (Test-Path $smDir) {
  Get-ChildItem $smDir -Filter *.lnk | ForEach-Object { Remove-OurLink $_.FullName }
  if (-not (Get-ChildItem $smDir -Force | Select-Object -First 1)) { Remove-Item $smDir -Force }
}

# 3) 删除 HKCU Run 自启项并按实际结果输出
$runKey = Join-Path $regBase 'Run'
$runVal = $null
try { $runVal = (Get-ItemProperty -Path $runKey -Name MemoryBase -ErrorAction Stop).MemoryBase } catch { $runVal = $null }
if ($runVal) {
  Remove-ItemProperty -Path $runKey -Name MemoryBase -Force
  if (Get-ItemProperty -Path $runKey -Name MemoryBase -ErrorAction SilentlyContinue) { Say 'Run\\MemoryBase 删除失败' }
  else { Say '已删除开机自启 Run\\MemoryBase' }
} else {
  Say '未发现 Run\\MemoryBase（无需删除）'
}

# 4) 清理 WebView2 缓存（走 -LocalAppData 形参，未传则回落 env:LOCALAPPDATA；不含用户数据）
$wv = Join-Path $LocalAppData 'MemoryBase\webview'
if (Test-Path $wv) { Remove-Item $wv -Recurse -Force; Say "已清理 WebView2 缓存：$wv" } else { Say '无 WebView2 缓存' }
$wvParent = Join-Path $LocalAppData 'MemoryBase'
if ((Test-Path $wvParent) -and -not (Get-ChildItem $wvParent -Force | Select-Object -First 1)) { Remove-Item $wvParent -Force }

# 5) 删除 HKCU 卸载登记项
$uninst = Join-Path $regBase 'Uninstall\MemoryBase'
if (Test-Path $uninst) { Remove-Item $uninst -Recurse -Force; Say '已删除卸载登记项' }

# 6) 清理安装目录：默认保留数据（notes/imports/index/config.json/backups）
$keep = @('notes', 'imports', 'index', 'config.json', 'backups')
Get-ChildItem $root -Force | Where-Object { $_.Name -notin $keep } | ForEach-Object {
  try { Remove-Item $_.FullName -Recurse -Force } catch { Say "删除失败（占用中）：$($_.Name)" }
}
if ($PurgeData) {
  $rootLeaf = Split-Path -Leaf $root
  Set-Location $env:TEMP
  Remove-Item $root -Recurse -Force
  Say "已按 -PurgeData 删除整个安装目录（含数据）：$rootLeaf"
} else {
  Say "程序文件已清理，数据目录保留：$root（如需全删加 -PurgeData）"
}
