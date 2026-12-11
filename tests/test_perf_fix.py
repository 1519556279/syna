"""性能修复回归：collect 进程内缓存（P1）与向量分批 embed（P2）。

覆盖点：
- 缓存命中不重解析；外部直接改 md 后 stat 立刻发现问题（不经 API）；
- 新增/删除/重复 id/缓存溢出/坏目录/坏文件等边界；
- optional_int_config 的环境变量与非法值分支；
- 分批 embed 的空 texts 降级、"模型没有返回任何向量" 抛错再降级。
"""
from __future__ import annotations

import os
import shutil
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
sys.path[:0] = [str(ROOT / "app"), str(ROOT / "runtime" / "packages")]

import knowledge as K  # noqa: E402

CARD = """---
id: {ident}
title: 卡片 {ident}
category: 并发
summary: 第 {ident} 号卡
status: documented
---

正文 {ident}：{body}
"""


def card(ident: str, body: str = "内容") -> str:
    return CARD.format(ident=ident, body=body)


class PerfFixTests(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="kb-perf-fix-"))
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.kb = K.KnowledgeBase(self.tmp)
        self.kb.prepare()
        self.addCleanup(self._reset_cache)
        K._COLLECT_CACHE.clear()
        # 固定 schema 摘要，跳过 inspect.getsource（mock 掉 embedding_chunks 时会让它炸）
        K._EMBEDDING_CHUNKS_SHA = "perf-fix-test"

    def _reset_cache(self):
        K._COLLECT_CACHE.clear()
        K._EMBEDDING_CHUNKS_SHA = None

    def _write(self, name: str, text: str) -> Path:
        path = self.kb.notes_dir / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")
        return path

    # ---------- P1 缓存 ----------
    def test_cache_hit_skips_reparse_and_detects_external_edit(self):
        path = self._write("a.md", card("aaa", "第一版"))
        self.kb.collect()
        with mock.patch.object(K, "read_note", wraps=K.read_note) as spy:
            self.kb.collect()
            self.kb.collect()
            self.assertEqual(spy.call_count, 0, "命中缓存时不应重解析")
        # 外部直接改文件（不经 API），签名变化必须被发现
        path.write_text(card("aaa", "第二版-更长的正文触发 size 变化"), encoding="utf-8")
        hits = [note for _, note in self.kb.collect()]
        self.assertIn("第二版", hits[0]["body"])

    def test_search_sees_external_edit_immediately(self):
        path = self._write("b.md", card("bbb", "旧内容"))
        self.kb.rebuild(use_vector=False)
        self.assertEqual(self.kb.search("旧内容", use_vector=False)[0][0]["id"], "bbb")
        self.assertEqual(self.kb.search("独特新词", use_vector=False)[0], [])
        path.write_text(card("bbb", "独特新词出现了"), encoding="utf-8")
        self.kb.rebuild(use_vector=False)
        self.assertEqual(self.kb.search("独特新词", use_vector=False)[0][0]["id"], "bbb")
        self.assertEqual(self.kb.search("旧内容", use_vector=False)[0], [])

    def test_added_and_deleted_files(self):
        a = self._write("a.md", card("aaa"))
        self.assertEqual([n["id"] for _, n in self.kb.collect()], ["aaa"])
        self._write("c.md", card("ccc"))
        self.assertEqual(sorted(n["id"] for _, n in self.kb.collect()), ["aaa", "ccc"])
        a.unlink()
        self.assertEqual([n["id"] for _, n in self.kb.collect()], ["ccc"])

    def test_add_puts_cache_entry(self):
        src = self.tmp / "src.md"
        src.write_text(card("ddd"), encoding="utf-8")
        dest = self.kb.add(src, use_vector=False)
        self.assertIn(self.kb._cache_key(dest), K._COLLECT_CACHE[self.kb._root_key()])

    def test_duplicate_id_on_cache_hit(self):
        a = self._write("a.md", card("dup"))
        b = self._write("b.md", card("dup"))
        self.kb.collect(strict=False)  # 预热：两张都进缓存（b 因重复被跳过，不入缓存）
        root_key, key_b = self.kb._root_key(), self.kb._cache_key(b)
        # 用 _scan_notes 的签名（与 collect 内部完全一致），否则 Windows 上
        # os.stat().st_ino 与 DirEntry.stat() 可能不等，命不中缓存分支
        sig = dict(self.kb._scan_notes())[b]
        K._COLLECT_CACHE[root_key][key_b] = (sig, K.read_note(a))
        warnings: list[str] = []
        result = self.kb.collect(strict=False, warnings=warnings)
        self.assertEqual([n["id"] for _, n in result], ["dup"])
        self.assertTrue(any("已跳过" in w and "重复 id" in w for w in warnings))
        with self.assertRaises(K.KnowledgeError):
            self.kb.collect(strict=True)

    def test_cache_put_creates_missing_root_bucket(self):
        target = self.kb.notes_dir / "n.md"
        target.write_text(card("nnn"), encoding="utf-8")
        note = K.read_note(target)
        self.assertNotIn(self.kb._root_key(), K._COLLECT_CACHE)
        self.kb._cache_put(target, note)
        self.assertIn(self.kb._cache_key(target), K._COLLECT_CACHE[self.kb._root_key()])

    def test_cache_put_stat_failure_invalidates(self):
        self.kb.collect()
        note = K.read_note(self._write("e.md", card("eee")))
        with mock.patch.object(K.os, "stat", side_effect=OSError("gone")):
            self.kb._cache_put(self.kb.notes_dir / "e.md", note)
        self.assertNotIn(self.kb._root_key(), K._COLLECT_CACHE)

    def test_bad_entries_are_skipped(self):
        real = self._write("ok.md", card("okay"))
        real_scandir = os.scandir

        class BadDirEntry:
            def __init__(self, path, name, dir_error, stat_error):
                self.path, self.name = path, name
                self._dir_error, self._stat_error = dir_error, stat_error

            def is_dir(self, follow_symlinks=True):
                if self._dir_error:
                    raise OSError("no access")
                return False

            def stat(self, follow_symlinks=True):
                if self._stat_error:
                    raise OSError("stat failed")
                return os.stat(self.path)

        notes_dir = self.kb.notes_dir

        def fake_scandir(path):
            if Path(path) == notes_dir:
                return iter([
                    BadDirEntry(str(notes_dir / "skip.txt"), "skip.txt", True, False),
                    BadDirEntry(str(notes_dir / "nostat.md"), "nostat.md", False, True),
                    BadDirEntry(str(real), "ok.md", False, False),
                ])
            return real_scandir(path)

        with mock.patch.object(K.os, "scandir", fake_scandir):
            got = [n["id"] for _, n in self.kb.collect(strict=False)]
        self.assertIn("okay", got)

    def test_unreadable_dir_is_ignored(self):
        real_scandir = os.scandir
        notes_dir = self.kb.notes_dir

        def fake_scandir(path):
            if Path(path) == notes_dir:
                raise OSError("blocked")
            return real_scandir(path)

        with mock.patch.object(K.os, "scandir", fake_scandir):
            self.assertEqual(self.kb.collect(), [])

    def test_cache_disabled_by_max_and_roots_overflow(self):
        self._write("f.md", card("fff"))
        old_max, old_roots = K._COLLECT_CACHE_MAX, K._COLLECT_CACHE_ROOTS_MAX
        try:
            K._COLLECT_CACHE_MAX = 0
            self.assertEqual(len(self.kb.collect()), 1)
            self.assertNotIn(self.kb._root_key(), K._COLLECT_CACHE)
        finally:
            K._COLLECT_CACHE_MAX = old_max
        try:
            K._COLLECT_CACHE_ROOTS_MAX = 0
            self.kb.collect()
            self.assertIn(self.kb._root_key(), K._COLLECT_CACHE)
            self.assertEqual(len(K._COLLECT_CACHE), 1)
        finally:
            K._COLLECT_CACHE_ROOTS_MAX = old_roots

    # ---------- 配置 ----------
    def test_optional_int_config(self):
        self.assertEqual(K.optional_int_config({}, "embedding_batch_size", 64, 1, 4096), 64)
        with mock.patch.dict(os.environ, {"EMBEDDING_BATCH_SIZE": "128"}):
            self.assertEqual(K.optional_int_config({}, "embedding_batch_size", 64, 1, 4096), 128)
        with mock.patch.dict(os.environ, {"EMBEDDING_BATCH_SIZE": "abc"}):
            with self.assertRaises(K.KnowledgeError):
                K.optional_int_config({}, "embedding_batch_size", 64, 1, 4096)
        self.assertEqual(self.kb.embedding_batch_size, 64)

    # ---------- P2 分批 embed ----------
    def test_empty_chunks_degrade_with_warning(self):
        (self.kb.notes_dir / "g.md").write_text(card("ggg"), encoding="utf-8")

        class FakeModel:
            def embed(self, texts):
                raise AssertionError("空分块不应调用模型")

        with mock.patch.object(self.kb, "load_model", lambda offline=True: FakeModel()), \
                mock.patch.object(K, "embedding_chunks", return_value=[]):
            stats = self.kb._rebuild(use_vector=True)
        self.assertEqual(stats["notes"], 1)
        self.assertEqual(stats["vectors"], 0)  # 降级为关键词索引，无向量
        self.assertTrue(any("降级" in w for w in stats["warnings"]), stats["warnings"])
        self.assertTrue(any("没有返回任何向量" in w for w in stats["warnings"]), stats["warnings"])

    def test_batching_splits_by_batch_size(self):
        names = [f"h{i}.md" for i in range(3)]
        for i, name in enumerate(names):
            (self.kb.notes_dir / name).write_text(card(f"hh{i}"), encoding="utf-8")
        calls: list[list[str]] = []

        class FakeModel:
            def embed(self, texts):
                import numpy as np
                calls.append(list(texts))
                return [np.full(8, float(len(t)), dtype="float32") for t in texts]

        self.kb.config["embedding_batch_size"] = 1
        with mock.patch.object(self.kb, "load_model", lambda offline=True: FakeModel()), \
                mock.patch.object(self.kb, "vectors", lambda items: list(items)):
            stats = self.kb._rebuild(use_vector=True)
        self.assertEqual(stats["vectors"], 3)
        self.assertEqual(len(calls), 3, "batch_size=1 时每张卡一批")

    def test_each_note_keeps_its_own_vector_across_batches(self):
        """分批写入必须按卡对齐：曾经 packed[note_id] 用错循环变量，整批卡都存成最后一张的向量。"""
        import sqlite3

        import numpy as np

        names = [f"v{i}.md" for i in range(5)]
        for i, name in enumerate(names):
            (self.kb.notes_dir / name).write_text(card(f"vv{i}", body=f"正文{i}"), encoding="utf-8")

        def fake_vector(text: str) -> "np.ndarray":
            seed = sum(ord(c) * (i + 1) for i, c in enumerate(text)) % 1000
            return np.array([seed, len(text) % 97, text.count("正"), 1.0], dtype="float32")

        class FakeModel:
            def embed(self, texts):
                return [fake_vector(t) for t in texts]

        self.kb.config["embedding_batch_size"] = 2
        with mock.patch.object(self.kb, "load_model", lambda offline=True: FakeModel()):
            stats = self.kb._rebuild(use_vector=True)
        self.assertEqual(stats["vectors"], 5)

        con = sqlite3.connect(self.kb.db_path)
        stored = {i: np.frombuffer(bytes(e), dtype="float32")
                  for i, e in con.execute("SELECT id, embedding FROM notes")}
        con.close()
        for i in range(5):
            chunks = K.embedding_chunks(K.read_note(self.kb.notes_dir / names[i]), self.kb.chunk_chars)
            expect = (self.kb.vectors([fake_vector(t) for t in chunks])[0]).astype("float32")
            self.assertTrue(np.array_equal(stored[f"vv{i}"], expect),
                            f"vv{i} 存了别的卡的向量: {stored[f'vv{i}']} != {expect}")


if __name__ == "__main__":
    unittest.main()
