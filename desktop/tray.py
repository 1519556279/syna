"""通感 Syna · 托盘常驻（纯 ctypes Shell_NotifyIcon，无第三方依赖）

职责：
- 后台确保本地服务在跑（探测 8799 起，未跑则拉起 server.py）
- 通知区图标：双击打开界面；右键菜单 打开界面 / 打开数据目录 / 重启服务 / 退出
- 关闭窗口不退出，服务继续常驻；从菜单“退出”才彻底结束

用法：
  pythonw tray.py            # 开机自启：起服务 + 常驻，不自动弹窗
  pythonw tray.py --open     # 手动启动：起服务 + 常驻 + 打开界面
  python  tray.py --selftest # 自检：只建图标 1.5s 后退出
"""
import ctypes
import json
import os
import socket
import subprocess
import sys
import time
import urllib.request
from ctypes import wintypes
from pathlib import Path

BASE = Path(__file__).resolve().parent
ROOT = BASE.parent
PKG = ROOT / "runtime" / "packages"
if PKG.exists():
    sys.path.insert(0, str(PKG))

PORT_FILE = BASE / ".runtime-port"
DEFAULT_PORT = 8799


def default_port() -> int:
    try:
        return int(os.environ.get("MB_PORT") or DEFAULT_PORT)
    except Exception:
        return DEFAULT_PORT
PYW = Path(sys.executable).with_name("pythonw.exe")
EXE = PYW if PYW.exists() else Path(sys.executable)
_WARNED_NO_WEBVIEW2 = False

# ---------------------------------------------------------------- 服务管理
SIGNATURE = "memorybase-desktop/1"


def _health_info(port: int, timeout: float = 0.35):
    """本应用 /api/health → dict；非本应用或不通 → None。禁用代理，避免 HTTP_PROXY 拖慢冷启动。"""
    try:
        opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
        with opener.open(f"http://127.0.0.1:{port}/api/health", timeout=timeout) as r:
            if r.status != 200:
                return None
            d = json.loads(r.read(64 * 1024).decode("utf-8", "replace"))
        return d if isinstance(d, dict) and d.get("signature") == SIGNATURE else None
    except Exception:
        return None


def health(port: int) -> bool:
    return _health_info(port) is not None


def find_running():
    """先读上次端口(PORT_FILE)、再默认口、再小范围扫——不再盲扫 40 个端口。"""
    cands = []
    try:
        if PORT_FILE.exists():
            cands.append(int(PORT_FILE.read_text(encoding="utf-8").strip() or 0))
    except Exception:
        pass
    cands.append(DEFAULT_PORT)
    cands.extend(range(DEFAULT_PORT + 1, DEFAULT_PORT + 6))
    seen = set()
    uniq = [p for p in cands if p > 0 and not (p in seen or seen.add(p))]
    for p in _probe_open(uniq):
        if health(p):
            return p
    return None


def _probe_open(ports, timeout: float = 0.05):
    """快速 TCP 预筛：只对真正在监听的口做 HTTP 探测（死口不再各花 0.35s 超时）。"""
    out = []
    for p in ports:
        if not p:
            continue
        s = socket.socket()
        s.settimeout(timeout)
        try:
            if s.connect_ex(("127.0.0.1", p)) == 0:
                out.append(p)
        finally:
            s.close()
    return out


def port_is_free(p: int) -> bool:
    """独占检测：SO_EXCLUSIVEADDRUSE 下 bind 成功才算空闲。"""
    s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    try:
        if os.name == "nt":
            s.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
        else:
            s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        s.bind(("127.0.0.1", p))
        return True
    except OSError:
        return False
    finally:
        s.close()


def free_port(start: int = DEFAULT_PORT):
    for p in range(start, start + 40):
        if port_is_free(p):
            return p
    raise RuntimeError("no free port")


FLAGS = 0
if os.name == "nt":
    FLAGS = getattr(subprocess, "DETACHED_PROCESS", 0x00000008) | getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000)


def start_server(port: int):
    """拉起 server.py；返回 (proc, 实际端口)。server 遇到他方占用会自行换口，故这里回扫确认。"""
    proc = subprocess.Popen(
        [str(EXE), str(BASE / "server.py"), "--port", str(port)],
        cwd=str(BASE), creationflags=FLAGS,
        stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
    )
    deadline = time.time() + 40
    while time.time() < deadline:
        for p in _probe_open(range(port, port + 10)):
            if health(p):
                return proc, p
        if proc.poll() is not None:
            return proc, port
        time.sleep(0.1)
    return proc, port


