#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""打便携发布包（纯标准库，零网络）：
  1) 组装干净目录 dist/MemoryBase/（只含运行必需：app/desktop/runtime/models/templates + 启动器；
     数据目录 notes/imports/index 与空索引由首次运行自建，不分发作者真实数据）
  2) 生成 安装.ps1 / 安装.cmd / 卸载.cmd（桌面+开始菜单快捷方式，开机自启可选）
  3) 产出 release.json + dist/MemoryBase-<ver>-win64.zip

用法：
  python desktop/build_dist.py            # 组装 + 打包
  python desktop/build_dist.py --no-zip   # 只组装
"""
from __future__ import annotations

import json
import shutil
import subprocess
import sys
import zipfile
from datetime import datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
DIST = ROOT / "dist"
OUT = DIST / "MemoryBase"
APP_VER = json.loads((ROOT / "desktop" / "version.json").read_text(encoding="utf-8"))["app_version"]

# 只分发运行必需；notes/imports/index/exports 是数据目录（首次运行自建），绝不入包。
INC_DIRS = ["app", "desktop", "runtime", "models", "templates"]
INC_FILES = ["知识库.cmd", "启动通感.cmd", "后台常驻.cmd", "接入Agent.cmd", "使用说明.md"]
# 开发/运行残留：打包脚本、测试、VCS、令牌、端口文件、导出目录一并排除。
SKIP_NAMES = {"__pycache__", ".runtime-port", ".runtime-token", ".git", "tests",
              "build_dist.py", "exports"}
SKIP_SUFFIX = {".pyc", ".pyo", ".log"}

INSTALL_PS1 = r"""param([switch]$AutoStart, [string]$DesktopDir, [string]$ProgramsDir,
                  [string]$StartupDir, [string]$RegRoot)
