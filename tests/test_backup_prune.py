"""QA round10 #7：backups/ 清理的保留策略单测（desktop/server.py:_prune_backup_archives）。

覆盖：
- 在途 _upload- / _restore- / _tmp- 临时 zip 即便备份数超限、且 mtime 最老，也永不被清理；
- 顶层 *.zip 超过 keep 时只保留最近 keep 个（按 mtime），最旧的被删除；
- README / 说明 / 非 zip / 子目录一律不动；
- 删除先经 .trash-<pid> 中转，删除失败只记日志、不抛异常、不影响主流程。

全部在临时 MB_ROOT 上跑，不读写生产数据。
"""
from __future__ import annotations

import os
import shutil
import sys
import tempfile
import time
import unittest
from pathlib import Path

CODE = Path(__file__).resolve().parent.parent
TMP = Path(tempfile.mkdtemp(prefix="mb-prune-"))
for sub in ("notes", "imports/inbox", "index", "backups", "downloads"):
    (TMP / sub).mkdir(parents=True, exist_ok=True)
if (CODE / "config.json").exists():
    shutil.copy(CODE / "config.json", TMP / "config.json")

os.environ["MB_ROOT"] = str(TMP)
os.environ["MB_DOWNLOADS"] = str(TMP / "downloads")
os.environ["MB_VERSION_FILE"] = str(TMP / "version.json")

sys.path.insert(0, str(CODE / "desktop"))

import server  # noqa: E402

BK = TMP / "backups"
RESERVED = ("_upload-", "_restore-", "_tmp-")


def _touch_zip(name: str, mtime: float) -> Path:
    p = BK / name
    p.write_bytes(b"PK\x05\x06" + b"\x00" * 18)
    os.utime(p, (mtime, mtime))
    return p


class PruneBackupArchivesTests(unittest.TestCase):
    def setUp(self):
        for p in BK.iterdir():
            if p.is_file():
                p.unlink()

    def test_inflight_temp_never_pruned(self):
        """在途 _upload/_restore/_tmp 临时包：即使 mtime 最老、数量超限也不能被清。"""
        base = time.time() - 10000
        for i in range(30):
            _touch_zip("knowledge-old-%02d.zip" % i, base + i)
        inflight = [
            _touch_zip("_upload-live.zip", base - 5000),
            _touch_zip("_restore-live.zip", base - 5001),
            _touch_zip("_tmp-live.zip", base - 5002),
        ]
        server._prune_backup_archives(TMP, keep=20)
        for p in inflight:
            self.assertTrue(p.exists(), "在途临时包被清理: %s" % p.name)
        normal = [p for p in BK.glob("*.zip")
                  if not p.name.startswith(RESERVED)]
        self.assertEqual(len(normal), 20, "普通 zip 未收敛到 20: %d" % len(normal))

    def test_keep_latest_20_by_mtime(self):
        """>20 个旧 zip 时只保留最近 20 个（按 mtime），最旧 5 个被删。"""
        base = time.time() - 10000
        paths = [_touch_zip("knowledge-%02d.zip" % i, base + i) for i in range(25)]
        server._prune_backup_archives(TMP, keep=20)
        remaining = sorted(p.name for p in BK.glob("knowledge-*.zip"))
        self.assertEqual(remaining, sorted(p.name for p in paths[5:]),
                         "保留集合不是最近 20 个: %s" % remaining)

    def test_non_zip_readme_and_subdir_untouched(self):
        """README / 说明 / 非 zip 文件 / 子目录（含其中的 zip）都不参与清理。"""
        base = time.time() - 10000
        for i in range(25):
            _touch_zip("knowledge-%02d.zip" % i, base + i)
        readme = BK / "README.md"
        readme.write_text("说明文件，禁止删除", encoding="utf-8")
        note = BK / "说明.txt"
        note.write_text("x", encoding="utf-8")
        sub = BK / "restore-conflicts"
        sub.mkdir(exist_ok=True)
        (sub / "inner.zip").write_bytes(b"PK")
        server._prune_backup_archives(TMP, keep=20)
        self.assertTrue(readme.exists(), "README 被删")
        self.assertTrue(note.exists(), "说明文件被删")
        self.assertTrue((sub / "inner.zip").exists(), "子目录内文件被删")

    def test_delete_failure_does_not_raise(self):
        """os.replace 中转失败只记警告：不抛异常，原文件保留，主流程不受影响。"""
        base = time.time() - 10000
        for i in range(25):
            _touch_zip("knowledge-%02d.zip" % i, base + i)
        orig = server.os.replace

        def _boom(src, dst):
            raise OSError("simulated replace failure")

        server.os.replace = _boom
        try:
            server._prune_backup_archives(TMP, keep=20)   # 不应抛
        finally:
            server.os.replace = orig
        self.assertEqual(len(list(BK.glob("knowledge-*.zip"))), 25,
                         "删除失败时原文件不应丢失")

    def test_trash_intermediate_cleaned(self):
        """上次删除残留的 .trash-* 文件会被顺手清掉，且不计入保留名额。"""
        base = time.time() - 10000
        for i in range(20):
            _touch_zip("knowledge-%02d.zip" % i, base + i)
        leftover = BK / ".trash-99999-knowledge-leftover.zip"
        leftover.write_bytes(b"PK")
        server._prune_backup_archives(TMP, keep=20)
        self.assertFalse(leftover.exists(), ".trash 残留未被清理")


if __name__ == "__main__":
    unittest.main()
