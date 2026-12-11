"""WebView2 运行时检测 + 进程 DPI 适配（纯标准库，Win10/Win11 通用）

- version() / is_available()：注册表 pv 为准，再兜底 Program Files 下的 msedgewebview2.exe
- dpi_aware()：建窗口前调用，125%/150% 缩放下不糊
- dpi_scale()：当前系统缩放倍率（1.0 = 100%）

验证用开关：环境变量 MEMORYBASE_FORCE_NO_WEBVIEW2=1 强制判定为缺失（不改系统）。
"""
from __future__ import annotations

import glob
import os

CLIENT = "{F3017226-FE2A-4295-8BDF-00C3A9A7E4C5}"


def _forced_missing() -> bool:
    return os.environ.get("MEMORYBASE_FORCE_NO_WEBVIEW2") == "1"


def _reg_versions():
    if _forced_missing():
        return []
    try:
        import winreg
    except Exception:
        return []
    subs = (
        (winreg.HKEY_LOCAL_MACHINE, r"SOFTWARE\WOW6432Node\Microsoft\EdgeUpdate\Clients"),
        (winreg.HKEY_LOCAL_MACHINE, r"SOFTWARE\Microsoft\EdgeUpdate\Clients"),
        (winreg.HKEY_CURRENT_USER, r"Software\Microsoft\EdgeUpdate\Clients"),
    )
    out = []
    for hive, sub in subs:
        try:
            with winreg.OpenKey(hive, sub + "\\" + CLIENT) as k:
                pv, _ = winreg.QueryValueEx(k, "pv")
        except OSError:
            continue
        pv = str(pv or "").strip()
        if pv and pv != "0.0.0.0":
            out.append(pv)
    return out


def _exe_versions():
    if _forced_missing():
        return []
    roots = [
        os.environ.get("ProgramFiles(x86)"),
        os.environ.get("ProgramFiles"),
        os.environ.get("LOCALAPPDATA"),
    ]
    out = []
    for r in roots:
        if not r:
            continue
        pat = os.path.join(r, "Microsoft", "EdgeWebView", "Application", "*", "msedgewebview2.exe")
        out.extend(os.path.basename(os.path.dirname(p)) for p in glob.glob(pat))
    return out


def _key(v: str):
    parts = [int(p) if p.isdigit() else 0 for p in str(v).split(".")]
    return tuple(parts + [0] * (4 - len(parts)))


def version():
    """返回 WebView2 运行时版本字符串；未安装返回 None。"""
    cands = _reg_versions() or _exe_versions()
    return max(cands, key=_key) if cands else None


def is_available() -> bool:
    return version() is not None


def dpi_aware() -> bool:
    """Per-Monitor DPI 感知；须在创建窗口前调用。已设置也算成功。"""
    if os.name != "nt":
        return False
    try:
        import ctypes
        hr = ctypes.windll.shcore.SetProcessDpiAwareness(2)  # PROCESS_PER_MONITOR_DPI_AWARE
        if hr in (0, 0x80070005):  # S_OK / E_ACCESSDENIED（manifest 或更早调用已设置）
            return True
    except Exception:
        pass
    try:
        import ctypes
        return bool(ctypes.windll.user32.SetProcessDPIAware())
    except Exception:
        return False


def dpi_scale() -> float:
    """当前系统缩放倍率，1.0 = 100%。"""
    if os.name != "nt":
        return 1.0
    try:
        import ctypes
        v = ctypes.windll.shcore.GetScaleFactorForDevice(0)
        if v:
            return round(v / 100.0, 3)
    except Exception:
        pass
    try:
        import ctypes
        return round(ctypes.windll.user32.GetDpiForSystem() / 96.0, 3)
    except Exception:
        return 1.0