$ErrorActionPreference = 'Stop'
$root = Split-Path -Parent $MyInvocation.MyCommand.Path
$ws = New-Object -ComObject WScript.Shell
$ver = '__VER__'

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
"""

UNINSTALL_PS1 = r"""param([switch]$PurgeData, [switch]$Quiet, [string]$InstallRoot, [string]$DesktopDir,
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
"""

INSTALL_CMD = "@echo off\r\nchcp 65001 >nul\r\npowershell -NoProfile -ExecutionPolicy Bypass -File \"%~dp0安装.ps1\" %*\r\npause\r\n"
UNINSTALL_CMD = "@echo off\r\nchcp 65001 >nul\r\npowershell -NoProfile -ExecutionPolicy Bypass -File \"%~dp0卸载.ps1\"\r\npause\r\n"


def _ignore(_dir: str, names):
    out = []
    for n in names:
        if n in SKIP_NAMES or Path(n).suffix in SKIP_SUFFIX:
            out.append(n)
    return out


def assemble() -> dict:
    if OUT.exists():
        shutil.rmtree(OUT)
    OUT.mkdir(parents=True)
    for d in INC_DIRS:
        src = ROOT / d
        if src.is_dir():
            shutil.copytree(src, OUT / d, ignore=_ignore)
    for f in INC_FILES:
        src = ROOT / f
        if src.is_file():
            shutil.copy2(src, OUT / f)
    gates = ROOT / "experiments" / "audit-loop.json"
    if gates.is_file():
        (OUT / "experiments").mkdir(exist_ok=True)
        shutil.copy2(gates, OUT / "experiments" / "audit-loop.json")
    (OUT / "安装.ps1").write_text(INSTALL_PS1.replace("__VER__", APP_VER), encoding="utf-8-sig")
    (OUT / "卸载.ps1").write_text(UNINSTALL_PS1, encoding="utf-8-sig")
    (OUT / "安装.cmd").write_text(INSTALL_CMD, encoding="utf-8")
    (OUT / "卸载.cmd").write_text(UNINSTALL_CMD, encoding="utf-8")
    files = sum(1 for _ in OUT.rglob("*") if _.is_file())
    size = sum(p.stat().st_size for p in OUT.rglob("*") if p.is_file())
    return {"dir": str(OUT), "files": files, "bytes": size}


def _clean_output() -> None:
    """打包前清掉任何混入的运行残留（令牌/端口/日志/字节码/导出），保证纯运行必需。"""
    if not OUT.exists():
        return
    for p in OUT.rglob("*"):
        if not p.is_file():
            continue
        name = p.name
        if (name in {".runtime-token", ".runtime-port"}
                or p.suffix in {".pyc", ".pyo", ".log"}):
            try:
                p.unlink()
            except OSError:
                pass
    for d in sorted(OUT.rglob("__pycache__"), reverse=True):
        if d.is_dir():
            shutil.rmtree(d, ignore_errors=True)


def zipit(ver: str) -> str:
    zpath = DIST / f"MemoryBase-{ver}-win64.zip"
    if zpath.exists():
        zpath.unlink()
    with zipfile.ZipFile(zpath, "w", zipfile.ZIP_DEFLATED, compresslevel=6) as z:
        for p in OUT.rglob("*"):
            if p.is_file():
                z.write(p, p.relative_to(DIST))
    return str(zpath)


def build_exe() -> dict:
    """用 PyInstaller 把 desktop/launcher.py 打成一文件 exe：dist/MemoryBase/通感.exe。"""
    launcher = ROOT / "desktop" / "launcher.py"
    icon = ROOT / "desktop" / "tray.ico"
    work = ROOT / "build" / "_pyi"
    work.mkdir(parents=True, exist_ok=True)
    log = work / "pyinstaller.log"
    cmd = [
        sys.executable, "-m", "PyInstaller", "--noconfirm", "--clean",
        "--onefile", "--noconsole", "--name", "通感",
        "--icon", str(icon),
        "--distpath", str(OUT),
        "--workpath", str(work),
        "--specpath", str(work),
        str(launcher),
    ]
    try:
        proc = subprocess.run(cmd, cwd=str(ROOT), capture_output=True, text=True,
                              encoding="utf-8", errors="replace")
        with open(log, "w", encoding="utf-8") as f:
            f.write((proc.stdout or "") + "\n" + (proc.stderr or ""))
        ok = proc.returncode == 0 and (OUT / "通感.exe").is_file()
        tail = "\n".join(((proc.stdout or "") + (proc.stderr or "")).strip().splitlines()[-8:])
        return {"ok": ok, "returncode": proc.returncode, "log": str(log), "tail": tail}
    except Exception as exc:  # noqa: BLE001
        return {"ok": False, "returncode": -1, "log": str(log), "tail": f"EXCEPTION: {exc}"}


def main() -> int:
    ver = APP_VER
    if "--zip-only" in sys.argv:
        print(zipit(ver))
        return 0
    info = assemble()
    exe_info = build_exe()
    exe_path = OUT / "通感.exe"
    if not exe_info["ok"]:
        print("[WARN] PyInstaller 构建失败，安装器将回退到 启动通感.cmd")
        print(exe_info["tail"])
    _clean_output()
    # 重新统计（含 exe）
    files = sum(1 for _ in OUT.rglob("*") if _.is_file())
    size = sum(p.stat().st_size for p in OUT.rglob("*") if p.is_file())
    zpath = None if "--no-zip" in sys.argv else zipit(ver)
    rec = {"app": "通感", "version": ver, "built": datetime.now().isoformat(timespec="seconds"),
           "files": files, "bytes": size, "dir": str(OUT),
           "exe": str(exe_path) if exe_path.is_file() else None,
           "exe_bytes": exe_path.stat().st_size if exe_path.is_file() else 0,
           "exe_built": exe_info["ok"], "zip": zpath}
    (DIST / "release.json").write_text(json.dumps(rec, ensure_ascii=False, indent=2), encoding="utf-8")
    print(json.dumps(rec, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
