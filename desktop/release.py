"""发版：构建发行包、写 update.json，可选上传 GitHub Release。

用法：
  python desktop/release.py --repo 1519556279/syna
  python desktop/release.py --repo 1519556279/syna --upload
  python desktop/release.py --repo 1519556279/syna --upload --notes "修复 ..."

上传后记得把 update.json 提交到 main；客户端只读这个文件判断新版本。
"""
from __future__ import annotations

import argparse
import hashlib
import json
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
DIST = ROOT / "dist"


def sha256(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as f:
        for chunk in iter(lambda: f.read(1024 * 1024), b""):
            h.update(chunk)
    return h.hexdigest()


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--repo", required=True, help="owner/name，例如 1519556279/syna")
    ap.add_argument("--notes", default="", help="更新说明（写进 update.json 与 Release）")
    ap.add_argument("--no-build", action="store_true", help="跳过构建，直接用现有 zip")
    ap.add_argument("--no-installer", action="store_true", help="跳过 Setup.exe 编译")
    ap.add_argument("--upload", action="store_true", help="调用 gh release create 上传")
    ap.add_argument("--publish-dir", default="publish/syna",
                    help="公开仓库工作目录（会同步写一份 update.json）")
    args = ap.parse_args()

    ver = json.loads((ROOT / "desktop" / "version.json").read_text(encoding="utf-8"))["app_version"]
    if not args.no_build:
        subprocess.run([sys.executable, str(ROOT / "desktop" / "build_dist.py")], cwd=ROOT, check=True)
    setup = DIST / f"Syna-Setup-{ver}.exe"
    if not args.no_installer and not args.no_build:
        subprocess.run([sys.executable, str(ROOT / "desktop" / "build_installer.py"),
                        "--version", ver], cwd=ROOT, check=True)
    zpath = DIST / f"MemoryBase-{ver}-win64.zip"
    if not zpath.exists():
        print(f"缺少发行包: {zpath}", file=sys.stderr)
        return 2

    digest = sha256(zpath)
    url = f"https://github.com/{args.repo}/releases/download/v{ver}/{zpath.name}"
    manifest = {
        "version": ver,
        "url": url,
        "sha256": digest,
        "notes": args.notes or f"通感 {ver}",
    }
    body = json.dumps(manifest, ensure_ascii=False, indent=2) + "\n"
    (ROOT / "update.json").write_text(body, encoding="utf-8")
    pub = (ROOT / args.publish_dir).resolve()
    if pub.is_dir():
        (pub / "update.json").write_text(body, encoding="utf-8")
        print(f"update.json 已同步: {pub / 'update.json'}")
    print(f"update.json 已写入: {ROOT / 'update.json'}")
    print(json.dumps(manifest, ensure_ascii=False, indent=2))

    if args.upload:
        assets = [str(zpath)]
        if setup.is_file():
            assets.append(str(setup))
        exists = subprocess.run(
            ["gh", "release", "view", f"v{ver}", "--repo", args.repo],
            capture_output=True, text=True).returncode == 0
        if exists:
            cmd = ["gh", "release", "upload", f"v{ver}", *assets, "--repo", args.repo, "--clobber"]
        else:
            cmd = ["gh", "release", "create", f"v{ver}", *assets, "--repo", args.repo,
                   "--title", f"通感 Syna v{ver}", "--notes", manifest["notes"]]
        subprocess.run(cmd, cwd=ROOT, check=True)
        print("Release 已上传（zip 供自动更新，Setup.exe 供新用户安装）。")
        print("下一步：git add update.json && git commit && git push")

    return 0


if __name__ == "__main__":
    raise SystemExit(main())
