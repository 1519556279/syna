"""入库门槛逐条验证：每个 raise 都要有测试盯着，否则门槛被改松了没人知道。"""
from __future__ import annotations

import contextlib
import importlib.util
import io
import json
import shutil
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "app"))
spec = importlib.util.spec_from_file_location("knowledge", ROOT / "app" / "knowledge.py")
knowledge = importlib.util.module_from_spec(spec)
spec.loader.exec_module(knowledge)
sys.modules["knowledge"] = knowledge

import capture_lessons  # noqa: E402
import import_lessons  # noqa: E402


def good_card(**overrides) -> dict:
    card = {
        "id": "gate-card", "title": "标题", "category": "测试", "aliases": ["别名"],
        "tags": ["t"], "summary": "摘要", "steps": ["步骤"], "verification": "验证方式",
        "limitations": "限制", "source": "D:/x/PROJECT-MEMORY.md", "status": "runtime-verified",
        "evidence": ["python -m unittest：1 项通过"],
        "review": {"decision": "global", "counterargument": "反方理由", "dedup_queries": ["查询"]},
    }
    card.update(overrides)
    return card


class ImportGateTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = Path(tempfile.mkdtemp(prefix="knowledge-gate-"))
        self.kb = knowledge.KnowledgeBase(self.tmp)
        self.kb.prepare()
        shutil.copyfile(ROOT / "config.json", self.tmp / "config.json")

    def tearDown(self) -> None:
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_markdown_rejects_each_missing_gate(self) -> None:
        cases = {
            "非对象": ("不是字典", "each lesson card must be an object"),
            "缺字段": ({"id": "x"}, "missing"),
            "id非法": (good_card(id="Bad_ID"), "id must be"),
            "字段空": (good_card(title="  "), "title must be a non-empty string"),
            "数组空": (good_card(aliases=[]), "aliases must be a non-empty string array"),
            "状态非法": (good_card(status="verified"), "status must be one of"),
            "证据空": (good_card(evidence=[]), "evidence must be a non-empty string array"),
            "审查缺": (good_card(review=None), "review.decision must be global"),
            "审查非global": (good_card(review={"decision": "project"}), "review.decision must be global"),
            "反方缺": (good_card(review={"decision": "global", "dedup_queries": ["q"]}), "counterargument"),
            "去重空": (good_card(review={"decision": "global", "counterargument": "理由", "dedup_queries": []}), "dedup_queries"),
        }
        for name, (card, message) in cases.items():
            with self.subTest(name=name), self.assertRaisesRegex(ValueError, message):
                import_lessons.markdown(card)

    def test_import_rejects_bad_root(self) -> None:
        with self.assertRaisesRegex(ValueError, "import root must be"):
            import_lessons.import_cards("不是列表", self.kb, use_vector=False)

    def test_import_rejects_duplicate_ids_in_batch(self) -> None:
        with self.assertRaisesRegex(ValueError, "duplicate id in import batch"):
            import_lessons.import_cards([good_card(), good_card()], self.kb, use_vector=False)
        self.assertFalse(list(self.kb.notes_dir.rglob("*.md")), "重复批次必须零写入")

    def test_import_skips_existing_and_blocks_category_change(self) -> None:
        import_lessons.import_cards([good_card()], self.kb, use_vector=False)
        result = import_lessons.import_cards([good_card()], self.kb, use_vector=False)
        self.assertEqual(result["skipped_existing"], ["gate-card"])
        self.assertEqual(result["imported"], [])
        with self.assertRaisesRegex(ValueError, "conflicting category"):
            import_lessons.import_cards([good_card(category="另一个")], self.kb, use_vector=False)
        with self.assertRaisesRegex(ValueError, "cannot change category"):
            import_lessons.import_cards([good_card(category="另一个")], self.kb, use_vector=False, update=True)

    def test_import_cli_main(self) -> None:
        source = self.tmp / "cards.json"
        source.write_text(json.dumps([good_card()], ensure_ascii=False), encoding="utf-8")
        with mock.patch.object(sys, "argv", ["import_lessons.py", str(source), "--root", str(self.tmp), "--no-vector"]), \
             contextlib.redirect_stdout(io.StringIO()) as out:
            self.assertEqual(import_lessons.main(), 0)
        self.assertIn("gate-card", out.getvalue())

    def test_capture_cli_main(self) -> None:
        source = self.tmp / "draft.json"
        source.write_text(json.dumps(good_card(), ensure_ascii=False), encoding="utf-8")
        with mock.patch.object(sys, "argv", ["capture_lessons.py", str(source), "--root", str(self.tmp)]), \
             contextlib.redirect_stdout(io.StringIO()) as out:
            self.assertEqual(capture_lessons.main(), 0)
        payload = json.loads(out.getvalue())
        self.assertEqual(payload["status"], "draft")
        self.assertFalse(payload["indexed"])
        self.assertFalse(list(self.kb.notes_dir.rglob("*.md")), "capture 不得直接入库")

    def test_capture_cli_rejects_non_object_root(self) -> None:
        source = self.tmp / "list.json"
        source.write_text("[1, 2]", encoding="utf-8")
        with mock.patch.object(sys, "argv", ["capture_lessons.py", str(source), "--root", str(self.tmp)]):
            with self.assertRaisesRegex(ValueError, "capture root must be one JSON object"):
                capture_lessons.main()

    def test_capture_rejects_missing_fields(self) -> None:
        with self.assertRaisesRegex(ValueError, "missing"):
            capture_lessons.stage_candidate({"id": "only-id"}, self.tmp, None)


if __name__ == "__main__":
    unittest.main(verbosity=2)
