# -*- coding: utf-8 -*-
"""通感 Syna · 单文件启动器（包装层）。

只负责：定位同目录自带运行时的 pythonw.exe，拉起 desktop\\tray.py。
真正的引擎仍用自带运行时（不打包 numpy/fastembed 等第三方库）。

行为：
  * 正常模式：用 pythonw.exe 后台拉起 tray.py（CREATE_NO_WINDOW）后立即退出。
  * --selftest：改用 python.exe 前台跑 tray.py --selftest，透传退出码。
  * 找不到 pythonw：弹 MessageBox 提示重装，退出码 2。
"""
import ctypes
import os
import subprocess
import sys
from pathlib import Path

CREATE_NO_WINDOW = 0x08000000
RUNTIME_REL = Path("runtime") / "python" / "cpython-3.12-windows-x86_64-none"


def app_root() -> Path:
    """安装根：frozen(exe) 用 sys.argv[0] 所在目录；源码运行回退到项目根。"""
    if getattr(sys, "frozen", False):
        return Path(sys.argv[0]).resolve().parent
    return Path(__file__).resolve().parents[1]


def warn_missing() -> None:
    try:
        user32 = ctypes.windll.user32
        user32.MessageBoxW(0, "运行文件缺失，请重新解压发行包", "通感", 0x10)
    except Exception:
        pass


def main() -> int:
    root = app_root()
    py_dir = root / RUNTIME_REL
    pythonw = py_dir / "pythonw.exe"
    python = py_dir / "python.exe"
    tray = root / "desktop" / "tray.py"
    args = sys.argv[1:]

    if not pythonw.exists() or not tray.exists():
        warn_missing()
        return 2

    if "--selftest" in args:
        if not python.exists():
            warn_missing()
            return 2
        run = subprocess.run(
            [str(python), str(tray), "--selftest"],
            cwd=str(root),
            capture_output=True,
        )
        # windowed(frozen) 下 sys.stdout 为 None，直接写回底层 fd 以便 cmd/重定向捕获
        for fd, data in ((1, run.stdout), (2, run.stderr)):
            if data:
                try:
                    os.write(fd, data)
                except OSError:
                    pass
        return run.returncode

    flags = CREATE_NO_WINDOW if os.name == "nt" else 0
    subprocess.Popen(
        [str(pythonw), str(tray)] + args,
        cwd=str(root),
        creationflags=flags,
        close_fds=True,
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