def _log(msg: str) -> None:
    """pythonw 没有控制台，提示写 runtime/desktop.log。"""
    try:
        with open(ROOT / "runtime" / "desktop.log", "a", encoding="utf-8") as f:
            f.write(f"[{time.strftime('%Y-%m-%d %H:%M:%S')}] tray: {msg}\n")
    except Exception:
        pass


def _open_frameless(url: str):
    """用 appwindow.py 起无边框窗口。

    2 秒内退出则返回退出码（3 = 没装 pywebview，4 = 缺 WebView2，其余为异常秒退）；
    还活着返回 None（窗口已在）。
    """
    try:
        proc = subprocess.Popen(
            [str(EXE), str(BASE / "appwindow.py"), "--url", url, "--onscreen"],
            cwd=str(BASE), creationflags=FLAGS,
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
        )
    except Exception:
        return -1
    try:
        proc.wait(timeout=2.0)
        return proc.returncode if proc.returncode is not None else -1
    except subprocess.TimeoutExpired:
        return None           # 还活着 → 窗口已在


def open_app(url: str):
    global _WARNED_NO_WEBVIEW2
    # 优先：无边框 WebView2 窗口（真无系统 caption，标题栏由网页自绘）
    code = _open_frameless(url)
    if code is None:
        return True
    if code == 4:  # EXIT_NO_WEBVIEW2
        if not _WARNED_NO_WEBVIEW2:
            _WARNED_NO_WEBVIEW2 = True
            _log("未检测到 WebView2，已用 Edge 窗口模式；装 WebView2 可获得无边框界面")
    import shutil
    cands = [
        shutil.which("msedge"),
        r"C:\Program Files (x86)\Microsoft\Edge\Application\msedge.exe",
        r"C:\Program Files\Microsoft\Edge\Application\msedge.exe",
        shutil.which("chrome"),
        r"C:\Program Files\Google\Chrome\Application\chrome.exe",
        r"C:\Program Files (x86)\Google\Chrome\Application\chrome.exe",
    ]
    for exe in cands:
        if exe and Path(exe).exists():
            proc = subprocess.Popen([exe, f"--app={url}", "--window-size=1440,900", "--force-dark-mode",
                              "--user-data-dir=" + str(Path(os.environ.get("LOCALAPPDATA", str(BASE))) / "MemoryBase" / "webview")])
            try:  # 深色一体化标题栏；失败静默，不影响启动
                sys.path.insert(0, str(BASE))
                import winchrome
                winchrome.apply_dark_titlebar_async(proc)
            except Exception:
                pass
            return True
    import webbrowser
    webbrowser.open(url)
    return True


# ---------------------------------------------------------------- 图标
def _icon_candidates():
    """品牌图标候选：源码目录 → 安装根 → PyInstaller 解压目录（_MEIPASS）。"""
    cands = [BASE / "tray.ico", ROOT / "desktop" / "tray.ico"]
    meipass = getattr(sys, "_MEIPASS", "")
    if meipass:
        mp = Path(meipass)
        cands += [mp / "tray.ico", mp / "desktop" / "tray.ico"]
    out, seen = [], set()
    for p in cands:
        k = str(p).lower()
        if k not in seen:
            seen.add(k)
            out.append(p)
    return out


def _brand_icon():
    """找到可用的 tray.ico 就返回路径；没有/损坏返回 None。"""
    for p in _icon_candidates():
        try:
            if not (p.is_file() and p.stat().st_size > 0):
                continue
            try:
                from PIL import Image
                with Image.open(p) as im:
                    im.verify()
            except ImportError:
                pass            # 无 PIL 时交给 Win32 LoadImageW 验证
            except Exception:
                continue        # 坏文件，试下一个
            return p
        except OSError:
            continue
    return None


def make_icon():
    ico = _brand_icon()
    if ico is not None:
        return ico
    # 回退：品牌图标缺失时用旧 orb 画法现画一张
    try:
        from PIL import Image, ImageDraw
    except Exception:
        return None
    ico = BASE / "tray.ico"
    img = Image.new("RGBA", (64, 64), (0, 0, 0, 0))
    d = ImageDraw.Draw(img)
    d.ellipse((4, 4, 60, 60), fill=(10, 15, 22, 255), outline=(60, 228, 208, 255), width=4)
    d.ellipse((19, 19, 45, 45), outline=(139, 124, 246, 255), width=2)
    d.ellipse((25, 25, 39, 39), fill=(60, 228, 208, 255))
    try:
        img.save(ico, sizes=[(16, 16), (24, 24), (32, 32), (48, 48), (64, 64)])
        return ico
    except Exception:
        return None


