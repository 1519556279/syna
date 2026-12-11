"""QA-round1 核心项验收锁：P1-1 写路径吞吐、P1-2 词法强命中、P1-3 恢复校验、P2 重建错误。

全部在临时副本上跑，绝不碰真实索引。
P1-1 的 400 次并发写用例默认跳过（约 20s），用 KB_SLOW=1 打开：
    KB_SLOW=1 python -m unittest tests.test_audit_round1_p1
"""
from __future__ import annotations

import json
import os
import shutil
import sys
import tempfile
import threading
import time
import unittest
import zipfile
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
sys.path[:0] = [str(ROOT / "app"), str(ROOT / "runtime" / "packages")]

import knowledge as K  # noqa: E402
import scoring  # noqa: E402

SLOW = os.environ.get("KB_SLOW") == "1"

CARD = """---
id: {ident}
title: 并发卡 {ident}
category: 并发
summary: 第 {ident} 号并发写入卡
status: documented
---

正文 {ident}：批量并发写入测试。
"""


class TempLibrary(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="kb-round1-"))
        self.addCleanup(shutil.rmtree, self.tmp, True)
        shutil.copytree(ROOT / "notes", self.tmp / "notes")
        shutil.copytree(ROOT / "templates", self.tmp / "templates")
        shutil.copy2(ROOT / "config.json", self.tmp / "config.json")
        self.kb = K.KnowledgeBase(self.tmp)

    def write_card(self, ident: str) -> Path:
        path = self.tmp / "_src" / f"{ident}.md"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(CARD.format(ident=ident), encoding="utf-8")
        return path


class P12LexicalRanking(TempLibrary):
    def test_blend_merges_normalized_lexical_at_005(self):
        # 归一化 lexical 以 LEXICAL_WEIGHT=0.05 并入：(1-0.4-0.05)·0.5+0.4·1.0+0.05·0.9 = 0.72
        score = scoring.blend([1.0], [0.5], [True], 0.4, [90.0])[0]
        self.assertAlmostEqual(score, 0.72)
        # 不传 lex 时保持旧公式，外部调用与既有测试依赖这个默认值
        self.assertAlmostEqual(scoring.blend([1.0], [0.5], [True], 0.4)[0], 0.7)
        # 未准入的卡永远是 -1
        self.assertEqual(scoring.blend([1.0], [0.5], [False], 0.4, [90.0]), [-1.0])
        # lexical 上限归一化到 1，超长命中不会把分数顶穿
        self.assertAlmostEqual(scoring.blend([0.0], [0.0], [True], 0.0, [500.0])[0], 0.05)

    def test_strong_lexical_card_ranks_first(self):
        # 审计 P1-2 的复现用例：lexical=91.1 的 windows-powershell-utf8 必须压过
        # lexical=5.1 的 reverse-vbox-offline-iso（后者 sem 只高 0.015）。
        # 模型从真实库的 models/ 加载（临时库不复制 91MB 权重），向量照常算在临时库上。
        model = K.KnowledgeBase(ROOT).load_model(offline=True)
        with mock.patch.object(K.KnowledgeBase, "load_model", return_value=model):
            self.kb.rebuild(use_vector=True)
            results, _ = self.kb.search("AMSI bypass powershell", limit=3, auto_index=False)
        self.assertTrue(results, "该查询应至少返回一张卡")
        self.assertEqual(results[0]["id"], "windows-powershell-utf8")
        by_id = {item["id"]: item for item in results}
        if "reverse-vbox-offline-iso" in by_id:
            self.assertGreater(by_id["windows-powershell-utf8"]["lexical"],
                               by_id["reverse-vbox-offline-iso"]["lexical"] * 5)

    def test_out_of_scope_query_still_empty(self):
        self.kb.rebuild(use_vector=False)
        results, _ = self.kb.search("红烧排骨", limit=3, auto_index=False)
        self.assertEqual(results, [], "域外查询必须仍然 0 条")


