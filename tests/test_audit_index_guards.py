"""审计 P0-2 / P1-1 / P1-2 的验收锁（全部在临时副本上跑，绝不碰真实索引）。

P0-2 重建占用时 search 抛错 / 空转 5 秒  → ensure_index 捕获 KnowledgeError 降级用旧索引，
                                          os.replace 只重试 <=1s。
P1-1 stats 清空向量                      → stats() 只读，报 index_stale / pending_vectors。
P1-2 rebuild 0 向量仍成功                → 旧索引不替换、抛错、CLI 退出码非 0。
"""
from __future__ import annotations

import hashlib
import shutil
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
sys.path[:0] = [str(ROOT / "app"), str(ROOT / "runtime" / "packages")]

import knowledge as K  # noqa: E402


def digest(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


class TempLibrary(unittest.TestCase):
    """复制 notes + config + 索引到临时目录，测试只动副本。"""

    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="kb-guard-"))
        self.addCleanup(shutil.rmtree, self.tmp, True)
        shutil.copytree(ROOT / "notes", self.tmp / "notes")
        shutil.copy2(ROOT / "config.json", self.tmp / "config.json")
        (self.tmp / "index").mkdir()
        shutil.copy2(ROOT / "index" / "experience.db", self.tmp / "index" / "experience.db")
        self.kb = K.KnowledgeBase(self.tmp)


class StatsIsReadOnly(TempLibrary):
    def test_stats_never_rebuilds_and_reports_staleness(self):
        before = digest(self.kb.db_path)
        with mock.patch.object(K.KnowledgeBase, "rebuild",
                               side_effect=AssertionError("stats 触发了重建")):
            result = self.kb.stats()
        self.assertEqual(digest(self.kb.db_path), before, "stats 改写了索引")
        self.assertIn("index_stale", result)
        self.assertIn("pending_vectors", result)
        self.assertEqual(result["pending_vectors"], result["index_notes"] - result["index_vectors"])

    def test_chunk_param_change_keeps_vectors(self):
        # 审计 P1-1 的验收路径：改 chunk 参数 → stats → vectors 不变
        before = self.kb.stats()["vectors"]
        self.assertGreater(before, 0)
        raw = (self.tmp / "config.json").read_text(encoding="utf-8")
        changed = raw.replace('"embedding_chunk_chars": 1200', '"embedding_chunk_chars": 1201')
        self.assertNotEqual(raw, changed, "config.json 里没有 embedding_chunk_chars: 1200，需同步更新用例")
        (self.tmp / "config.json").write_text(changed, encoding="utf-8")
        kb2 = K.KnowledgeBase(self.tmp)
        after = kb2.stats()
        self.assertEqual(after["vectors"], before, "stats 把向量清掉了")
        self.assertTrue(after["index_stale"], "chunk 参数变了却没报 index_stale")


class LockedIndexDegrades(TempLibrary):
    def test_rebuild_gives_up_within_second_and_keeps_old_index(self):
        before = digest(self.kb.db_path)
        started = time.monotonic()
        with mock.patch("knowledge.os.replace", side_effect=PermissionError("locked")):
            with self.assertRaises(K.KnowledgeError) as ctx:
                self.kb.rebuild(use_vector=False)
        elapsed = time.monotonic() - started
        self.assertLess(elapsed, 2.0, f"os.replace 重试空转了 {elapsed:.1f}s")
        self.assertIn("旧索引已保留", str(ctx.exception))
        self.assertEqual(digest(self.kb.db_path), before)
        self.assertEqual(self.kb.existing_vector_count(), 58)

    def test_search_falls_back_to_old_index(self):
        # 模拟"重建时被占用"：ensure_index 必须接住并继续用旧索引
        self.kb.fingerprint = lambda notes: "stale-on-purpose"   # 强制 ensure_index 认为索引过期
        with mock.patch.object(K.KnowledgeBase, "_rebuild",
                               side_effect=K.KnowledgeError("索引被其他进程占用，旧索引已保留")):
            results, warnings = self.kb.search("U盘 复制 不进 虚拟机", limit=3,
                                               use_vector=False, auto_index=True)
        self.assertTrue(results, "占用时 search 返回空")
        self.assertTrue(any("旧索引" in w for w in warnings), warnings)