# ---------------------------------------------------------------- Win32
user32 = ctypes.windll.user32
shell32 = ctypes.windll.shell32
kernel32 = ctypes.windll.kernel32

WM_TRAY = 0x8000 + 1
WM_COMMAND = 0x0111
WM_DESTROY = 0x0002
WM_LBUTTONDBLCLK = 0x0203
WM_RBUTTONUP = 0x0205
NIM_ADD, NIM_DELETE = 0, 2
NIF_MESSAGE, NIF_ICON, NIF_TIP = 0x1, 0x2, 0x4
IMAGE_ICON, LR_LOADFROMFILE, LR_DEFAULTSIZE = 1, 0x10, 0x40
IDI_APPLICATION = 32512
MF_STRING, TPM_RIGHTBUTTON, TPM_RETURNCMD = 0, 0x2, 0x100
LRESULT = ctypes.c_ssize_t
WNDPROC = ctypes.WINFUNCTYPE(LRESULT, wintypes.HWND, wintypes.UINT, wintypes.WPARAM, wintypes.LPARAM)


class WNDCLASSW(ctypes.Structure):
    _fields_ = [("style", wintypes.UINT), ("lpfnWndProc", WNDPROC), ("cbClsExtra", ctypes.c_int),
                ("cbWndExtra", ctypes.c_int), ("hInstance", wintypes.HINSTANCE), ("hIcon", wintypes.HICON),
                ("hCursor", wintypes.HANDLE), ("hbrBackground", wintypes.HBRUSH), ("lpszMenuName", wintypes.LPCWSTR),
                ("lpszClassName", wintypes.LPCWSTR)]


class NOTIFYICONDATAW(ctypes.Structure):
    _fields_ = [("cbSize", wintypes.DWORD), ("hWnd", wintypes.HWND), ("uID", wintypes.UINT),
                ("uFlags", wintypes.UINT), ("uCallbackMessage", wintypes.UINT), ("hIcon", wintypes.HICON),
                ("szTip", wintypes.WCHAR * 128), ("dwState", wintypes.DWORD), ("dwStateMask", wintypes.DWORD),
                ("szInfo", wintypes.WCHAR * 256), ("uVersion", wintypes.UINT), ("szInfoTitle", wintypes.WCHAR * 64),
                ("dwInfoFlags", wintypes.DWORD)]


class State:
    icon_adds = 0
    restored = False
    port = 0
    url = ""
    child = None
    hwnd = None
    nid = None
    wndproc = None


TaskbarCreated = user32.RegisterWindowMessageW("TaskbarCreated")

S = State()

# 明确 64 位调用签名，避免 LRESULT/LPARAM 溢出
user32.DefWindowProcW.argtypes = [wintypes.HWND, wintypes.UINT, wintypes.WPARAM, wintypes.LPARAM]
user32.DefWindowProcW.restype = LRESULT
user32.CreateWindowExW.argtypes = [wintypes.DWORD, wintypes.LPCWSTR, wintypes.LPCWSTR, wintypes.DWORD,
                                   ctypes.c_int, ctypes.c_int, ctypes.c_int, ctypes.c_int,
                                   wintypes.HWND, wintypes.HMENU, wintypes.HINSTANCE, wintypes.LPVOID]
user32.CreateWindowExW.restype = wintypes.HWND
user32.RegisterClassW.argtypes = [ctypes.POINTER(WNDCLASSW)]
user32.RegisterClassW.restype = wintypes.ATOM
user32.LoadImageW.argtypes = [wintypes.HINSTANCE, wintypes.LPCWSTR, wintypes.UINT, ctypes.c_int, ctypes.c_int, wintypes.UINT]
user32.LoadImageW.restype = wintypes.HANDLE
shell32.Shell_NotifyIconW.argtypes = [wintypes.DWORD, ctypes.POINTER(NOTIFYICONDATAW)]
shell32.Shell_NotifyIconW.restype = wintypes.BOOL


def _open(_=None):
    open_app(S.url)


def _kill_tree(pid: int) -> None:
    if pid <= 0:
        return
    subprocess.run(["taskkill", "/F", "/T", "/PID", str(pid)], capture_output=True,
                   creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))


