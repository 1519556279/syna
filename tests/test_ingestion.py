from __future__ import annotations

import importlib.util
import json
import tempfile
import unittest
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "app"))

def load(name: str):
    spec = importlib.util.spec_from_file_location(name, ROOT / "app" / f"{name}.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module

importer = load("import_lessons")


def card() -> dict:
    return {
        "id": "runtime-lesson",
        "title": "一个经过反驳审查的运行时经验",
        "category": "测试",
        "aliases": ["这个具体报错怎么处理"],
        "tags": ["test"],
        "summary": "限定场景的可复用经验。",
        "steps": ["执行可复现步骤。"],
        "verification": "运行指定测试并记录退出码0。",
        "limitations": "仅适用于本文环境。",
        "source": "D:/project/PROJECT-MEMORY.md",
        "status": "runtime-verified",
        "evidence": ["python -m unittest：1项通过，退出码0"],
        "review": {
            "decision": "global",
            "counterargument": "若只是一次性项目配置则不应入库；本卡包含可复现故障与验证。",
            "dedup_queries": ["运行时经验 可复现故障"],
        },
    }


class IngestionTests(unittest.TestCase):
    def test_import_rejects_unreviewed_or_legacy_status(self) -> None:
        for status in (None, "draft", "verified", "project-decision"):
            candidate = card()
            if status is None:
                candidate.pop("status")
            else:
                candidate["status"] = status
            with self.subTest(status=status), self.assertRaisesRegex(ValueError, "status"):
                importer.markdown(candidate)

    def test_import_requires_evidence_and_counter_review(self) -> None:
        for field in ("evidence", "review"):
            candidate = card()
            candidate.pop(field)
            with self.subTest(field=field), self.assertRaises(ValueError):
                importer.markdown(candidate)
        candidate = card()
        candidate["review"]["counterargument"] = ""
        with self.assertRaisesRegex(ValueError, "counterargument"):
            importer.markdown(candidate)
        candidate = card()
        for queries in ([], ["   "]):
            candidate = card()
            candidate["review"]["dedup_queries"] = queries
            with self.subTest(queries=queries), self.assertRaisesRegex(ValueError, "dedup_queries"):
                importer.markdown(candidate)

    def test_import_writes_real_evidence_status_and_review(self) -> None:
        text = importer.markdown(card())
        self.assertIn("status: runtime-verified", text)
        self.assertNotIn("status: verified", text)
        self.assertIn("evidence:", text)
        self.assertIn('"counterargument":', text)

    def test_capture_stages_draft_without_indexing(self) -> None:
        capture = load("capture_lessons")
        with tempfile.TemporaryDirectory(prefix="knowledge-capture-test-") as temp:
            root = Path(temp)
            candidate = card()
            candidate.pop("status")
            candidate.pop("evidence")
            candidate.pop("review")
            path = capture.stage_candidate(candidate, root, Path("D:/project/PROJECT-MEMORY.md"))
            saved = json.loads(path.read_text(encoding="utf-8"))
            self.assertEqual(saved["status"], "draft")
            self.assertEqual(saved["review"]["decision"], "pending")
            self.assertEqual(saved["evidence"], [])
            self.assertIn("inbox", path.parts)
            self.assertFalse((root / "index" / "experience.db").exists())
            self.assertFalse(list((root / "notes").rglob("*.md")) if (root / "notes").exists() else [])

    def test_capture_rejects_sensitive_candidate(self) -> None:
        capture = load("capture_lessons")
        with tempfile.TemporaryDirectory(prefix="knowledge-capture-test-") as temp:
            candidate = card()
            candidate["summary"] = "误粘贴 sk-1234567890abcdefghijklmnop"
            with self.assertRaises(Exception):
                capture.stage_candidate(candidate, Path(temp))
    def test_single_reviewed_object_is_accepted(self) -> None:
        from knowledge import KnowledgeBase
        with tempfile.TemporaryDirectory(prefix="knowledge-import-test-") as temp:
            kb = KnowledgeBase(Path(temp))
            result = importer.import_cards(card(), kb, use_vector=False)
            self.assertEqual(result["imported"], ["runtime-lesson"])
            self.assertEqual(result["stats"]["notes"], 1)

    def test_reviewed_update_replaces_card_and_preserves_evidence(self) -> None:
        from knowledge import KnowledgeBase, read_note
        with tempfile.TemporaryDirectory(prefix="knowledge-import-test-") as temp:
            kb = KnowledgeBase(Path(temp))
            importer.import_cards(card(), kb, use_vector=False)
            changed = card()
            changed["summary"] = "更新后的结论"
            changed["evidence"] = ["更新后的真实测试"]
            importer.import_cards(changed, kb, use_vector=False, update=True)
            target = next((kb.root / "notes").rglob("runtime-lesson.md"))
            note = read_note(target)
            self.assertEqual(note["summary"], "更新后的结论")
            self.assertIn("更新后的真实测试", note["raw"])
            self.assertIn('"decision": "global"', note["raw"])
            self.assertIn("若只是一次性项目配置", note["raw"])

    def test_reviewed_update_preflights_missing_ids(self) -> None:
        from knowledge import KnowledgeBase
        with tempfile.TemporaryDirectory(prefix="knowledge-import-test-") as temp:
            kb = KnowledgeBase(Path(temp))
            existing, missing = card(), card()
            missing["id"] = "missing-update"
            importer.import_cards(existing, kb, use_vector=False)
            with self.assertRaisesRegex(ValueError, "missing-update"):
                importer.import_cards([existing, missing], kb, use_vector=False, update=True)
            self.assertFalse(list((kb.root / "notes").rglob("missing-update.md")))

    def test_malformed_cards_and_capture_versions_are_kept(self) -> None:
        from capture_lessons import stage_candidate
        with tempfile.TemporaryDirectory(prefix="knowledge-capture-test-") as temp:
            root = Path(temp)
            with self.assertRaises(ValueError):
                stage_candidate([], root)
            target = stage_candidate(card(), root)
            before = target.read_bytes()
            different = card()
            different["summary"] = "同名候选的新版本"
            second = stage_candidate(different, root)
            self.assertNotEqual(target, second)
            self.assertEqual(target.read_bytes(), before)
            self.assertIn("同名候选的新版本", second.read_text(encoding="utf-8"))

    def test_batch_preflight_rejects_before_any_write(self) -> None:
        self.assertTrue(hasattr(importer, "import_cards"), "import_cards API is required")
        from knowledge import KnowledgeBase
        with tempfile.TemporaryDirectory(prefix="knowledge-import-test-") as temp:
            root = Path(temp)
            invalid = card()
            invalid["id"] = "invalid-second-card"
            invalid["status"] = "draft"
            with self.assertRaisesRegex(ValueError, "status"):
                importer.import_cards([card(), invalid], KnowledgeBase(root), use_vector=False)
            self.assertFalse(list((root / "notes").rglob("*.md")) if (root / "notes").exists() else [])
            self.assertFalse((root / "index" / "experience.db").exists())

    def test_import_id_cannot_escape_staging(self) -> None:
        from knowledge import KnowledgeBase
        with tempfile.TemporaryDirectory(prefix="knowledge-import-test-") as temp:
            root = Path(temp)
            target = root / "outside.md"
            target.write_text("ORIGINAL", encoding="utf-8")
            malicious = card()
            malicious["id"] = str(target.with_suffix(""))
            with self.assertRaisesRegex(ValueError, "id"):
                importer.import_cards(malicious, KnowledgeBase(root / "kb"), use_vector=False)
            self.assertEqual(target.read_text(encoding="utf-8"), "ORIGINAL")

    def test_later_category_conflict_leaves_no_partial_batch(self) -> None:
        from knowledge import KnowledgeBase, read_note
        with tempfile.TemporaryDirectory(prefix="knowledge-import-test-") as temp:
            kb = KnowledgeBase(Path(temp))
            existing = card()
            importer.import_cards(existing, kb, use_vector=False)
            original = next((kb.root / "notes").rglob("runtime-lesson.md"))
            before = original.read_bytes()
            new_card = card()
            new_card["id"] = "new-before-conflict"
            conflict = card()
            conflict["category"] = "不同分类"
            with self.assertRaisesRegex(ValueError, "conflicting category"):
                importer.import_cards([new_card, conflict], kb, use_vector=False)
            self.assertEqual(original.read_bytes(), before)
            self.assertFalse(list((kb.root / "notes").rglob("new-before-conflict.md")))
            self.assertEqual(read_note(original)["summary"], card()["summary"])

    def test_sensitive_skipped_card_blocks_whole_batch(self) -> None:
        from knowledge import KnowledgeBase
        with tempfile.TemporaryDirectory(prefix="knowledge-import-test-") as temp:
            kb = KnowledgeBase(Path(temp))
            importer.import_cards(card(), kb, use_vector=False)
            first = card()
            first["id"] = "new-before-skipped-sensitive"
            skipped = card()
            skipped["summary"] = "api_key = \"" + "B" * 32 + "\""
            with self.assertRaisesRegex(Exception, "敏感|密钥"):
                importer.import_cards([first, skipped], kb, use_vector=False)
            self.assertFalse(list((kb.root / "notes").rglob("new-before-skipped-sensitive.md")))

    def test_field_type_errors_are_value_errors(self) -> None:
        from capture_lessons import stage_candidate
        from knowledge import KnowledgeBase
        with tempfile.TemporaryDirectory(prefix="knowledge-import-test-") as temp:
            root = Path(temp)
            invalid_status = card()
            invalid_status["status"] = []
            with self.assertRaisesRegex(ValueError, "status"):
                importer.import_cards(invalid_status, KnowledgeBase(root), use_vector=False)
            invalid_id = card()
            invalid_id["id"] = []
            with self.assertRaisesRegex(ValueError, "id"):
                stage_candidate(invalid_id, root)

    def test_sensitive_second_card_leaves_no_partial_batch(self) -> None:
        from knowledge import KnowledgeBase
        with tempfile.TemporaryDirectory(prefix="knowledge-import-test-") as temp:
            root = Path(temp)
            second = card()
            second["id"] = "sensitive-second"
            second["summary"] = "api_key = \"" + "A" * 32 + "\""
            with self.assertRaisesRegex(Exception, "敏感|密钥"):
                importer.import_cards([card(), second], KnowledgeBase(root), use_vector=False)
            self.assertFalse(list((root / "notes").rglob("*.md")) if (root / "notes").exists() else [])

    def test_cloud_access_key_is_rejected_before_capture_or_import(self) -> None:
        from capture_lessons import stage_candidate
        from knowledge import KnowledgeBase
        with tempfile.TemporaryDirectory(prefix="knowledge-import-test-") as temp:
            root = Path(temp)
            candidate = card()
            candidate["summary"] = "误贴云端凭据 " + "AKIA" + "A" * 16
            with self.assertRaisesRegex(Exception, "敏感|密钥"):
                stage_candidate(candidate, root)
            with self.assertRaisesRegex(Exception, "敏感|密钥"):
                importer.import_cards(candidate, KnowledgeBase(root), use_vector=False)
            self.assertFalse(list((root / "notes").rglob("*.md")) if (root / "notes").exists() else [])


if __name__ == "__main__":
    unittest.main()
