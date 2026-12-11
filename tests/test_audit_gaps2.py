"""覆盖率第二批：向量路径、恢复成功路径、注册回滚、深度自检。

第一批补的是错误分支；这批补的是"正常但少走"的路径——它们最容易在重构时静默坏掉。
"""
from __future__ import annotations

import importlib.util
import json
import hashlib
import shutil
import sqlite3
import sys
import tempfile
import unittest
import zipfile
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
spec = importlib.util.spec_from_file_location("knowledge", ROOT / "app" / "knowledge.py")
knowledge = importlib.util.module_from_spec(spec)
spec.loader.exec_module(knowledge)
sys.modules["knowledge"] = knowledge
np = __import__("numpy")  # knowledge.py 已把 runtime/packages 加入 sys.path，必须先导入它

CARD = """---
id: {id}
title: 标题 {id}
category: 测试
aliases: [别名]
tags: [test]
summary: 摘要
status: draft
created: 2026-12-07
updated: 2026-12-07
source: 测试
---

# 正文
内容 {id}
"""


def _zip_with_extra(path, name, data):
    """在既有备份 zip 上追加一个文件，并同步更新 manifest.json 的 sha256（去掉重复 manifest）。

    审计 P0-4 后恢复端要求每个导入文件在 manifest 里都有正确 sha256，直接 append 会让新文件
    既无 sha、又出现重复 manifest.json，所以这里整体重建一次。
    """
    with zipfile.ZipFile(path) as z:
        members = [(i.filename, z.read(i.filename)) for i in z.infolist() if not i.is_dir()]
    manifest = json.loads(dict(members)["manifest.json"])
    digest = hashlib.sha256(data).hexdigest()
    files = manifest.setdefault("files", {})
    files[name] = {**files.get(name, {}), "sha256": digest}
    notes = manifest.get("notes")
    if isinstance(notes, dict) and name.startswith("notes/"):
        notes[name] = {**notes.get(name, {}), "sha256": digest}
    with zipfile.ZipFile(path, "w") as z:
        for member_name, member_data in members:
            if member_name != "manifest.json":
                z.writestr(member_name, member_data)
        z.writestr(name, data)
        z.writestr("manifest.json", json.dumps(manifest, ensure_ascii=False))


class FakeModel:
    """假的本地向量模型：固定 512 维，只验证调用链不看语义。"""

    def __init__(self) -> None:
        self.calls = 0

    def embed(self, texts):
        self.calls += 1
        for text in texts:
            yield np.ones(512, dtype=np.float32) * (len(text) % 7 + 1)

    def query_embed(self, texts):
        return [np.ones(512, dtype=np.float32)]