def _port_open(port: int) -> bool:
    if not port:
        return False
    s = socket.socket()
    s.settimeout(0.2)
    try:
        return s.connect_ex(("127.0.0.1", port)) == 0
    finally:
        s.close()


def _iter_procs():
    """(pid, cmdline) 列表；wmic 缺失时退回 powershell。"""
    rows = []
    try:
        out = subprocess.run(
            ["wmic", "process", "get", "ProcessId,CommandLine", "/format:list"],
            capture_output=True, text=True, timeout=15,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0)).stdout
        cur = ""
        for line in out.splitlines():
            line = line.strip()
            if line.startswith("CommandLine="):
                cur = line[len("CommandLine="):]
            elif line.startswith("ProcessId="):
                pid = line[len("ProcessId="):].strip()
                if pid.isdigit():
                    rows.append((int(pid), cur))
                cur = ""
        return rows
    except Exception:
        pass
    try:
        ps = ("Get-CimInstance Win32_Process | ForEach-Object "
              "{ \"$($_.ProcessId)|$($_.CommandLine)\" }")
        out = subprocess.run(["powershell", "-NoProfile", "-NonInteractive", "-Command", ps],
                             capture_output=True, text=True, timeout=25,
                             creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0)).stdout
        for line in out.splitlines():
            pid, _, cmd = line.strip().partition("|")
            if pid.isdigit():
                rows.append((int(pid), cmd))
    except Exception:
        pass
    return rows


def _kill_our_appwindows() -> None:
    """只杀命令行为本安装目录 appwindow.py 的 python/pythonw，避免误伤。"""
    base = str(BASE)
    for pid, cmd in _iter_procs():
        if "appwindow.py" in cmd and base in cmd and pid != os.getpid():
            _kill_tree(pid)


def _service_pids():
    pids = set()
    d = _health_info(S.port, 0.5) if S.port else None
    if d and str(d.get("pid") or "").isdigit():
        pids.add(int(d["pid"]))
    if S.child is not None and S.child.poll() is None:
        pids.add(S.child.pid)
    return sorted(pids)


def _stop_service(timeout: float = 12.0) -> bool:
    """结束 server + appwindow 整个进程树，并等待端口真的不通。"""
    for pid in _service_pids():
        _kill_tree(pid)
    _kill_our_appwindows()
    end = time.time() + timeout
    while time.time() < end:
        if not _port_open(S.port):
            _log("service stopped, port %s closed" % S.port)
            return True
        time.sleep(0.2)
    _log("service stop timeout on port %s" % S.port)
    return not _port_open(S.port)


def _restart(_=None):
    _stop_service()
    S.child = None
    p = find_running()
    if p:
        S.port, S.url = p, f"http://127.0.0.1:{p}/"
        _open()
        return
    S.port = free_port()
    S.child, S.port = start_server(S.port)
    S.url = f"http://127.0.0.1:{S.port}/"
    try:
        PORT_FILE.write_text(str(S.port), encoding="utf-8")
    except Exception:
        pass
    _log("service restarted on port %s" % S.port)
    _open()


def _quit(_=None):
    _log("quit requested: stopping service tree")
    _stop_service()
    try:
        if S.nid:
            shell32.Shell_NotifyIconW(NIM_DELETE, ctypes.byref(S.nid))
    except Exception:
        pass
    try:
        PORT_FILE.unlink()
    except Exception:
        pass
    user32.DestroyWindow(S.hwnd)
    user32.PostQuitMessage(0)


def _menu():
    h = user32.CreatePopupMenu()
    user32.AppendMenuW(h, MF_STRING, 1, "打开界面")
    user32.AppendMenuW(h, MF_STRING, 2, "打开数据目录")
    user32.AppendMenuW(h, MF_STRING, 3, "重启服务")
    user32.AppendMenuW(h, 0x800, 0, None)
    user32.AppendMenuW(h, MF_STRING, 4, "退出")
    return h