class P13RestoreValidation(TempLibrary):
    def build(self, name: str, members: list[tuple[str, bytes]]) -> Path:
        path = self.tmp / "backups" / name
        path.parent.mkdir(parents=True, exist_ok=True)
        with zipfile.ZipFile(path, "w") as archive:
            for arc, data in members:
                archive.writestr(arc, data)
        return path

    def test_empty_zip_rejected_by_cli_with_nonzero_exit(self):
        archive = self.build("empty.zip", [])
        argv = ["knowledge", "restore-backup", str(archive), "--no-vector"]
        with mock.patch.object(sys, "argv", argv), mock.patch.object(K, "ROOT", self.tmp), \
                mock.patch("sys.stderr"):
            code = K.main()
        self.assertEqual(code, 2, "空包必须以非 0 退出码结束")

    def test_missing_manifest_rejected(self):
        archive = self.build("no-manifest.zip", [("notes/测试/a.md", CARD.format(ident="a").encode())])
        with self.assertRaisesRegex(K.KnowledgeError, "缺少 manifest.json"):
            self.kb.restore_backup(archive, use_vector=False)

    def test_invalid_manifest_json_is_wrapped(self):
        archive = self.build("bad-json.zip", [("manifest.json", b"{{{ not json"),
                                              ("notes/测试/a.md", CARD.format(ident="a").encode())])
        with self.assertRaisesRegex(K.KnowledgeError, "不是合法 JSON"):
            self.kb.restore_backup(archive, use_vector=False)

    def test_zero_restorable_files_rejected(self):
        archive = self.build("only-manifest.zip", [("manifest.json", json.dumps({"files": {}}).encode())])
        with self.assertRaisesRegex(K.KnowledgeError, "restored_files=0"):
            self.kb.restore_backup(archive, use_vector=False)

    def test_rejection_leaves_library_untouched(self):
        archive = self.build("empty2.zip", [])
        before = sorted(p.relative_to(self.tmp).as_posix() for p in self.tmp.rglob("*.md"))
        with self.assertRaises(K.KnowledgeError):
            self.kb.restore_backup(archive, use_vector=False)
        after = sorted(p.relative_to(self.tmp).as_posix() for p in self.tmp.rglob("*.md"))
        self.assertEqual(before, after)
        self.assertFalse(list((self.tmp / "backups").glob("restore-*")), "失败不应留下 staging 目录")


class P2RebuildErrors(TempLibrary):
    def test_readonly_index_reports_not_writable_not_busy(self):
        self.kb.rebuild(use_vector=False)
        os.chmod(self.kb.db_path, 0o444)
        self.addCleanup(os.chmod, self.kb.db_path, 0o666)
        with self.assertRaises(K.KnowledgeError) as ctx:
            self.kb.rebuild(use_vector=False)
        message = str(ctx.exception)
        self.assertIn("索引不可写", message)
        self.assertIn("旧索引已保留", message)
        self.assertNotIn("被其他进程占用", message, "只读库不该被报成占用")
        self.assertTrue(self.kb.db_path.exists(), "失败后旧索引必须还在")

    def test_disk_full_wrapped_as_readable_error(self):
        self.kb.rebuild(use_vector=False)
        before = self.kb.db_path.read_bytes()
        with mock.patch.object(K.os, "replace", side_effect=OSError(28, "No space left on device")):
            with self.assertRaises(K.KnowledgeError) as ctx:
                self.kb.rebuild(use_vector=False)
        self.assertIn("索引写入失败", str(ctx.exception))
        self.assertIn("旧索引已保留", str(ctx.exception))
        self.assertEqual(self.kb.db_path.read_bytes(), before, "失败不能破坏旧索引")

    def test_busy_message_kept_when_index_writable(self):
        # 可写库上的 PermissionError 仍然报"被其他进程占用"（Windows 换文件互斥）
        self.kb.rebuild(use_vector=False)
        with mock.patch.object(K.os, "replace", side_effect=PermissionError(13, "in use")):
            with self.assertRaises(K.KnowledgeError) as ctx:
                self.kb.rebuild(use_vector=False)
        self.assertIn("被其他进程占用", str(ctx.exception))


