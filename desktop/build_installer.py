"""编译 Windows 安装程序（Inno Setup）。

用法：python desktop/build_installer.py [--version 0.2.1]
产物：dist/Syna-Setup-<version>.exe
"""
from __future__ import annotations

import argparse
import json
import os
import shutil
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
ISS = ROOT / "desktop" / "installer.iss"


def find_iscc() -> str:
    cand = [os.environ.get("ISCC", "")]
    for base in (r"C:\Program Files (x86)", r"C:\Program Files", r"D:\Program Files"):
        for ver in ("Inno Setup 6", "Inno Setup 5"):
            cand.append(os.path.join(base, ver, "ISCC.exe"))
    for p in cand:
        if p and Path(p).is_file():
            return p
    found = shutil.which("ISCC")
    if found:
        return found
    raise SystemExit("找不到 ISCC.exe：请安装 Inno Setup，或设置环境变量 ISCC")


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--version", default="")
    args = ap.parse_args()
    ver = args.version or json.loads(
        (ROOT / "desktop" / "version.json").read_text(encoding="utf-8"))["app_version"]
    if not (ROOT / "dist" / "MemoryBase" / "通感.exe").is_file():
        raise SystemExit("dist/MemoryBase 不完整：先运行 desktop/build_dist.py")
    iscc = find_iscc()
    print(f"ISCC: {iscc}")
    # Inno 6+ 是 Unicode 编译器，直接读 UTF-8；Inno 5 是 ANSI，必须转 GBK。
    banner = subprocess.run([iscc, "/?"], capture_output=True, text=True,
                            errors="ignore").stdout
    unicode_iscc = "Inno Setup 6" in banner or "Inno Setup 7" in banner
    tmp_iss = ROOT / "desktop" / "_installer_tmp.iss"
    tmp_isl = ROOT / "desktop" / "_installer_tmp.isl"
    try:
        text = ISS.read_text(encoding="utf-8").replace(
            'ChineseSimplified5.isl', tmp_isl.name)
        isl = (ROOT / "desktop" / "ChineseSimplified5.isl").read_text(encoding="utf-8")
        if unicode_iscc:
            tmp_isl.write_text(isl, encoding="utf-8-sig")
            tmp_iss.write_text(text, encoding="utf-8-sig")
        else:
            tmp_isl.write_bytes(isl.encode("gbk"))
            tmp_iss.write_bytes(text.encode("gbk"))
        subprocess.run([iscc, f"/DMyAppVersion={ver}", str(tmp_iss)], cwd=ROOT, check=True)
    finally:
        tmp_iss.unlink(missing_ok=True)
        tmp_isl.unlink(missing_ok=True)
    out = ROOT / "dist" / f"Syna-Setup-{ver}.exe"
    if not out.is_file():
        raise SystemExit(f"安装器未生成: {out}")
    print(f"安装器: {out}  {out.stat().st_size} bytes")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
