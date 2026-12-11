from __future__ import annotations

import importlib.util
import hashlib
import io
import json
import os
import shutil
import subprocess
import sys
import sqlite3
import tempfile
import unittest
import zipfile
from zipfile import ZipFile
from concurrent.futures import ThreadPoolExecutor
from contextlib import redirect_stdout, redirect_stderr
from unittest import mock
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
spec = importlib.util.spec_from_file_location("knowledge", ROOT / "app" / "knowledge.py")
knowledge = importlib.util.module_from_spec(spec)
spec.loader.exec_module(knowledge)

NOTE = """---
id: reverse-vbox-offline-iso
title: VirtualBox 断网虚拟机传文件：关机挂载工具 ISO
category: 逆向
aliases:
  - 虚拟机里面文件传不进去
  - 拖拽复制没反应
tags: [VirtualBox, ISO, 断网]
summary: 工具脚本做成 ISO，关机挂载，样本留在虚拟机。
status: verified
created: 2026-12-07
updated: 2026-12-07
source: "测试"
---

# 现象
键盘长文本输入出错，虚拟机保持断网。
"""


def make_note(root: Path, note_id: str, category: str = "测试", body: str = "内容", aliases: list[str] | None = None) -> Path:
    text = NOTE if note_id == "reverse-vbox-offline-iso" else f"""---
id: {note_id}
title: 标题 {note_id}
category: {category}
aliases:
""" + "".join(f"  - {alias}\n" for alias in (aliases or [note_id])) + f"""tags: [test]
summary: {note_id} 摘要
status: draft
created: 2026-12-07
updated: 2026-12-07
source: 测试
---

# 正文
{body}
"""
    path = root / "incoming" / f"{note_id}.md"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")
    return path


def put_note(kb, note_id: str, body: str = "内容", aliases: list[str] | None = None, category: str = "测试") -> Path:
    source = make_note(kb.root, note_id, category=category, body=body, aliases=aliases)
    note = knowledge.read_note(source)
    target = kb.notes_dir / note["category"] / f"{note_id}.md"
    target.parent.mkdir(parents=True, exist_ok=True)
    shutil.copyfile(source, target)
    return target


class SafeRenameTests(unittest.TestCase):
    """app.knowledge.safe_rename 的清理/重试/失败分支。"""

    def setUp(self) -> None:
        self.d = Path(tempfile.mkdtemp(prefix="safe-rename-"))

    def tearDown(self) -> None:
        shutil.rmtree(self.d, ignore_errors=True)

    def test_cleans_existing_dir_and_file(self) -> None:
        src = self.d / "src"
        src.mkdir()
        (src / "a.txt").write_text("x", encoding="utf-8")
        dst = self.d / "dst"
        dst.mkdir()
        (dst / "old.txt").write_text("y", encoding="utf-8")
        knowledge.safe_rename(src, dst)
        self.assertTrue(dst.is_dir())
        self.assertFalse((dst / "old.txt").exists())
        self.assertTrue((dst / "a.txt").exists())

        src2 = self.d / "s2"
        src2.write_text("n", encoding="utf-8")
        dst2 = self.d / "d2"
        dst2.write_text("o", encoding="utf-8")
        knowledge.safe_rename(src2, dst2)
        self.assertEqual(dst2.read_text(encoding="utf-8"), "n")

    def test_retries_then_succeeds(self) -> None:
        src = self.d / "s3"
        src.write_text("n", encoding="utf-8")
        dst = self.d / "d3"
        real = Path.rename
        calls = {"n": 0}

        def flaky(self_path, target):
            calls["n"] += 1
            if calls["n"] <= 2:
                raise FileExistsError("busy")
            return real(self_path, target)

        with mock.patch.object(Path, "rename", flaky):
            knowledge.safe_rename(src, dst, retries=5)
        self.assertEqual(dst.read_text(encoding="utf-8"), "n")
        self.assertEqual(calls["n"], 3)

    def test_exhaust_raises_last(self) -> None:
        src = self.d / "s4"
        src.write_text("n", encoding="utf-8")
        dst = self.d / "d4"
        with mock.patch.object(Path, "rename", side_effect=FileExistsError("busy")):
            with self.assertRaises(FileExistsError):
                knowledge.safe_rename(src, dst, retries=2)

    def test_zero_retries_wraps_oserror(self) -> None:
        src = self.d / "s5"
        src.write_text("n", encoding="utf-8")
        dst = self.d / "d5"
        with self.assertRaises(OSError) as cm:
            knowledge.safe_rename(src, dst, retries=0)
        self.assertIn("rename 失败", str(cm.exception))

    def test_fileexists_capped_at_five(self) -> None:
        src = self.d / "s6"
        src.write_text("n", encoding="utf-8")
        dst = self.d / "d6"
        calls = {"n": 0}

        def always_fe(self_path, target):
            calls["n"] += 1
            raise FileExistsError("busy")

        with mock.patch.object(Path, "rename", always_fe):
            with self.assertRaises(FileExistsError):
                knowledge.safe_rename(src, dst, retries=10)
        self.assertEqual(calls["n"], 5)   # FileExistsError 上限 5 次后 break，不会打满 retries


class SafeMkdirTests(unittest.TestCase):
    """app.knowledge.safe_mkdir 的竞态加固分支（Round 6 并发 restore 修复）。"""

    def setUp(self) -> None:
        self.d = Path(tempfile.mkdtemp(prefix="safe-mkdir-"))

    def tearDown(self) -> None:
        shutil.rmtree(self.d, ignore_errors=True)

    def test_creates_nested(self) -> None:
        p = self.d / "a" / "b" / "c"
        knowledge.safe_mkdir(p)
        self.assertTrue(p.is_dir())

    def test_existing_dir_ok(self) -> None:
        p = self.d / "exists"
        p.mkdir()
        knowledge.safe_mkdir(p)          # exist_ok 直接吞掉，正常返回
        self.assertTrue(p.is_dir())

    def test_file_at_path_retries_then_raises(self) -> None:
        p = self.d / "file.txt"
        p.write_text("x", encoding="utf-8")
        with self.assertRaises(FileExistsError):
            knowledge.safe_mkdir(p, retries=2)   # 路径被普通文件占住，重试耗尽后抛出

    def test_fileexists_but_is_dir_treated_ok(self) -> None:
        p = self.d / "dirrace"
        p.mkdir()
        with mock.patch.object(Path, "mkdir", side_effect=FileExistsError("race")):
            knowledge.safe_mkdir(p)      # 瞬态 183：复查 is_dir() 为真 → 视为成功
        self.assertTrue(p.is_dir())


