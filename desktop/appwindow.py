"""通感 Syna · 无边框应用窗口（pywebview + WebView2）

VS Code / Discord 那种形态：窗口本身没有系统 caption，标题栏由网页自绘。
Win10 22H2 上 DWM 不给 Edge --app 的 caption 上色（属性 35/34/36 返回
E_INVALIDARG），所以这里直接取消 caption，页面顶到窗口最上沿，没有分界线。

- 默认离屏（x/y = -3200），便于后台截图验证；--onscreen 走系统默认位置居中
- js_api 暴露 minimize() / toggle_max() / close()，供前端三个自绘按钮调用
- 启动最先做 DPI 感知（webview2.dpi_aware），125%/150% 不糊
- import webview 失败 → 退出码 3；缺 WebView2 运行时 → 退出码 4
  （均由调用方 tray.py / server.py 回退 Edge）

用法：
  pythonw appwindow.py --url http://127.0.0.1:8799/
  pythonw appwindow.py --url URL --onscreen
"""
from __future__ import annotations

import argparse
import ctypes
import sys
from pathlib import Path

EXIT_NO_WEBVIEW = 3
EXIT_NO_WEBVIEW2 = 4

_HERE = str(Path(__file__).resolve().parent)
if _HERE not in sys.path:
    sys.path.insert(0, _HERE)


class Api:
    """前端 window.pywebview.api 的宿主对象。"""

    def __init__(self):
        self._win = None
        self._max = False

    def minimize(self) -> bool:
        if not self._win:
            return False
        self._win.minimize()
        return True

    def toggle_max(self) -> bool:
        if not self._win:
            return False
        if self._max:
            self._win.restore()
        else:
            self._win.maximize()
        self._max = not self._max
        return self._max

    def close(self) -> bool:
        if not self._win:
            return False
        self._win.destroy()
        return True

    def open_external(self, url: str) -> bool:
        """只放行作者 GitHub 主页，避免页面被注入后变成任意跳板。"""
        if not str(url).startswith("https://github.com/1519556279"):
            return False
        import webbrowser
        return bool(webbrowser.open(url))


def main(argv=None) -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--url", required=True)
    ap.add_argument("--onscreen", action="store_true", help="正常可见启动（默认离屏）")
    ap.add_argument("--debug", action="store_true")
    a = ap.parse_args(argv)

    # DPI 感知必须在任何窗口/控件创建前设置（125%/150% 缩放不糊）
    try:
        import webview2
        webview2.dpi_aware()
        if not webview2.is_available():
            print("WEBVIEW2_MISSING", file=sys.stderr, flush=True)
            return EXIT_NO_WEBVIEW2
    except ImportError:
        pass

    try:
        import webview
    except Exception as e:  # pythonnet / .NET 缺失等
        print(f"pywebview unavailable: {type(e).__name__}: {e}", file=sys.stderr, flush=True)
        return EXIT_NO_WEBVIEW

    api = Api()
    kw = dict(
        width=1440, height=900, min_size=(980, 640),
        frameless=True, easy_drag=False,
        background_color="#0A0F16",
        text_select=True,
        js_api=api,
    )
    if not a.onscreen:
        kw.update(x=-3200, y=-3200)
    win = webview.create_window("通感", a.url, **kw)
    api._win = win

    def _on_shown():
        # 切到无边框时 WinForms 会按原客户区重算窗口尺寸（-16/-39px），显示后校正回目标尺寸
        try:
            win.resize(1440, 900)
        except Exception:
            pass
        # 任务栏/标题栏图标：默认会显示 pythonw 的 Python 图标，换成品牌图标
        try:
            hwnd = int(win.native.Handle.ToInt64())
            ico = str(Path(_HERE) / "tray.ico")
            hicon = ctypes.windll.user32.LoadImageW(0, ico, 1, 0, 0, 0x10 | 0x40)
            if hicon:
                ctypes.windll.user32.SendMessageW(hwnd, 0x80, 1, hicon)
                ctypes.windll.user32.SendMessageW(hwnd, 0x80, 0, hicon)
        except Exception:
            pass

    try:
        win.events.shown += _on_shown
    except Exception:
        pass

    try:
        ctypes.windll.shell32.SetCurrentProcessExplicitAppUserModelID("Syna.MemoryBase.Desktop")
    except Exception:
        pass

    # 无边框窗口的拖拽区：.drag-region 直接命中才拖（输入框/按钮不受影响）
    webview.settings["DRAG_REGION_SELECTOR"] = ".drag-region"
    webview.settings["DRAG_REGION_DIRECT_TARGET_ONLY"] = True

    webview.start(debug=a.debug, private_mode=False)
    return 0


if __name__ == "__main__":
    sys.exit(main())
