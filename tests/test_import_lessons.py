from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path


class ImportLessonsTests(unittest.TestCase):
    def test_batch_import_is_idempotent_without_vectors(self):
        card = {
            "id": "import-test-card", "title": "导入测试", "category": "测试",
            "aliases": ["大白话测试"], "tags": ["导入"], "summary": "验证批量导入。",
            "steps": ["写入卡片", "重建索引"], "verification": "检索能命中。",
            "limitations": "测试卡。", "source": "test fixture",
            "status": "static-reviewed", "evidence": ["测试夹具由子进程执行并核对退出码与索引统计。"],
            "review": {"decision": "global", "counterargument": "这是隔离测试夹具，只用于验证导入契约，不进入真实库。", "dedup_queries": ["导入测试 批量幂等"]},
        }
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            spec = root / "cards.json"
            spec.write_text(json.dumps([card], ensure_ascii=False), encoding="utf-8")
            script = Path(__file__).resolve().parents[1] / "app" / "import_lessons.py"
            command = [sys.executable, str(script), str(spec), "--root", str(root / "kb"), "--no-vector"]
            environment = {**os.environ, "PYTHONIOENCODING": "utf-8"}
            first = subprocess.run(command, capture_output=True, text=True, encoding="utf-8", env=environment)
            self.assertEqual(first.returncode, 0, first.stdout + first.stderr)
            self.assertEqual(json.loads(first.stdout)["imported"], ["import-test-card"])
            second = subprocess.run(command, capture_output=True, text=True, encoding="utf-8", env=environment)
            self.assertEqual(second.returncode, 0, second.stdout + second.stderr)
            result = json.loads(second.stdout)
            self.assertEqual(result["skipped_existing"], ["import-test-card"])
            self.assertEqual(result["stats"]["notes"], 1)
            self.assertEqual(result["stats"]["vectors"], 0)


    def test_markdown_carries_type_and_rejects_unknown_type(self):
        sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "app"))
        import import_lessons

        card = {
            "id": "type-export-card", "title": "类型导出", "category": "测试",
            "aliases": ["类型导出"], "tags": ["类型"], "summary": "验证 type 进出 markdown。",
            "steps": ["写入卡片"], "verification": "frontmatter 带 type。",
            "limitations": "测试卡。", "source": "test fixture", "type": "procedure",
            "status": "static-reviewed", "evidence": ["夹具只验证导出契约。"],
            "review": {"decision": "global", "counterargument": "隔离夹具，不进真实库。", "dedup_queries": ["类型导出"]},
        }
        text = import_lessons.markdown(card)
        self.assertIn("type: procedure", text)

        card["type"] = "bogus"
        with self.assertRaises(ValueError):
            import_lessons.markdown(card)


if __name__ == "__main__":
    unittest.main()