class RestorePrepareWrapTests(unittest.TestCase):
    def test_prepare_oserror_becomes_knowledge_error(self) -> None:
        tmp = Path(tempfile.mkdtemp(prefix="restore-wrap-"))
        try:
            kb = knowledge.KnowledgeBase(tmp)
            with mock.patch.object(kb, "prepare", side_effect=OSError("boom")):
                with self.assertRaises(knowledge.KnowledgeError) as cm:
                    kb.restore_backup(Path(__file__))
            self.assertIn("准备恢复目录失败", str(cm.exception))
        finally:
            shutil.rmtree(tmp, ignore_errors=True)


class KnowledgeTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = Path(tempfile.mkdtemp(prefix="knowledge-test-"))
        self.kb = knowledge.KnowledgeBase(self.tmp)
        self.kb.prepare()
        (self.tmp / "app").mkdir(parents=True, exist_ok=True)
        shutil.copyfile(ROOT / "app" / "SKILL.md", self.tmp / "app" / "SKILL.md")
        shutil.copyfile(ROOT / "config.json", self.tmp / "config.json")

    def tearDown(self) -> None:
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_parse_and_alias_storage(self) -> None:
        path = self.tmp / "notes" / "逆向" / "a.md"
        path.parent.mkdir(parents=True)
        path.write_text(NOTE, encoding="utf-8")
        note = self.kb.collect()[0][1]
        self.assertEqual(note["id"], "reverse-vbox-offline-iso")
        self.assertIn("虚拟机里面文件传不进去", note["aliases"])

    def test_first_run_then_auto_reindex(self) -> None:
        put_note(self.kb, "reverse-vbox-offline-iso")
        results, warnings = self.kb.search("虚拟机里面文件弄不进去", use_vector=False)
        self.assertEqual(results and results[0]["id"], "reverse-vbox-offline-iso", str(warnings))
        path = self.kb.collect()[0][0]
        path.write_text(path.read_text(encoding="utf-8").replace("ISO", "光盘镜像"), encoding="utf-8")
        results, _ = self.kb.search("光盘镜像传不进去", use_vector=False)
        self.assertEqual(results and results[0]["id"], "reverse-vbox-offline-iso")

    def test_unrelated_query_has_no_match_without_vector(self) -> None:
        put_note(self.kb, "reverse-vbox-offline-iso")
        results, _ = self.kb.search("红烧排骨怎么收汁", use_vector=False)
        self.assertEqual(results, [])

    def test_lexical_min_score_is_configurable(self) -> None:
        # 默认 0.0：真实库实测门槛 14 会吞掉 4 条合法短查询（脱壳 加壳/轮询 焦点/提权 内核/撞库 代理池），
        # 而误命中卡的关键词分反而更高（手机电池掉电快=10.2 > 脱壳 加壳=2.5），绝对值分不开，所以默认不设门槛。
        self.kb.add(make_note(self.tmp, "weak-match-note", aliases=["手机"]), use_vector=False)
        self.kb.config["lexical_min_score"] = 0.0
        results, _ = self.kb.search("手机", use_vector=False)
        self.assertTrue(results)
        self.kb.config["lexical_min_score"] = 100.0
        results, _ = self.kb.search("手机", use_vector=False)
        self.assertEqual(results, [])

    def test_long_query_with_only_two_char_fragment_is_not_admitted(self) -> None:
        # 覆盖度通道的回归锁：长句里只蹭到一个 2 字碎片（手机电…→手机，2/7=0.286）低于 0.35，
        # 语义又没命中，就不该出卡。旧版按关键词绝对值放行，这条是真实库里的误命中样本。
        self.kb.add(make_note(self.tmp, "weak-match-note", aliases=["手机"]), use_vector=False)
        results, _ = self.kb.search("手机电池掉电快", use_vector=False)
        self.assertEqual(results, [])

    def test_unknown_english_topic_returns_nothing(self) -> None:
        # 真实库实测：hashcat / WAL / LanceDB / Excel 这类库里根本没有的概念，
        # 靠语义分也能混进不相干的卡（误命中 4 条）。整条屏蔽后误命中降到 1，命中率零损失。
        self.kb.add(make_note(self.tmp, "weak-match-note", aliases=["手机"]), use_vector=False)
        results, _ = self.kb.search("hashcat 用法", use_vector=False)
        self.assertEqual(results, [])

    def test_unknown_english_with_known_chinese_clue_still_searches(self) -> None:
        # 反向保护：查询里带未知英文词，但中文部分库里有区分度线索时不能整条屏蔽，
        # 否则"Excel 中文乱码"这种真实提问会被打死（CLUE_SIZE=4 的 4 字线索）。
        self.kb.add(make_note(self.tmp, "weak-match-note", aliases=["手机"], body="控制台中文乱码怎么办"),
                    use_vector=False)
        results, _ = self.kb.search("Excel 中文乱码", use_vector=False)
        self.assertTrue(results, "有中文线索时不该被判为超出范围")

    def test_english_token_matches_by_boundary_not_substring(self) -> None:
        # 真实 bug：`wer` 是 `powershell` 的子串。裸子串判断下，查 WER 时含 powershell
        # 的卡覆盖度也是 1.0，把真正的 WER 卡挤下去。改成 token 边界后部分命中只给折扣分。
        self.kb.add(make_note(self.tmp, "wer-note", body="wer 报告是 utf-16le 编码"), use_vector=False)
        self.kb.add(make_note(self.tmp, "ps-note", body="powershell 输出中文乱码"), use_vector=False)
        results, _ = self.kb.search("WER", limit=2, use_vector=False)
        self.assertEqual(results[0]["id"], "wer-note", "精确 token 命中必须排在词内子串前面")
        if len(results) > 1:
            self.assertLess(results[1]["coverage"], results[0]["coverage"],
                            "词内子串的覆盖度必须低于精确命中")

    def test_separator_variant_token_is_found(self) -> None:
        # 真实 bug：卡里写 `utf-16le`，用户查 `utf16le` 时关键词分为 0，
        # 覆盖度通道的 lexical>0 前置条件把整张卡挡掉，返回空结果。
        self.kb.add(make_note(self.tmp, "wer-note", body="wer 报告是 utf-16le 编码"), use_vector=False)
        results, _ = self.kb.search("utf16le", use_vector=False)
        self.assertEqual([item["id"] for item in results], ["wer-note"])

    def test_negative_limit_returns_empty_not_slice_trick(self) -> None:
        # results[:-1] 会静默丢掉最后一条并返回其余，调用方传 -1 既没报错也没拿到空。
        self.kb.add(make_note(self.tmp, "weak-match-note", aliases=["手机"]), use_vector=False)
        results, _ = self.kb.search("手机", limit=-1, use_vector=False)
        self.assertEqual(results, [], "limit 为负必须返回空，不能返回切片结果")

    def test_duplicate_id_rejected(self) -> None:
        first = make_note(self.tmp, "same-id")
        self.kb.add(first, use_vector=False)
        second = self.tmp / "notes" / "测试" / "other.md"
        shutil.copyfile(first, second)
        with self.assertRaises(knowledge.KnowledgeError) as ctx:
            self.kb.rebuild(use_vector=False)
        self.assertIn("重复 id", str(ctx.exception))

    def test_add_update_and_backup_previous(self) -> None:
        source = make_note(self.tmp, "demo-note", body="版本一")
        self.kb.add(source, use_vector=False)
        source.write_text(source.read_text(encoding="utf-8").replace("版本一", "版本二"), encoding="utf-8")
        self.kb.add(source, update=True, use_vector=False)
        _, raw = self.kb.show("demo-note")
        self.assertIn("版本二", raw)
        backups = list((self.tmp / "backups" / "notes").rglob("demo-note.md"))
        self.assertEqual(len(backups), 1)
        self.assertIn("版本一", backups[0].read_text(encoding="utf-8"))
        source.write_text(source.read_text(encoding="utf-8").replace("版本二", "版本三"), encoding="utf-8")
        with self.assertRaises(knowledge.KnowledgeError):
            self.kb.add(source, use_vector=False)

    def test_same_content_retry_is_idempotent(self) -> None:
        source = make_note(self.tmp, "retry-note")
        self.kb.add(source, use_vector=False)
        self.kb.add(source, use_vector=False)
        self.assertEqual(len(self.kb.collect()), 1)

    def test_sensitive_note_rejected_before_write(self) -> None:
        fake_key = "FAKE" + "_KEY_" + "1234567890" * 3
        source = make_note(self.tmp, "bad-secret", body='api_key = "' + fake_key + '"')
        with self.assertRaises(knowledge.KnowledgeError) as ctx:
            self.kb.add(source, use_vector=False)
        self.assertIn("密钥", str(ctx.exception))
        self.assertFalse((self.tmp / "notes" / "测试" / "bad-secret.md").exists())

    def test_malformed_note_reports_path(self) -> None:
        bad = self.tmp / "notes" / "测试" / "bad.md"
        bad.parent.mkdir(parents=True)
        bad.write_text("没有frontmatter", encoding="utf-8")
        with self.assertRaises(knowledge.KnowledgeError) as ctx:
            self.kb.rebuild(use_vector=False)
        self.assertIn(str(bad), str(ctx.exception))

    def test_relocation_keeps_relative_paths(self) -> None:
        source = make_note(self.tmp, "portable-note")
        self.kb.add(source, use_vector=False)
        moved_root = self.tmp / "moved"
        for name in ("notes", "app", "templates", "config.json"):
            source_path = self.tmp / name
            target = moved_root / name
            if source_path.is_dir():
                shutil.copytree(source_path, target)
            else:
                target.parent.mkdir(parents=True, exist_ok=True)
                shutil.copyfile(source_path, target)
        moved = knowledge.KnowledgeBase(moved_root)
        results, _ = moved.search("portable-note", use_vector=False)
        self.assertEqual(results and results[0]["id"], "portable-note")
        path, _ = moved.show("portable-note")
        self.assertTrue(path.is_file())

    def test_managed_global_block_is_idempotent(self) -> None:
        agents = self.tmp / "AGENTS.md"
        agents.write_text("原有规则第一行\n## 下载\n- 已有内容\n", encoding="utf-8")
        self.kb.register(agents_path=agents, skill_path=self.tmp / "skill" / "SKILL.md")
        first = agents.read_text(encoding="utf-8")
        self.kb.register(agents_path=agents, skill_path=self.tmp / "skill" / "SKILL.md")
        second = agents.read_text(encoding="utf-8")
        self.assertIn("原有规则第一行", second)
        self.assertEqual(second.count(knowledge.BEGIN), 1)
        self.assertEqual(first, second)
        skill = (self.tmp / "skill" / "SKILL.md").read_text(encoding="utf-8")
        self.assertNotIn("{{KNOWLEDGE_ROOT}}", skill)

    def test_register_keeps_agents_if_atomic_write_fails(self) -> None:
        agents = self.tmp / "AGENTS.md"
        agents.write_text("原有规则保持不变\n", encoding="utf-8")
        with mock.patch.object(knowledge.os, "replace", side_effect=OSError("simulated replace failure")):
            with self.assertRaises(OSError):
                self.kb.register(agents_path=agents, skill_path=self.tmp / "skill" / "SKILL.md")
        self.assertEqual(agents.read_text(encoding="utf-8"), "原有规则保持不变\n")

    def test_backup_contains_data_not_runtime(self) -> None:
        put_note(self.kb, "backup-note")
        self.kb.rebuild(use_vector=False)
        (self.tmp / "runtime" / "python").mkdir(parents=True, exist_ok=True)
        (self.tmp / "runtime" / "python" / "python.exe").write_text("dummy")
        zip_path = self.kb.backup()
        with zipfile.ZipFile(zip_path) as archive:
            names = set(archive.namelist())
        self.assertTrue(any(name.startswith("notes/") for name in names))
        self.assertFalse(any(name.startswith("runtime/") for name in names))
        self.assertFalse(any(name.startswith("index/") for name in names))

    def test_atomic_rebuild_leaves_no_tmp(self) -> None:
        put_note(self.kb, "atomic-note")
        self.kb.rebuild(use_vector=False)
        self.assertEqual(list((self.tmp / "index").glob("*.tmp")), [])
        con = sqlite3.connect(self.kb.db_path)
        self.assertEqual(con.execute("SELECT COUNT(*) FROM notes").fetchone()[0], 1)
        con.close()

    def test_restore_backup_merges_and_restores_older_version(self) -> None:
        put_note(self.kb, "restore-note", body="旧版本")
        self.kb.rebuild(use_vector=False)
        archive = self.kb.backup()
        put_note(self.kb, "restore-note", body="新版本")
        put_note(self.kb, "extra-note", body="恢复后继续保留")
        self.kb.rebuild(use_vector=False)
        result = self.kb.restore_backup(archive, use_vector=False, prefer_backup=True)
        _, restored = self.kb.show("restore-note")
        _, extra = self.kb.show("extra-note")
        self.assertIn("旧版本", restored)
        self.assertIn("恢复后继续保留", extra)
        self.assertGreater(result["restored_files"], 0)
        self.assertTrue(Path(result["pre_restore_backup"]).is_file())

    def test_restore_backup_rejects_path_traversal(self) -> None:
        bad = self.tmp / "bad.zip"
        with zipfile.ZipFile(bad, "w") as archive:
            archive.writestr("notes/evil.md", "x")
            archive.writestr("../escape.md", "x")
            archive.writestr("manifest.json", json.dumps({"files": {
                "notes/evil.md": {"sha256": hashlib.sha256(b"x").hexdigest()},
            }}))
        with self.assertRaises(knowledge.KnowledgeError) as ctx:
            self.kb.restore_backup(bad)
        self.assertIn("不允许的路径", str(ctx.exception))
        self.assertFalse((self.tmp.parent / "escape.md").exists())

    def test_restore_backup_rejects_backslash_traversal(self) -> None:
        bad = self.tmp / "backslash.zip"
        with zipfile.ZipFile(bad, "w") as archive:
            info = zipfile.ZipInfo("notes/placeholder.md")
            info.filename = "notes/..\\..\\escape.md"
            archive.writestr(info, "x")
        with self.assertRaises(knowledge.KnowledgeError):
            self.kb.restore_backup(bad, use_vector=False)
        self.assertFalse((self.tmp / "backups" / "escape.md").exists())

    @unittest.skipUnless(os.name == "nt", "Windows drive-letter paths only")
    def test_restore_backup_rejects_windows_drive_path(self) -> None:
        bad = self.tmp / "drive-path.zip"
        with zipfile.ZipFile(bad, "w") as archive:
            archive.writestr("notes/D:/escape-proof.txt", "OUTSIDE-STAGING-PROOF")
            archive.writestr("manifest.json", json.dumps({"files": {}}))
        with self.assertRaises(knowledge.KnowledgeError) as ctx:
            self.kb.restore_backup(bad, use_vector=False)
        self.assertIn("驱动器", str(ctx.exception))
        self.assertFalse((self.tmp / "escape-proof.txt").exists())

    def test_register_collapses_duplicate_managed_blocks(self) -> None:
        agents = self.tmp / "AGENTS.md"
        block = self.kb.global_block()
        agents.write_text(f"前文\n{block}\n中间规则\n{block}\n后文\n", encoding="utf-8")
        self.kb.register(agents_path=agents, skill_path=self.tmp / "skill" / "SKILL.md")
        result = agents.read_text(encoding="utf-8")
        self.assertEqual(result.count(knowledge.BEGIN), 1)
        for text in ("前文", "中间规则", "后文"):
            self.assertIn(text, result)

    def test_rebuild_rejects_secret_added_directly(self) -> None:
        target = put_note(self.kb, "manual-secret")
        fake_key = "FAKE" + "_KEY_" + "1234567890" * 3
        target.write_text(target.read_text(encoding="utf-8") + '\napi_key = "' + fake_key + '"\n', encoding="utf-8")
        with self.assertRaises(knowledge.KnowledgeError):
            self.kb.rebuild(use_vector=False)

    def test_ensure_index_backfills_missing_vectors(self) -> None:
        put_note(self.kb, "backfill-note")
        self.kb.rebuild(use_vector=False)

        class FakeModel:
            def embed(self, texts):
                return [[1.0, 0.0] for _ in texts]

        self.kb._model = FakeModel()
        self.kb.ensure_index(use_vector=True)
        con = sqlite3.connect(self.kb.db_path)
        embedding = con.execute("SELECT embedding FROM notes WHERE id='backfill-note'").fetchone()[0]
        con.close()
        self.assertIsNotNone(embedding)

    def test_word_in_every_note_cannot_pull_a_card(self) -> None:
        # 全库都出现的通用词（IDF≈0）不能单独把卡捞出来，否则“Excel 透视表怎么汇总”会命中无关卡
        for index in range(5):
            put_note(self.kb, f"common-{index}", body="汇总说明", aliases=[f"卡{index}"])
        self.kb.rebuild(use_vector=False)
        results, _ = self.kb.search("汇总 按月份", use_vector=False)
        self.assertEqual(results, [])

    def test_short_two_term_query_keeps_its_card(self) -> None:
        # 用户真实输入往往就两三个字，门槛不能把这种查询打成空结果
        for index in range(4):
            put_note(self.kb, f"filler-{index}", body="无关内容", aliases=[f"填充{index}"])
        put_note(self.kb, "polling-note", body="输入框焦点在页面刷新后丢失", aliases=["轮询", "焦点"])
        self.kb.rebuild(use_vector=False)
        results, _ = self.kb.search("轮询 焦点", use_vector=False)
        self.assertTrue(results)
        self.assertEqual(results[0]["id"], "polling-note")

    def test_semantic_only_hit_uses_semantic_threshold(self) -> None:
        import array
        self.kb.add(make_note(self.tmp, "semantic-close-note"), use_vector=False)
        self.kb.add(make_note(self.tmp, "semantic-far-note"), use_vector=False)
        con = sqlite3.connect(self.kb.db_path)
        con.execute("UPDATE notes SET embedding=? WHERE id='semantic-close-note'",
                    (array.array("f", [0.6, 0.8]).tobytes(),))
        con.execute("UPDATE notes SET embedding=? WHERE id='semantic-far-note'",
                    (array.array("f", [0.0, 1.0]).tobytes(),))
        con.commit()
        con.close()

        class FixedModel:
            def query_embed(self, texts):
                return [[1.0, 0.0] for _ in texts]

        self.kb._model = FixedModel()
        self.kb.config["semantic_min_score"] = 0.48
        results, _ = self.kb.search("完全不相关的说法", use_vector=True)
        self.assertIn("semantic-close-note", [item["id"] for item in results])
        self.kb.config["semantic_min_score"] = 0.99
        results, _ = self.kb.search("完全不相关的说法", use_vector=True)
        self.assertEqual(results, [])

    def test_search_falls_back_when_query_embedding_fails(self) -> None:
        put_note(self.kb, "fallback-note", aliases=["特别口语说法"])
        self.kb.rebuild(use_vector=False)

        class BrokenModel:
            def query_embed(self, texts):
                raise RuntimeError("inference failed")

        self.kb._model = BrokenModel()
        results, warnings = self.kb.search("特别口语说法", use_vector=True)
        self.assertEqual(results[0]["id"], "fallback-note")
        self.assertTrue(any("inference failed" in warning for warning in warnings))

    def test_rebuild_falls_back_when_note_embedding_fails(self) -> None:
        put_note(self.kb, "embed-failure-note")

        class BrokenModel:
            def embed(self, texts):
                raise RuntimeError("embedding failed")

        self.kb._model = BrokenModel()
        result = self.kb.rebuild(use_vector=True)
        self.assertIn("embedding failed", result["warning"])
        self.assertEqual(result["notes"], 1)

    def test_lexical_terms_filters_stop_words(self) -> None:
        terms = knowledge.lexical_terms("虚拟机怎么传文件？VirtualBox_ISO")
        self.assertIn("虚拟机", terms)
        self.assertIn("virtualbox_iso", terms)
        self.assertNotIn("怎么", terms)


    def test_restore_conflict_manifest_checksum_is_enforced(self) -> None:
        put_note(self.kb, "conflict-note", body="old")
        archive = self.kb.backup()
        put_note(self.kb, "conflict-note", body="newer")
        result = self.kb.restore_backup(archive, use_vector=False)
        target = self.kb.notes_dir / "测试" / "conflict-note.md"
        self.assertIn("newer", knowledge.read_note(target)["body"])
        self.assertEqual(result["newer_live_cards_kept"], 1)
        self.assertTrue(list((self.tmp / "backups" / "restore-conflicts").rglob("conflict-note.md")))

    def test_prefer_backup_overwrites_newer_card(self) -> None:
        put_note(self.kb, "rollback-note", body="old")
        archive = self.kb.backup()
        put_note(self.kb, "rollback-note", body="newer")
        self.kb.restore_backup(archive, use_vector=False, prefer_backup=True)
        target = self.kb.notes_dir / "测试" / "rollback-note.md"
        self.assertIn("old", knowledge.read_note(target)["body"])

    def test_restore_rejects_tampered_note(self) -> None:
        put_note(self.kb, "tamper-note")
        archive = self.kb.backup()
        tampered = self.tmp / "tampered.zip"
        with zipfile.ZipFile(archive) as original, zipfile.ZipFile(tampered, "w") as target:
            for info in original.infolist():
                data = original.read(info.filename)
                if info.filename == "notes/测试/tamper-note.md":
                    data = data.replace("内容".encode("utf-8"), "已篡改".encode("utf-8"))
                target.writestr(info, data)
        with self.assertRaisesRegex(knowledge.KnowledgeError, "校验失败"):
            self.kb.restore_backup(tampered, use_vector=False)

    def test_invalid_restore_preserves_live_library(self) -> None:
        put_note(self.kb, "stable-note")
        config_before = (self.tmp / "config.json").read_bytes()
        (self.tmp / "app" / "knowledge.py").write_text("original", encoding="utf-8")
        code_before = (self.tmp / "app" / "knowledge.py").read_bytes()
        archive = self.tmp / "invalid.zip"
        with ZipFile(archive, "w") as zf:
            zf.writestr("notes/Windows/bad.md", "---\nid: bad id\ntitle: x\n---\n")
            zf.writestr("config.json", '{"model":"changed"}')
            zf.writestr("app/knowledge.py", "broken")
        with self.assertRaises(knowledge.KnowledgeError):
            self.kb.restore_backup(archive, use_vector=False)
        self.assertEqual(config_before, (self.tmp / "config.json").read_bytes())
        self.assertEqual(code_before, (self.tmp / "app" / "knowledge.py").read_bytes())
        self.assertEqual(knowledge.read_note(self.kb.show("stable-note")[0])["title"], "标题 stable-note")

    def test_bad_note_does_not_block_search_show_or_stats(self) -> None:
        put_note(self.kb, "reverse-vbox-offline-iso")
        bad = self.tmp / "notes" / "Windows" / "bad.md"
        bad.parent.mkdir(parents=True, exist_ok=True)
        bad.write_text("---\nid: bad id\n---\n", encoding="utf-8")
        rows, warnings = self.kb.search("VirtualBox ISO", use_vector=False)
        self.assertEqual(rows[0]["id"], "reverse-vbox-offline-iso")
        self.assertTrue(any("bad.md" in item for item in warnings))
        self.assertEqual(knowledge.read_note(self.kb.show("reverse-vbox-offline-iso")[0])["category"], "逆向")
        self.assertIn("warnings", self.kb.stats())
        with self.assertRaises(knowledge.KnowledgeError):
            self.kb.rebuild(use_vector=False)

    def test_duplicate_id_other_category_is_rejected(self) -> None:
        put_note(self.kb, "same-id", category="逆向")
        other = make_note(self.tmp, "same-id", category="Windows", body="another")
        for update in (False, True):
            with self.assertRaises(knowledge.KnowledgeError):
                self.kb.add(other, update=update, use_vector=False)
        self.assertFalse((self.tmp / "notes" / "Windows" / "same-id.md").exists())

    def test_concurrent_adds_without_model(self) -> None:
        def add_one(index: int):
            source = make_note(self.tmp, f"parallel-{index}", body=f"parallel {index}")
            self.kb.add(source, use_vector=False)
        with ThreadPoolExecutor(max_workers=6) as pool:
            list(pool.map(add_one, range(12)))
        self.assertEqual(self.kb.stats()["notes"], 12)

    def test_concurrent_restore_backup_20_threads(self) -> None:
        """20 线程并发 import（restore_backup）不得因 rename 竞态 WinError 183 失败，数据无损。"""
        put_note(self.kb, "seed-note", body="原始种子卡片")
        archive = self.kb.backup(validate=False)
        errors: list[str] = []

        def worker(_index: int) -> None:
            try:
                kb = knowledge.KnowledgeBase(self.tmp)
                kb.restore_backup(archive, use_vector=False)
            except Exception as exc:  # noqa: BLE001 - 收集任何异常即为失败
                errors.append(f"{type(exc).__name__}: {exc}")

        with ThreadPoolExecutor(max_workers=20) as pool:
            list(pool.map(worker, range(20)))
        self.assertEqual(errors, [], f"并发 import 出现错误: {errors[:3]}")
        notes = self.kb.collect(strict=True)
        ids = [meta["id"] for _path, meta in notes]
        self.assertEqual(len(ids), len(set(ids)), f"出现重复 id: {ids}")
        self.assertIn("seed-note", ids, "种子卡片丢失")
        self.assertTrue(self.kb.doctor(), "并发 import 后 doctor 未通过")

    def test_note_text_does_not_include_json_field_syntax(self) -> None:
        row = {"title": "测试", "summary": "摘要", "aliases": '["大白话别名"]', "tags": '["标签"]', "body": "正文"}
        text = knowledge.note_text(row)
        self.assertNotIn('["', text)
        self.assertIn("大白话别名", text)
        self.assertIn("标签", text)

    def test_independent_processes_serialize_writes(self) -> None:
        child = '''import importlib.util, os, sys
from pathlib import Path
spec = importlib.util.spec_from_file_location("knowledge_child", os.environ["KNOWLEDGE_APP"])
module = importlib.util.module_from_spec(spec)
sys.modules[spec.name] = module
spec.loader.exec_module(module)
module.KnowledgeBase(Path(os.environ["KNOWLEDGE_ROOT"])).add(Path(os.environ["KNOWLEDGE_SRC"]), use_vector=False)
'''
        env = dict(os.environ, KNOWLEDGE_APP=str(ROOT / "app" / "knowledge.py"), KNOWLEDGE_ROOT=str(self.tmp), PYTHONUTF8="1")
        processes = []
        for i in range(6):
            source = make_note(self.tmp, f"process-{i}")
            processes.append(subprocess.Popen([sys.executable, "-c", child], env=dict(env, KNOWLEDGE_SRC=str(source)), stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, encoding="utf-8"))
        for process in processes:
            stdout, stderr = process.communicate(timeout=60)
            self.assertEqual(process.returncode, 0, stdout + stderr)
        self.assertEqual(self.kb.stats()["notes"], 6)
        self.assertTrue(self.kb.doctor())

    def test_restore_does_not_replace_app_or_config(self) -> None:
        put_note(self.kb, "old-note")
        archive = self.kb.backup()
        (self.tmp / "app" / "knowledge.py").write_text("local-code", encoding="utf-8")
        config_before = (self.tmp / "config.json").read_bytes()
        self.kb.restore_backup(archive, use_vector=False)
        self.assertEqual((self.tmp / "app" / "knowledge.py").read_text(encoding="utf-8"), "local-code")
        self.assertEqual((self.tmp / "config.json").read_bytes(), config_before)

    def test_restore_keeps_newer_existing_card(self) -> None:
        put_note(self.kb, "conflict-note", body="old")
        archive = self.kb.backup()
        put_note(self.kb, "conflict-note", body="newer")
        self.kb.restore_backup(archive, use_vector=False)
        target = self.kb.notes_dir / "测试" / "conflict-note.md"
        self.assertIn("newer", knowledge.read_note(target)["body"])
        self.assertTrue(list((self.tmp / "backups" / "restore-conflicts").rglob("conflict-note.md")))

    def test_restore_does_not_lose_concurrent_add(self) -> None:
        import threading
        put_note(self.kb, "base-note")
        archive = self.kb.backup()
        source = make_note(self.tmp, "concurrent-add", body="必须保留")
        snapshot_started = threading.Event()
        add_done = threading.Event()
        original_copytree = knowledge.shutil.copytree

        def copytree(src, dst, *args, **kwargs):
            if Path(src) == self.kb.notes_dir and Path(dst).parent.name == "merged":
                snapshot_started.set()
                add_done.wait(timeout=2)
            return original_copytree(src, dst, *args, **kwargs)

        with ThreadPoolExecutor(max_workers=1) as pool:
            with mock.patch.object(knowledge.shutil, "copytree", side_effect=copytree):
                future = pool.submit(self.kb.restore_backup, archive, False)
                self.assertTrue(snapshot_started.wait(timeout=5))
                try:
                    self.kb.add(source, use_vector=False)
                finally:
                    add_done.set()
                future.result(timeout=30)
        _, raw = self.kb.show("concurrent-add")
        self.assertIn("必须保留", raw)

    def test_long_note_tail_contributes_to_vector(self) -> None:
        class FakeModel:
            def __init__(self):
                self.seen = []
            def embed(self, texts):
                values = list(texts)
                self.seen.extend(values)
                return [[0.0, 1.0] if "TAIL_UNIQUE" in text else [1.0, 0.0] for text in values]
            def query_embed(self, texts):
                return [[0.0, 1.0] for _ in texts]
        fake = FakeModel()
        self.kb._model = fake
        self.kb.config["embedding_chunk_chars"] = 80
        self.kb.config["semantic_min_score"] = 0.99
        body = "开头说明。" * 30 + "\n尾部包含 TAIL_UNIQUE 标记。\n"
        source = make_note(self.tmp, "long-tail", body=body)
        self.kb.add(source, use_vector=True)
        rows, _ = self.kb.search("TAIL_UNIQUE", use_vector=True, auto_index=False)
        self.assertGreater(len(fake.seen), 1)
        self.assertGreater(rows[0]["semantic"], 0.99)

    def test_doctor_detects_skill_damage(self) -> None:
        home = self.tmp / "registration-home"
        self.kb.register(agents_path=home / ".dsh" / "AGENTS.md", skill_path=home / ".agents" / "skills" / "knowledge-first" / "SKILL.md")
        self.assertTrue(self.kb.doctor())
        (home / ".agents" / "skills" / "knowledge-first" / "SKILL.md").write_text("broken", encoding="utf-8")
        self.assertFalse(self.kb.doctor())

    def test_backup_rejects_sensitive_note(self) -> None:
        put_note(self.kb, "stable-note")
        note = self.tmp / "notes" / "Windows" / "secret.md"
        note.parent.mkdir(parents=True, exist_ok=True)
        note.write_text("---\nid: secret\ntitle: Secret\ncategory: Windows\n---\n-----BEGIN PRIVATE KEY-----", encoding="utf-8")
        with self.assertRaises(knowledge.KnowledgeError):
            self.kb.backup()

    def test_doctor_empty_root_is_non_destructive(self) -> None:
        empty = knowledge.KnowledgeBase(self.tmp / "empty")
        self.assertTrue(empty.doctor())
        db = empty.root / "index" / "experience.db"
        self.assertTrue(not db.exists() or db.stat().st_size > 0)

    def test_doctor_accepts_multiple_512d_vectors(self) -> None:
        class FakeModel:
            def embed(self, texts):
                return [[1.0] + [0.0] * 511 for _ in texts]
            def query_embed(self, texts):
                return [[1.0] + [0.0] * 511 for _ in texts]

        put_note(self.kb, "vector-a")
        put_note(self.kb, "vector-b")
        self.kb._model = FakeModel()
        self.kb.rebuild(use_vector=True)
        output = io.StringIO()
        with redirect_stdout(output):
            healthy = self.kb.doctor()
        self.assertTrue(healthy, output.getvalue())
        self.assertIn("[PASS] 向量数据", output.getvalue())

    def test_unicode_error_names_the_file(self) -> None:
        path = self.tmp / "notes" / "Windows" / "binary.md"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(b"\xff\xfe\x00")
        with self.assertRaisesRegex(knowledge.KnowledgeError, "binary.md"):
            knowledge.read_note(path)

    def test_config_supports_embedding_chunk_chars(self) -> None:
        self.kb.config["embedding_chunk_chars"] = 1200
        (self.tmp / "config.json").write_text(json.dumps(self.kb.config, ensure_ascii=False), encoding="utf-8")
        fresh = knowledge.KnowledgeBase(self.tmp)
        self.assertEqual(fresh.config["embedding_chunk_chars"], 1200)

    def test_unknown_config_key_is_preserved(self) -> None:
        raw = json.loads((self.tmp / "config.json").read_text(encoding="utf-8"))
        raw["semantic_min_score"] = 0.99
        raw["custom_flag"] = "keep"
        (self.tmp / "config.json").write_text(json.dumps(raw, ensure_ascii=False), encoding="utf-8")
        fresh = knowledge.KnowledgeBase(self.tmp)
        self.assertEqual(fresh.config["semantic_min_score"], 0.99)
        self.assertEqual(fresh.config["custom_flag"], "keep")
        path = self.tmp / "notes" / "Windows" / "binary.md"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(b"\xff\xfe\x00")
        with self.assertRaisesRegex(knowledge.KnowledgeError, "binary.md"):
            knowledge.read_note(path)

    def test_default_restore_restores_template(self) -> None:
        put_note(self.kb, "stable-note")
        template = self.tmp / "templates" / "experience.md"
        template.parent.mkdir(parents=True, exist_ok=True)
        template.write_text("OLD TEMPLATE", encoding="utf-8")
        archive = self.kb.backup()
        template.write_text("NEW TEMPLATE", encoding="utf-8")
        result = self.kb.restore_backup(archive, use_vector=False)
        self.assertEqual(template.read_text(encoding="utf-8"), "OLD TEMPLATE")
        self.assertEqual(result["newer_live_cards_kept"], 0)

    def test_backup_uses_write_lock(self) -> None:
        put_note(self.kb, "locked-backup")
        with mock.patch.object(self.kb, "write_lock", wraps=self.kb.write_lock) as lock:
            self.kb.backup()
        lock.assert_called_once_with()

    def test_backup_manifest_hashes_archived_bytes(self) -> None:
        target = put_note(self.kb, "snapshot-note", body="BEFORE")
        original_read_bytes = Path.read_bytes
        changed = False

        def read_and_change(path):
            nonlocal changed
            if path == target and not changed:
                target.write_text(target.read_text(encoding="utf-8").replace("BEFORE", "AFTER"), encoding="utf-8")
                changed = True
            return original_read_bytes(path)

        with mock.patch.object(Path, "read_bytes", new=read_and_change):
            archive_path = self.kb.backup()
        relative = target.relative_to(self.tmp).as_posix()
        with ZipFile(archive_path) as archive:
            body = archive.read(relative)
            manifest = json.loads(archive.read("manifest.json"))
        metadata = (manifest.get("files") or manifest.get("notes"))[relative]
        self.assertEqual(hashlib.sha256(body).hexdigest(), metadata["sha256"])
        self.kb.restore_backup(archive_path, use_vector=False, prefer_backup=True)

    def test_chunk_config_change_recomputes_vectors(self) -> None:
        class FakeModel:
            def __init__(self):
                self.calls = []
            def embed(self, texts):
                values = list(texts)
                self.calls.append(values)
                return [[1.0, 0.0] for _ in values]

        put_note(self.kb, "chunk-config", body="x" * 5000)
        fake = FakeModel()
        self.kb._model = fake
        self.kb.config["embedding_chunk_chars"] = 1200
        first = self.kb.rebuild(use_vector=True)
        self.kb.config["embedding_chunk_chars"] = 200
        warnings = self.kb.ensure_index(use_vector=True)
        self.assertEqual(len(fake.calls), 2)
        self.assertGreater(len(fake.calls[1]), len(fake.calls[0]))
        self.assertTrue(any("分块" in warning for warning in warnings), str(warnings))
        self.assertEqual(first["new_chunks"], len(fake.calls[0]))

    def test_doctor_migrated_copy_requests_reregistration(self) -> None:
        home = self.tmp / "old-home"
        self.kb.register(agents_path=home / ".dsh" / "AGENTS.md", skill_path=home / ".agents" / "skills" / "knowledge-first" / "SKILL.md")
        moved_root = self.tmp / "moved-copy"
        for name in ("app", "templates", "index"):
            shutil.copytree(self.tmp / name, moved_root / name, dirs_exist_ok=True)
        shutil.copyfile(self.tmp / "config.json", moved_root / "config.json")
        moved = knowledge.KnowledgeBase(moved_root)
        output = io.StringIO()
        with redirect_stdout(output):
            healthy = moved.doctor()
        self.assertFalse(healthy)
        self.assertIn("当前副本尚未注册", output.getvalue())
        self.assertIn("register", output.getvalue())
        registration_path = moved_root / "index" / "registration.json"
        legacy = json.loads(registration_path.read_text(encoding="utf-8"))
        legacy.pop("root")
        registration_path.write_text(json.dumps(legacy), encoding="utf-8")
        legacy_output = io.StringIO()
        with redirect_stdout(legacy_output):
            legacy_healthy = moved.doctor()
        self.assertFalse(legacy_healthy)
        self.assertIn("当前副本尚未注册", legacy_output.getvalue())
        self.assertIn("register", legacy_output.getvalue())

    def test_restore_rejects_case_insensitive_path_collisions(self) -> None:
        archive_path = self.tmp / "case-collision.zip"
        first = make_note(self.tmp, "case-one").read_bytes()
        second = make_note(self.tmp, "case-two").read_bytes()
        with ZipFile(archive_path, "w") as archive:
            archive.writestr("notes/a.md", first)
            archive.writestr("notes/A.md", second)
            archive.writestr("manifest.json", json.dumps({"files": {
                "notes/a.md": {"sha256": hashlib.sha256(first).hexdigest()},
            }}))
        with self.assertRaises(knowledge.KnowledgeError) as ctx:
            self.kb.restore_backup(archive_path, use_vector=False)
        self.assertIn("大小写", str(ctx.exception))

    def test_doctor_detects_sqlite_projection_corruption(self) -> None:
        put_note(self.kb, "projection-note", body="原始标题正文")
        self.kb.rebuild(use_vector=False)
        with sqlite3.connect(self.kb.db_path) as con:
            con.execute("UPDATE notes SET title='被篡改标题', body='被篡改正文'")
        output = io.StringIO()
        with redirect_stdout(output):
            healthy = self.kb.doctor()
        self.assertFalse(healthy)
        self.assertIn("[FAIL] 索引与Markdown一致", output.getvalue())

    def test_auto_index_repairs_sqlite_projection_corruption(self) -> None:
        put_note(self.kb, "projection-repair", body="原始正文")
        self.kb.rebuild(use_vector=False)
        con = sqlite3.connect(self.kb.db_path)
        try:
            with con:
                con.execute("UPDATE notes SET title='错误投影'")
        finally:
            con.close()
        with mock.patch.object(self.kb, "rebuild", wraps=self.kb.rebuild) as rebuild:
            self.kb.ensure_index(use_vector=False)
        # 审计 P0-2：读路径上的重建显式允许降级，失败时由 ensure_index 接住继续用旧索引。
        rebuild.assert_called_once_with(use_vector=False, strict=False, allow_degraded=True)
        with sqlite3.connect(self.kb.db_path) as con:
            title = con.execute("SELECT title FROM notes").fetchone()[0]
        self.assertEqual(title, "标题 projection-repair")

    def test_github_token_is_rejected_before_write(self) -> None:
        source = make_note(self.tmp, "github-token", body="ghp_" + "A" * 36)
        with self.assertRaises(knowledge.KnowledgeError):
            self.kb.add(source, use_vector=False)
        self.assertEqual(list(self.kb.notes_dir.rglob("*.md")), [])

    def test_long_metadata_does_not_dilute_every_body_chunk(self) -> None:
        long_alias = "别" * 1800
        tail = "结尾独特语句火星蓝莓协议"
        source = make_note(self.tmp, "long-metadata", body="开头内容\n\n" + tail, aliases=[long_alias])
        note = knowledge.read_note(source)
        chunks = knowledge.embedding_chunks(note, chunk_chars=200)
        self.assertTrue(any(long_alias[:100] in chunk for chunk in chunks))
        self.assertIn(tail, chunks[-1])
        self.assertNotIn(long_alias, chunks[-1])
        self.assertNotIn("aliases:", chunks[0])

    def test_aliases_do_not_dilute_body_embedding_chunks(self) -> None:
        base = knowledge.read_note(make_note(self.tmp, "chunk-compare"))
        short = knowledge.embedding_chunks({**base, "aliases": [f"alias-{i}" for i in range(100)]}, chunk_chars=200)
        long = knowledge.embedding_chunks({**base, "aliases": [f"alias-{i}" for i in range(101)]}, chunk_chars=200)
        self.assertEqual(short[-1], long[-1])
        self.assertNotIn("alias-0", short[-1])
        self.assertTrue(any("alias-0" in chunk for chunk in long))

    def test_invalid_backup_cli_returns_two_without_traceback(self) -> None:
        bad_zip = self.tmp / "broken.zip"
        bad_zip.write_bytes(b"not a zip")
        for archive in (bad_zip,):
            errors = io.StringIO()
            with mock.patch.object(knowledge, "ROOT", self.tmp), mock.patch.object(sys, "argv", ["knowledge.py", "restore-backup", str(archive), "--no-vector"]), redirect_stderr(errors):
                code = knowledge.main()
            self.assertEqual(code, 2)
            self.assertIn("ERROR:", errors.getvalue())
            self.assertNotIn("Traceback", errors.getvalue())
        bad_manifest = self.tmp / "bad-manifest.zip"
        with ZipFile(bad_manifest, "w") as archive:
            archive.writestr("manifest.json", "{")
        errors = io.StringIO()
        with mock.patch.object(knowledge, "ROOT", self.tmp), mock.patch.object(sys, "argv", ["knowledge.py", "restore-backup", str(bad_manifest), "--no-vector"]), redirect_stderr(errors):
            code = knowledge.main()
        self.assertEqual(code, 2)
        self.assertIn("ERROR:", errors.getvalue())
        self.assertNotIn("Traceback", errors.getvalue())

    def test_register_rolls_back_all_files_when_second_write_fails(self) -> None:
        agents = self.tmp / "home" / ".dsh" / "AGENTS.md"
        skill = self.tmp / "home" / ".agents" / "skills" / "knowledge-first" / "SKILL.md"
        registration = self.kb.root / "index" / "registration.json"
        agents.parent.mkdir(parents=True, exist_ok=True)
        skill.parent.mkdir(parents=True, exist_ok=True)
        agents.write_text("OLD AGENTS", encoding="utf-8")
        skill.write_text("OLD SKILL", encoding="utf-8")
        registration.write_text('{"old": true}', encoding="utf-8")
        real_write = knowledge.atomic_write_text
        failed = False

        def fail_agents_once(path, content):
            nonlocal failed
            if Path(path) == agents and not failed:
                failed = True
                raise PermissionError("simulated second write failure")
            return real_write(path, content)

        with mock.patch.object(knowledge, "atomic_write_text", new=fail_agents_once):
            with self.assertRaises(PermissionError):
                self.kb.register(agents_path=agents, skill_path=skill)
        self.assertEqual(skill.read_text(encoding="utf-8"), "OLD SKILL")
        self.assertEqual(agents.read_text(encoding="utf-8"), "OLD AGENTS")
        self.assertEqual(registration.read_text(encoding="utf-8"), '{"old": true}')


if __name__ == "__main__":
    unittest.main()