@unittest.skipUnless(SLOW, "并发回归约 20s，设 KB_SLOW=1 打开")
class P11Concurrency(TempLibrary):
    def test_400_writes_no_lock_timeout(self):
        self.kb.rebuild(use_vector=False)
        # 8 线程 × (25 add + 25 update) = 400 次写操作，与 QA 报告的复现规模一致。
        threads, per = 8, 25
        barrier = threading.Barrier(threads)
        failures: list[str] = []
        guard = threading.Lock()

        def worker(t: int) -> None:
            kb = K.KnowledgeBase(self.tmp)
            try:
                barrier.wait()
            except threading.BrokenBarrierError:
                pass
            for i in range(per):
                ident = f"conc-{t}-{i}"
                source = self.write_card(ident)
                try:
                    kb.add(source, use_vector=False)
                except Exception as exc:  # noqa: BLE001 - 任何异常都要计入失败
                    with guard:
                        failures.append(f"add {ident}: {type(exc).__name__}: {exc}")
                    continue
                source.write_text(CARD.format(ident=ident).replace("并发写入测试", "并发更新测试"),
                                  encoding="utf-8")
                try:
                    kb.add(source, update=True, use_vector=False)
                except Exception as exc:  # noqa: BLE001
                    with guard:
                        failures.append(f"update {ident}: {type(exc).__name__}: {exc}")

        started = time.perf_counter()
        workers = [threading.Thread(target=worker, args=(t,)) for t in range(threads)]
        for thread in workers:
            thread.start()
        for thread in workers:
            thread.join()
        elapsed = time.perf_counter() - started
        self.assertEqual(failures, [], f"并发写失败 {len(failures)} 次")
        self.assertLess(elapsed, 60, f"400 次写耗时 {elapsed:.1f}s，明显回退")
        notes = self.kb.collect(strict=True)
        self.assertEqual(len(notes), 58 + threads * per, "写丢卡或多出卡")
        indexed = self.kb.stats()["notes"]
        self.assertEqual(indexed, len(notes), "索引与 Markdown 数量不一致")


if __name__ == "__main__":
    unittest.main()


class P2BranchCoverage(TempLibrary):
    """补 P1-1/P1-3/P2 新增分支的直击覆盖（覆盖率闸门要求未申明缺口=0）。"""

    def test_precompute_vectors_returns_empty_when_model_yields_nothing(self) -> None:
        # knowledge.py:_precompute_vectors 的 `if not vectors: return {}`：
        # 模型返回空列表时不能抛，返回空 dict 交给 _rebuild 的降级路径。
        note = K.read_note(self.write_card("empty-vec"))
        fake = mock.Mock()
        fake.embed.return_value = []
        with mock.patch.object(self.kb, "load_model", return_value=fake):
            self.assertEqual(self.kb._precompute_vectors(note), {})

    def test_rebuild_permission_error_branch_is_wrapped(self) -> None:
        # knowledge.py rebuild() 的 `except PermissionError`：不是"被占用"，而是只读/权限。
        with mock.patch.object(self.kb, "_rebuild", side_effect=PermissionError(13, "denied")):
            with self.assertRaises(K.KnowledgeError) as ctx:
                self.kb.rebuild(use_vector=False)
        self.assertIn("索引不可写", str(ctx.exception))
        self.assertIn("旧索引已保留", str(ctx.exception))

    def test_rebuild_sqlite_error_branch_is_wrapped(self) -> None:
        # knowledge.py rebuild() 的 `except sqlite3.Error`：磁盘满/数据库错误要说人话。
        import sqlite3
        with mock.patch.object(self.kb, "_rebuild", side_effect=sqlite3.OperationalError("disk I/O error")):
            with self.assertRaises(K.KnowledgeError) as ctx:
                self.kb.rebuild(use_vector=False)
        self.assertIn("索引写入失败", str(ctx.exception))
        self.assertIn("旧索引已保留", str(ctx.exception))

    def test_read_note_oserror_on_plain_file_is_wrapped(self) -> None:
        # knowledge.py:244 `经验卡读取失败` 分支：文件存在但读不动（非目录）时也要可读报错。
        path = self.write_card("unreadable")
        with mock.patch.object(Path, "read_bytes", side_effect=OSError("boom")):
            with self.assertRaises(K.KnowledgeError) as ctx:
                K.read_note(path)
        self.assertIn("经验卡读取失败", str(ctx.exception))

    def test_note_cache_eviction_branch(self) -> None:
        # knowledge.py:304 `_NOTE_CACHE.clear()`：缓存满时清空而不是无限增长。
        with mock.patch.object(K, "_NOTE_CACHE_MAX", 0):
            K.read_note(self.write_card("cache-a"))
            K.read_note(self.write_card("cache-b"))
        self.assertEqual(len(K._NOTE_CACHE), 1)

    def test_sensitive_cache_clear_branch(self) -> None:
        # knowledge.py:185 `_SENSITIVE_OK.clear()`：记忆表满时清空。
        class FullSet(set):
            cleared = False

            def __len__(self) -> int:
                return 200000

            def clear(self) -> None:
                super().clear()
                FullSet.cleared = True

        note = K.read_note(self.write_card("sensitive-full"))
        with mock.patch.object(K, "_SENSITIVE_OK", FullSet()):
            K.check_sensitive_cached(note)
        self.assertTrue(FullSet.cleared)