class AuditGapTests2(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = Path(tempfile.mkdtemp(prefix="knowledge-gap2-"))
        self.kb = knowledge.KnowledgeBase(self.tmp)
        self.kb.prepare()
        shutil.copyfile(ROOT / "config.json", self.tmp / "config.json")
        (self.tmp / "app").mkdir(parents=True, exist_ok=True)
        shutil.copyfile(ROOT / "app" / "SKILL.md", self.tmp / "app" / "SKILL.md")

    def tearDown(self) -> None:
        shutil.rmtree(self.tmp, ignore_errors=True)

    def card(self, note_id: str = "gap2-card", body: str | None = None) -> Path:
        path = self.tmp / "incoming" / f"{note_id}.md"
        path.parent.mkdir(parents=True, exist_ok=True)
        text = CARD.format(id=note_id)
        if body:
            text = text.replace(f"内容 {note_id}", body)
        path.write_text(text, encoding="utf-8")
        return path

    def test_load_model_passes_local_files_only_when_offline(self) -> None:
        captured = {}

        class FakeTextEmbedding:
            def __init__(self, **kwargs):
                captured.update(kwargs)

        module = type(sys)("fastembed")
        module.TextEmbedding = FakeTextEmbedding
        with mock.patch.dict(sys.modules, {"fastembed": module}):
            self.kb.load_model(offline=True)
        self.assertIs(captured.get("local_files_only"), True, "离线模式必须传 local_files_only=True")
        self.assertEqual(captured["cache_dir"], str(self.tmp / "models" / "fastembed"))

    def test_rebuild_keeps_cached_embeddings_and_search_uses_them(self) -> None:
        self.kb.add(self.card("cache-a"), use_vector=False)
        self.kb.add(self.card("cache-b"), use_vector=False)
        model = FakeModel()
        with mock.patch.object(self.kb, "load_model", lambda offline=True: model):
            first = self.kb.rebuild(use_vector=True)
            self.assertEqual(first["vectors"], 2)
            calls_after_first = model.calls
            second = self.kb.rebuild(use_vector=True)
            self.assertEqual(second["vectors"], 2)
            self.assertEqual(model.calls, calls_after_first, "内容未变时不应重新生成向量")
            con = sqlite3.connect(self.kb.db_path)
            cached = con.execute("SELECT COUNT(*) FROM notes WHERE embedding IS NOT NULL").fetchone()[0]
            con.close()
            self.assertEqual(cached, 2)
            results, _ = self.kb.search("标题", limit=2, use_vector=True)
            self.assertTrue(results, "有向量时应能走语义通道返回结果")
            self.assertTrue(all(item["semantic"] > 0 for item in results))

    def test_add_wraps_copy_oserror(self) -> None:
        with mock.patch.object(knowledge.shutil, "copyfile", side_effect=OSError("磁盘已满")):
            with self.assertRaisesRegex(knowledge.KnowledgeError, "写入经验卡失败"):
                self.kb.add(self.card("copy-fail"), use_vector=False)

    def test_restore_rejects_casefold_conflict_inside_backup(self) -> None:
        archive = self.tmp / "backups" / "case.zip"
        archive.parent.mkdir(parents=True, exist_ok=True)
        with zipfile.ZipFile(archive, "w") as handle:
            handle.writestr("manifest.json", json.dumps({"files": {
                "notes/测试/Card.md": {"sha256": hashlib.sha256(CARD.format(id="card-a").encode()).hexdigest()},
                "notes/测试/card.md": {"sha256": hashlib.sha256(CARD.format(id="card-b").encode()).hexdigest()},
            }}))
            handle.writestr("notes/测试/Card.md", CARD.format(id="card-a"))
            handle.writestr("notes/测试/card.md", CARD.format(id="card-b"))
        with self.assertRaisesRegex(knowledge.KnowledgeError, "大小写冲突"):
            self.kb.restore_backup(archive, use_vector=False)

    def test_restore_success_merges_and_rebuilds(self) -> None:
        self.kb.add(self.card("live-only"), use_vector=False)
        archive = self.kb.backup()
        _zip_with_extra(archive, "notes/测试/from-backup.md", CARD.format(id="from-backup").encode("utf-8"))
        result = self.kb.restore_backup(archive, use_vector=False)
        self.assertGreaterEqual(result["restored_files"], 2)
        ids = {note["id"] for _, note in self.kb.collect()}
        self.assertTrue({"live-only", "from-backup"} <= ids, f"合并后应同时保留现有卡与备份卡: {ids}")
        self.assertEqual(result["index"]["notes"], len(ids))

    def test_register_rolls_back_all_written_files(self) -> None:
        agents = self.tmp / "AGENTS.md"
        agents.write_text("# 原有规则\n", encoding="utf-8")
        # skill_path 必须显式给临时路径：默认值指向真实用户的 ~/.agents/skills，
        # 测试会把真实 SKILL.md 覆盖成临时库根路径。
        skill = self.tmp / "home" / ".agents" / "skills" / "knowledge-first" / "SKILL.md"
        calls = {"n": 0}
        real = knowledge.atomic_write_text

        def flaky(path, text):
            calls["n"] += 1
            if calls["n"] == 3:
                raise OSError("模拟第三个文件写入失败")
            return real(path, text)

        with mock.patch.object(knowledge, "atomic_write_text", flaky):
            with self.assertRaises(OSError):
                self.kb.register(agents_path=agents, skill_path=skill)
        self.assertEqual(agents.read_text(encoding="utf-8"), "# 原有规则\n", "注册失败必须还原 AGENTS.md")
        self.assertFalse((self.tmp / "index" / "registration.json").exists(), "回滚应删除新建的 registration.json")

    def test_doctor_deep_reports_model_and_retrieval(self) -> None:
        self.kb.add(self.card("deep-card"), use_vector=False)
        model_dir = self.tmp / "models" / "fastembed" / "bge"
        model_dir.mkdir(parents=True, exist_ok=True)
        (model_dir / "model.onnx").write_bytes(b"fake")
        model = FakeModel()
        with mock.patch.object(self.kb, "load_model", lambda offline=True: model), \
             mock.patch.object(self.kb, "search", lambda *a, **k: ([], [])), \
             mock.patch("builtins.print"):
            ok = self.kb.doctor(deep=True)
        self.assertTrue(ok, "深度自检在假模型下也应全部通过")

    def test_search_skips_rows_without_embedding(self) -> None:
        self.kb.add(self.card("no-vec"), use_vector=False)
        model = FakeModel()
        with mock.patch.object(self.kb, "load_model", lambda offline=True: model):
            results, _ = self.kb.search("标题", use_vector=True)
        self.assertIsInstance(results, list, "缺向量的卡片应被跳过而不是报错")

    def test_add_cleans_temp_file_when_replace_fails(self) -> None:
        with mock.patch.object(knowledge.os, "replace", side_effect=OSError("占用中")):
            with self.assertRaisesRegex(knowledge.KnowledgeError, "写入经验卡失败"):
                self.kb.add(self.card("replace-fail"), use_vector=False)
        leftovers = list((self.tmp / "notes").rglob("*.tmp"))
        self.assertEqual(leftovers, [], f"失败的临时文件必须清掉: {leftovers}")

    def test_restore_rejects_casefold_conflict_with_live_library(self) -> None:
        self.kb.add(self.card("live-card"), use_vector=False)
        (self.kb.notes_dir / "测试" / "Live.md").write_text(CARD.format(id="upper"), encoding="utf-8")
        archive = self.tmp / "backups" / "live-case.zip"
        archive.parent.mkdir(parents=True, exist_ok=True)
        with zipfile.ZipFile(archive, "w") as handle:
            handle.writestr("manifest.json", json.dumps({"files": {
                "notes/测试/live.md": {"sha256": hashlib.sha256(CARD.format(id="lower").encode()).hexdigest()},
            }}))
            handle.writestr("notes/测试/live.md", CARD.format(id="lower"))
        with self.assertRaisesRegex(knowledge.KnowledgeError, "大小写冲突"):
            self.kb.restore_backup(archive, use_vector=False)

    def test_restore_creates_missing_area_and_rolls_back_on_error(self) -> None:
        shutil.rmtree(self.tmp / "templates", ignore_errors=True)
        archive = self.kb.backup()
        _zip_with_extra(archive, "notes/测试/new.md", CARD.format(id="new-card").encode("utf-8"))
        result = self.kb.restore_backup(archive, use_vector=False)
        self.assertTrue((self.tmp / "templates").exists(), "缺失的 templates 目录应被重建")
        self.assertEqual(result["index"]["notes"], 1)

        before = {path.name for path in self.kb.notes_dir.rglob("*.md")}
        with mock.patch.object(self.kb, "_rebuild", side_effect=knowledge.KnowledgeError("模拟重建失败")):
            with self.assertRaises(knowledge.KnowledgeError):
                self.kb.restore_backup(archive, use_vector=False)
        self.assertEqual({path.name for path in self.kb.notes_dir.rglob("*.md")}, before, "重建失败必须回滚到恢复前的卡片集合")

    def test_register_rollback_removes_new_registration_file(self) -> None:
        agents = self.tmp / "AGENTS.md"
        skill = self.tmp / "skills" / "knowledge-first" / "SKILL.md"  # 事先不存在，回滚时要删除
        agents.write_text("# 原有规则\n", encoding="utf-8")
        calls = {"n": 0}
        real = knowledge.atomic_write_text

        def flaky(path, text):
            calls["n"] += 1
            if calls["n"] == 2:
                raise OSError("模拟第二个文件写入失败")
            return real(path, text)

        with mock.patch.object(knowledge, "atomic_write_text", flaky):
            with self.assertRaises(OSError):
                self.kb.register(agents_path=agents, skill_path=skill)
        self.assertFalse(skill.exists(), "回滚必须删除新建的 Skill 文件")
        self.assertFalse((self.tmp / "index" / "registration.json").exists(), "回滚必须删除新建的 registration.json")
        self.assertEqual(agents.read_text(encoding="utf-8"), "# 原有规则\n")

    def test_doctor_reports_missing_dependency_and_hit(self) -> None:
        self.kb.add(self.card("reverse-vbox-offline-iso"), use_vector=False)
        model_dir = self.tmp / "models" / "fastembed" / "bge"
        model_dir.mkdir(parents=True, exist_ok=True)
        (model_dir / "model.onnx").write_bytes(b"fake")
        model = FakeModel()
        hit = [{"id": "reverse-vbox-offline-iso", "title": "虚拟光驱", "semantic": 0.7, "match": "semantic",
                "status": "documented", "updated": "2026-12-07", "summary": "摘要", "path": "notes/x.md"}]
        with mock.patch.object(self.kb, "load_model", lambda offline=True: model), \
             mock.patch.object(self.kb, "search", lambda query, **k: (hit if "虚拟机" in query else [], [])), \
             mock.patch("builtins.print"):
            self.assertTrue(self.kb.doctor(deep=True))
        with mock.patch("importlib.metadata.version", side_effect=Exception("未安装")), mock.patch("builtins.print"):
            self.kb.doctor(deep=False)


if __name__ == "__main__":
    unittest.main(verbosity=2)
