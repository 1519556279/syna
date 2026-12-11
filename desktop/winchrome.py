"""通感 Syna · Windows 深色一体化标题栏（纯 ctypes，零第三方依赖）

Edge/Chrome 的 ``--app`` 窗口标题栏由系统绘制，浅色 caption 与深色页面割裂。
这里用 DWM 属性把标题栏刷成与页面一致的深色：

  20 DWMWA_USE_IMMERSIVE_DARK_MODE = 1        （Win10 1809+ / Win11）
  35 DWMWA_CAPTION_COLOR           = 0x00160F0A  （#0A0F16，BGR 排列）
  36 DWMWA_TEXT_COLOR              = 0x00FFFFFF
  34 DWMWA_BORDER_COLOR            = 0x00302B24

全部失败静默：任何异常都不影响程序启动，只返回 False。
"""
from __future__ import annotations

import ctypes
import threading
import time
from ctypes import wintypes

# 取自页面真实渲染像素（desktop/web 顶部 8px 横带中位色 #090D15），BGR 排列
CAPTION_BGR = 0x00150D09   # #090D15
TEXT_BGR = 0x00F8EFE9      # #E9EFF8，页面主文字色
BORDER_BGR = 0x00150D09    # 与 caption 同色，避免 1px 分界线

TITLE_HINTS = ("通感", "Syna", "记忆基", "MemoryBase", "memorybase")

SWP_NOSIZE = 0x0001
SWP_NOMOVE = 0x0002
SWP_NOZORDER = 0x0004
SWP_NOACTIVATE = 0x0010
SWP_FRAMECHANGED = 0x0020

TH32CS_SNAPPROCESS = 0x00000002

user32 = ctypes.windll.user32
dwmapi = ctypes.windll.dwmapi
kernel32 = ctypes.windll.kernel32

WNDENUMPROC = ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM)


class PROCESSENTRY32W(ctypes.Structure):
    _fields_ = [("dwSize", wintypes.DWORD), ("cntUsage", wintypes.DWORD),
                ("th32ProcessID", wintypes.DWORD), ("th32DefaultHeapID", ctypes.c_void_p),
                ("th32ModuleID", wintypes.DWORD), ("cntThreads", wintypes.DWORD),
                ("th32ParentProcessID", wintypes.DWORD), ("pcPriClassBase", ctypes.c_long),
                ("dwFlags", wintypes.DWORD), ("szExeFile", wintypes.WCHAR * 260)]


def _pids(pid: int) -> set:
    """pid 及其所有子孙进程（Edge 复用已有 browser 进程时，新窗口不在 Popen.pid 下）。"""
    out = {pid}
    try:
        snap = kernel32.CreateToolhelp32Snapshot(TH32CS_SNAPPROCESS, 0)
        if snap in (0, -1):
            return out
        pairs = []
        pe = PROCESSENTRY32W()
        pe.dwSize = ctypes.sizeof(PROCESSENTRY32W)
        ok = kernel32.Process32FirstW(snap, ctypes.byref(pe))
        while ok:
            pairs.append((pe.th32ProcessID, pe.th32ParentProcessID))
            ok = kernel32.Process32NextW(snap, ctypes.byref(pe))
        kernel32.CloseHandle(snap)
        grew = True
        while grew:
            grew = False
            for child, parent in pairs:
                if parent in out and child not in out:
                    out.add(child)
                    grew = True
    except Exception:
        pass
    return out


def _windows():
    hwnds = []

    def _cb(hwnd, _lparam):
        hwnds.append(hwnd)
        return True

    try:
        user32.EnumWindows(WNDENUMPROC(_cb), 0)
    except Exception:
        pass
    return hwnds


def _title(hwnd) -> str:
    try:
        n = user32.GetWindowTextLengthW(hwnd)
        if n <= 0:
            return ""
        buf = ctypes.create_unicode_buffer(n + 1)
        user32.GetWindowTextW(hwnd, buf, n + 1)
        return buf.value
    except Exception:
        return ""


def find_windows(pid=None, titles=TITLE_HINTS) -> list:
    """可见、有标题、属于该进程（含子孙）或标题命中的顶层窗口。"""
    pids = _pids(pid) if pid else set()
    hits = []
    for hwnd in _windows():
        try:
            if not user32.IsWindowVisible(hwnd):
                continue
            title = _title(hwnd)
            if not title:
                continue
            wpid = wintypes.DWORD()
            user32.GetWindowThreadProcessId(hwnd, ctypes.byref(wpid))
            if pids and wpid.value in pids:
                hits.append(hwnd)
                continue
            low = title.lower()
            if any(h.lower() in low for h in titles):
                hits.append(hwnd)
        except Exception:
            continue
    return hits


def paint(hwnd) -> bool:
    """给单个窗口上深色标题栏；返回是否至少一条 DWM 属性被接受。"""
    ok = False
    for attr, value in ((20, 1), (35, CAPTION_BGR), (36, TEXT_BGR), (34, BORDER_BGR)):
        try:
            v = ctypes.c_int(value)
            hr = dwmapi.DwmSetWindowAttribute(hwnd, attr, ctypes.byref(v), ctypes.sizeof(v))
            if hr == 0:
                ok = True
        except Exception:
            pass
    try:
        user32.SetWindowPos(hwnd, 0, 0, 0, 0, 0,
                            SWP_NOMOVE | SWP_NOSIZE | SWP_NOZORDER | SWP_NOACTIVATE | SWP_FRAMECHANGED)
    except Exception:
        pass
    return ok


def apply_dark_titlebar(pid_or_title=None, timeout: float = 10.0) -> bool:
    """轮询找到目标窗口并上色；pid_or_title 可为 int / Popen / 标题片段。"""
    pid = None
    titles = TITLE_HINTS
    try:
        if isinstance(pid_or_title, int):
            pid = pid_or_title
        elif hasattr(pid_or_title, "pid"):
            pid = int(pid_or_title.pid)
        elif isinstance(pid_or_title, str) and pid_or_title.strip():
            titles = (pid_or_title.strip(),) + TITLE_HINTS
    except Exception:
        pid = None

    deadline = time.time() + max(0.5, float(timeout))
    hit = False
    while time.time() < deadline:
        for hwnd in find_windows(pid, titles):
            try:
                if paint(hwnd):
                    hit = True
            except Exception:
                pass
        if hit:
            # Chromium 建窗后可能重绘一次 caption，再补两轮
            time.sleep(0.4)
            for hwnd in find_windows(pid, titles):
                try:
                    paint(hwnd)
                except Exception:
                    pass
            return True
        time.sleep(0.25)
    return hit


def apply_dark_titlebar_async(popen_obj, timeout: float = 10.0) -> None:
    """后台线程上色，绝不阻塞/拖垮主流程。"""
    def _run():
        try:
            apply_dark_titlebar(popen_obj, timeout)
        except Exception:
            pass

    try:
        threading.Thread(target=_run, daemon=True).start()
    except Exception:
        pass