def _wndproc(hwnd, msg, wparam, lparam):
    try:
        if msg == WM_TRAY:
            low = lparam & 0xFFFF
            if low == WM_LBUTTONDBLCLK:
                _open()
            elif low == WM_RBUTTONUP:
                h = _menu()
                pt = wintypes.POINT()
                user32.GetCursorPos(ctypes.byref(pt))
                user32.SetForegroundWindow(hwnd)
                cmd = user32.TrackPopupMenu(h, TPM_RIGHTBUTTON | TPM_RETURNCMD, pt.x, pt.y, 0, hwnd, None)
                user32.PostMessageW(hwnd, 0, 0, 0)
                if cmd == 1:
                    _open()
                elif cmd == 2:
                    os.startfile(str(ROOT))
                elif cmd == 3:
                    _restart()
                elif cmd == 4:
                    _quit()
                user32.DestroyMenu(h)
            return 0
        if msg == TaskbarCreated:
            _add_icon()                    # explorer 重启后图标自动回来
            S.restored = True
            _log("TaskbarCreated received, tray icon restored")
            return 0
        if msg == WM_COMMAND:
            return 0
        if msg == WM_DESTROY:
            user32.PostQuitMessage(0)
            return 0
    except Exception:
        pass
    return user32.DefWindowProcW(hwnd, msg, wparam, lparam)


def build_tray(title: str):
    hinst = kernel32.GetModuleHandleW(None)
    S.wndproc = WNDPROC(_wndproc)
    wc = WNDCLASSW()
    wc.lpfnWndProc = S.wndproc
    wc.hInstance = hinst
    wc.lpszClassName = "MemoryBaseTray"
    user32.RegisterClassW(ctypes.byref(wc))
    S.hwnd = user32.CreateWindowExW(0, "MemoryBaseTray", title, 0, 0, 0, 0, 0, None, None, hinst, None)
    ico = make_icon()
    hicon = 0
    if ico and ico.exists():
        hicon = user32.LoadImageW(None, str(ico), IMAGE_ICON, 0, 0, LR_LOADFROMFILE | LR_DEFAULTSIZE)
    if not hicon:  # 品牌图标缺失/损坏时退回系统默认图标
        hicon = user32.LoadIconW(None, ctypes.c_wchar_p(IDI_APPLICATION))
    nid = NOTIFYICONDATAW()
    nid.cbSize = ctypes.sizeof(NOTIFYICONDATAW)
    nid.hWnd = S.hwnd
    nid.uID = 1
    nid.uFlags = NIF_MESSAGE | NIF_ICON | NIF_TIP
    nid.uCallbackMessage = WM_TRAY
    nid.hIcon = hicon
    nid.szTip = title[:120]
    S.nid = nid
    _add_icon()


def _add_icon():
    shell32.Shell_NotifyIconW(NIM_ADD, ctypes.byref(S.nid))
    S.icon_adds += 1


def loop():
    msg = wintypes.MSG()
    while user32.GetMessageW(ctypes.byref(msg), None, 0, 0) > 0:
        user32.TranslateMessage(ctypes.byref(msg))
        user32.DispatchMessageW(ctypes.byref(msg))


def main(argv):
    selftest = "--selftest" in argv
    auto_open = "--open" in argv
    # 单实例互斥
    kernel32.CreateMutexW(None, False, "MemoryBaseTraySingleton")
    if kernel32.GetLastError() == 183 and not selftest:  # ERROR_ALREADY_EXISTS
        return 0
    if not selftest:
        S.port = find_running()
        if S.port:
            S.url = f"http://127.0.0.1:{S.port}/"
            build_tray("通感 · 本地经验库")
        else:
            S.port = free_port(default_port())
            S.child, S.port = start_server(S.port)
            S.url = f"http://127.0.0.1:{S.port}/"
            build_tray("通感 · 本地经验库")
        try:
            PORT_FILE.write_text(str(S.port), encoding="utf-8")
        except Exception:
            pass
        _log(f"tray up, service port {S.port}")
        if auto_open:
            _open()
        loop()
        return 0
    # selftest：建图标 → 模拟 TaskbarCreated → 验证图标恢复
    build_tray("通感 · 自检")
    time.sleep(1.0)
    user32.PostMessageW(S.hwnd, TaskbarCreated, 0, 0)
    end = time.time() + 1.2                     # 泵消息，让 wndproc 真正处理 TaskbarCreated
    msg = wintypes.MSG()
    while time.time() < end:
        while user32.PeekMessageW(ctypes.byref(msg), None, 0, 0, 1):
            user32.TranslateMessage(ctypes.byref(msg))
            user32.DispatchMessageW(ctypes.byref(msg))
        time.sleep(0.05)
    shell32.Shell_NotifyIconW(NIM_DELETE, ctypes.byref(S.nid))
    user32.DestroyWindow(S.hwnd)
    print(f"TRAY SELFTEST OK adds={S.icon_adds} restored={S.restored}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