class DegradedRebuildRefused(TempLibrary):
    def test_zero_vectors_keeps_old_index(self):
        before = digest(self.kb.db_path)
        vectors = self.kb.existing_vector_count()
        self.assertGreater(vectors, 0)
        # cached_embeddings 清空 = 所有卡都"待生成向量"，此时模型不可用就是真实故障
        with mock.patch.object(K.KnowledgeBase, "cached_embeddings", return_value={}), \
             mock.patch.object(K.KnowledgeBase, "load_model", side_effect=OSError("模型不可用")):
            with self.assertRaises(K.KnowledgeError) as ctx:
                self.kb.rebuild(use_vector=True)
        self.assertIn("索引未替换", str(ctx.exception))
        self.assertEqual(digest(self.kb.db_path), before)
        self.assertEqual(self.kb.existing_vector_count(), vectors)

    def test_cli_exits_nonzero(self):
        before = digest(self.kb.db_path)
        argv = ["knowledge.py", "reindex"]
        with mock.patch.object(K.KnowledgeBase, "cached_embeddings", return_value={}), \
             mock.patch.object(K.KnowledgeBase, "load_model", side_effect=OSError("模型不可用")), \
             mock.patch.object(K, "ROOT", self.tmp), \
             mock.patch.object(sys, "argv", argv):
            code = K.main()
        self.assertNotEqual(code, 0, "模型不可用时 reindex 仍然返回成功")
        self.assertEqual(digest(self.kb.db_path), before)
        self.assertEqual(K.KnowledgeBase(self.tmp).existing_vector_count(), 58)


class CorruptIndexAndEmptyModel(TempLibrary):
    """覆盖降级路径：索引文件损坏、模型返回 0 向量、索引缺失时的 stats。"""

    def test_corrupt_index_degrades_to_keyword_search(self):
        self.kb.db_path.write_bytes(b"not a sqlite database at all")
        self.assertEqual(self.kb.existing_vector_count(), 0)   # 读不了就当 0，不抛
        results, warnings = self.kb.search("U盘 复制 不进 虚拟机", limit=3,
                                           use_vector=False, auto_index=True)
        self.assertTrue(results, "索引损坏时关键词检索应自动重建并出结果")
        # 旧库本身读不出向量（损坏），重建只能出纯关键词索引；关键是"读操作不炸"
        self.assertTrue(self.kb.db_path.exists())

    def test_model_returning_no_vectors_is_refused(self):
        class EmptyModel:
            def embed(self, texts):
                return []
            def query_embed(self, texts):
                return []
        before = digest(self.kb.db_path)
        with mock.patch.object(K.KnowledgeBase, "cached_embeddings", return_value={}), \
             mock.patch.object(K.KnowledgeBase, "load_model", return_value=EmptyModel()):
            with self.assertRaises(K.KnowledgeError) as ctx:
                self.kb.rebuild(use_vector=True)
        self.assertIn("索引未替换", str(ctx.exception))
        self.assertEqual(digest(self.kb.db_path), before)

    def test_stats_without_index(self):
        self.kb.db_path.unlink()
        result = self.kb.stats()
        self.assertTrue(result["index_stale"])
        self.assertEqual(result["vectors"], 0)
        self.assertEqual(result["index_notes"], 0)
        self.assertTrue(any("索引尚未建立" in w for w in result["warnings"]), result["warnings"])


class StatsNotesFromMarkdown(TempLibrary):
    """O2：notes 来自 Markdown 真源（立即正确），index_notes/index_vectors 是索引实际值（不动）。"""

    def _clone_note(self, new_id):
        import re as _re
        src = sorted((self.tmp / "notes").rglob("*.md"))[0]
        raw = src.read_text(encoding="utf-8")
        raw = _re.sub(r"^id:\s*.*$", f"id: {new_id}", raw, count=1, flags=_re.M)
        dst = self.tmp / "notes" / "StatsProbe" / f"{new_id}.md"
        dst.parent.mkdir(parents=True, exist_ok=True)
        dst.write_text(raw, encoding="utf-8")
        return dst

    def test_add_md_updates_notes_not_index(self):
        base = self.kb.stats()
        self.assertFalse(base["index_stale"], base)
        self.assertEqual(base["notes"], base["index_notes"])
        self._clone_note("stats-probe-add")
        s = self.kb.stats()
        self.assertEqual(s["notes"], base["notes"] + 1)          # 真源立即 +1
        self.assertEqual(s["index_notes"], base["index_notes"])  # 索引未变
        self.assertTrue(s["index_stale"])                        # 报陈旧

    def test_edit_md_marks_stale_notes_same(self):
        base = self.kb.stats()
        target = sorted((self.tmp / "notes").rglob("*.md"))[0]
        target.write_text(target.read_text(encoding="utf-8") + "\n\n<!-- edit -->\n", encoding="utf-8")
        s = self.kb.stats()
        self.assertEqual(s["notes"], base["notes"])
        self.assertEqual(s["index_notes"], base["index_notes"])
        self.assertTrue(s["index_stale"])

    def test_delete_md_updates_notes_not_index(self):
        base = self.kb.stats()
        victim = sorted((self.tmp / "notes").rglob("*.md"))[-1]
        victim.unlink()
        s = self.kb.stats()
        self.assertEqual(s["notes"], base["notes"] - 1)
        self.assertEqual(s["index_notes"], base["index_notes"])
        self.assertTrue(s["index_stale"])


if __name__ == "__main__":
    unittest.main()