"""变异测试存活体回归（第三轮）：分块/向量变更、坏卡容错、恢复模板冲突与严格校验。

来源：`tests\\mutation.py --only knowledge` 第一轮重跑后仍存活的 61 个变异体里，
本文件钉住六个真缺口：`605 chunk_mismatch = False`、`620 chunk_chars != ...`、
`850 _rebuild(strict=False)`、`1001 area == "templates"`、`1007 collect(strict=True)`（该条实测难观察，见 PROJECT-MEMORY）。

306 字数限制的内层断言理由写在每个测试的 docstring 里，不写"测什么"。
"""
from __future__ import annotations

import importlib.util
import json
import hashlib
import shutil as shutil
import tempfile
import unittest
import zipfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
spec = importlib.util.spec_from_file_location("knowledge", ROOT / "app" / "knowledge.py")
knowledge = importlib.util.module_from_spec(spec)
spec.loader.exec_module(knowledge)

MINI = "---\nid: mini\ntitle: 迷你\ncategory: 测试\n---\n\n正文 mini\n"
BAD = "没有 frontmatter 的坏卡片\n"


class ChunkAndRestoreGapTests(unittest.TestCase):
    """每条测试的 docstring 都写清"改哪一处会让它变红"。"""

    def setUp(self) -> None:
        self.tmp = Path(tempfile.mkdtemp(prefix="gap-test-"))

    def tearDown(self) -> None:
        shutil.rmtree(self.tmp, ignore_errors=True)

    def note(self, name: str, text: str) -> Path:
        path = self.tmp / "incoming" / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")
        return path

    def test_chunk_change_is_detected(self) -> None:
        """改 605 `chunk_mismatch = False` 或 620 的 `!=` 会变红：分块参数从 1200 变 80 却不出警告。"""
        (self.tmp / "config.json").write_text(json.dumps({"embedding_chunk_chars": 1200}), encoding="utf-8")
        kb = knowledge.KnowledgeBase(self.tmp)
        kb.add(self.note("mini.md", MINI))
        kb.rebuild()
        (self.tmp / "config.json").write_text(json.dumps({"embedding_chunk_chars": 80}), encoding="utf-8")
        kb2 = knowledge.KnowledgeBase(self.tmp)
        self.assertTrue(any("分块参数" in w for w in kb2.ensure_index()))

    def test_unchanged_chunks_produce_no_warning(self) -> None:
        """改 605 `chunk_mismatch = True` 会变红：什么都没改也报"向量分块参数已变"。"""
        kb = knowledge.KnowledgeBase(self.tmp)
        kb.add(self.note("mini.md", MINI))
        kb.rebuild()
        self.assertFalse(any("分块参数" in w for w in kb.ensure_index()))

    def test_first_index_build_reports_no_chunk_change(self) -> None:
        """改 605 `chunk_mismatch = True` 会变红：库还没建索引就谎报"向量分块参数已变"。"""
        kb = knowledge.KnowledgeBase(self.tmp)
        kb.prepare()
        (self.tmp / "notes" / "测试").mkdir(parents=True, exist_ok=True)
        (self.tmp / "notes" / "测试" / "seed.md").write_text(MINI.replace("mini", "seed"), encoding="utf-8")
        self.assertFalse(any("分块参数" in w for w in kb.ensure_index()))

    def test_add_tolerates_bad_card_in_library(self) -> None:
        """改 850 的 `strict=False` 会变红：库里有坏卡时，add 一张好卡也被连坐拒绝。"""
        kb = knowledge.KnowledgeBase(self.tmp)
        kb.prepare()
        (self.tmp / "notes" / "bad.md").write_text(BAD, encoding="utf-8")
        self.assertTrue(kb.add(self.note("mini.md", MINI)).exists())

    def test_restore_differing_templates_is_a_conflict(self) -> None:
        """改 1001 的 `area == "templates"` 会变红：旧模板被静默覆盖，restore-conflicts 里没有留档。"""
        kb = knowledge.KnowledgeBase(self.tmp)
        kb.prepare()
        (self.tmp / "templates").mkdir(parents=True, exist_ok=True)
        (self.tmp / "templates" / "AGENTS.md").write_text("# 旧规则\n", encoding="utf-8")
        zip_path = self.tmp / "b.zip"
        with zipfile.ZipFile(zip_path, "w") as z:
            z.writestr("notes/seed.md", MINI.replace("mini", "seed"))
            z.writestr("templates/AGENTS.md", "# 新规则\n")
            z.writestr("manifest.json", json.dumps({"files": {
                "notes/seed.md": {"sha256": hashlib.sha256(MINI.replace("mini", "seed").encode("utf-8")).hexdigest()},
                "templates/AGENTS.md": {"sha256": hashlib.sha256("# 新规则\n".encode("utf-8")).hexdigest()},
            }}, ensure_ascii=False))
        kb.restore_backup(zip_path, prefer_backup=False)
        base = self.tmp / "backups" / "restore-conflicts"
        copied = [p for p in base.rglob("*") if p.is_file() and "templates" in p.parts] if base.exists() else []
        self.assertTrue(copied, "旧模板必须先存进 restore-conflicts")
        self.assertEqual(copied[0].read_text(encoding="utf-8"), "# 旧规则\n")

    def test_restore_rejects_bad_card_strictly(self) -> None:
        """改 1007 的 `collect(strict=True)` 会变红：备份里的坏卡被静默吞掉，恢复"成功"。"""
        kb = knowledge.KnowledgeBase(self.tmp)
        kb.prepare()
        zip_path = self.tmp / "b.zip"
        with zipfile.ZipFile(zip_path, "w") as z:
            z.writestr("notes/bad.md", BAD)
            z.writestr("manifest.json", json.dumps({"files": {
                "notes/bad.md": {"sha256": hashlib.sha256(BAD.encode("utf-8")).hexdigest()},
            }}, ensure_ascii=False))
        with self.assertRaises(knowledge.KnowledgeError):
            kb.restore_backup(zip_path, prefer_backup=False)


if __name__ == "__main__":
    unittest.main()
