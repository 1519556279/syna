"""命令行输出与分发：print_search 的三种输出形态 + main() 的常用命令。"""
from __future__ import annotations

import contextlib
import importlib.util
import io
import shutil
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "app"))  # main() 内部会 import capture_lessons/import_lessons
spec = importlib.util.spec_from_file_location("knowledge", ROOT / "app" / "knowledge.py")
knowledge = importlib.util.module_from_spec(spec)
spec.loader.exec_module(knowledge)
sys.modules["knowledge"] = knowledge

CARD = """---
id: cli-card
title: 命令行卡片
category: 测试
aliases: [别名]
tags: [test]
summary: 摘要
status: documented
created: 2026-12-07
updated: 2026-12-07
source: 测试
---

# 正文
内容
"""

RESULT = {"id": "cli-card", "title": "命令行卡片", "match": "lexical+semantic", "semantic": 0.61,
          "status": "documented", "updated": "2026-12-07", "summary": "摘要", "path": "notes/测试/cli-card.md"}


class CliTests(unittest.TestCase):
    def test_print_search_json(self) -> None:
        buffer = io.StringIO()
        with contextlib.redirect_stdout(buffer):
            knowledge.print_search([RESULT], ["向量降级"], as_json=True)
        payload = __import__("json").loads(buffer.getvalue())
        self.assertEqual(payload["results"][0]["id"], "cli-card")
        self.assertEqual(payload["warnings"], ["向量降级"])

    def test_print_search_empty_and_warnings(self) -> None:
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            knowledge.print_search([], ["向量降级"], as_json=False)
        self.assertIn("未找到可靠匹配", out.getvalue())
        self.assertIn("警告: 向量降级", err.getvalue())

    def test_print_search_lists_results(self) -> None:
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            knowledge.print_search([RESULT], [], as_json=False)
        text = out.getvalue()
        self.assertIn("1. 命令行卡片  [cli-card]", text)
        self.assertIn("知识库.cmd show cli-card", text)


class MainDispatchTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = Path(tempfile.mkdtemp(prefix="knowledge-cli-"))
        kb = knowledge.KnowledgeBase(self.tmp)
        kb.prepare()
        shutil.copyfile(ROOT / "config.json", self.tmp / "config.json")
        source = self.tmp / "incoming" / "cli-card.md"
        source.parent.mkdir(parents=True, exist_ok=True)
        source.write_text(CARD, encoding="utf-8")
        kb.add(source, use_vector=False)
        self.root = mock.patch.object(knowledge, "ROOT", self.tmp)
        self.root.start()

    def tearDown(self) -> None:
        self.root.stop()
        shutil.rmtree(self.tmp, ignore_errors=True)

    def run_cli(self, *argv: str) -> tuple[int, str]:
        buffer, errors = io.StringIO(), io.StringIO()
        with mock.patch.object(sys, "argv", ["knowledge.py", *argv]), \
             contextlib.redirect_stdout(buffer), contextlib.redirect_stderr(errors):
            code = knowledge.main()
        self.stderr = errors.getvalue()
        return code, buffer.getvalue()

    def test_search_json_and_stats(self) -> None:
        code, output = self.run_cli("search", "命令行", "--json", "--no-vector")
        self.assertEqual(code, 0)
        self.assertIn("cli-card", output)
        code, output = self.run_cli("stats", "--no-vector")
        self.assertEqual(code, 0)
        self.assertIn('"notes": 1', output)

    def test_show_and_missing_show(self) -> None:
        code, output = self.run_cli("show", "cli-card")
        self.assertEqual(code, 0)
        self.assertIn("命令行卡片", output)
        code, _ = self.run_cli("show", "no-such-card")
        self.assertEqual(code, 2, "找不到卡片时 main() 应返回 2 而不是抛异常")

    def test_capture_requires_file(self) -> None:
        code, _ = self.run_cli("capture", "cli-card")
        self.assertEqual(code, 2, "capture 缺少 --file 时应返回 2 并提示")

    def test_capture_import_add_rebuild_dispatch(self) -> None:
        draft = self.tmp / "draft.json"
        draft.write_text(__import__("json").dumps({
            "id": "cli-new", "title": "新卡", "category": "测试", "aliases": ["别名"], "tags": ["t"],
            "summary": "摘要", "steps": ["步骤"], "verification": "验证", "limitations": "限制",
            "source": "D:/x/PROJECT-MEMORY.md", "status": "documented",
            "evidence": ["说明文档"], "review": {"decision": "global", "counterargument": "理由", "dedup_queries": ["q"]},
        }, ensure_ascii=False), encoding="utf-8")

        code, output = self.run_cli("capture", "--file", str(draft))
        self.assertEqual(code, 0)
        self.assertIn('"indexed": false', output)

        code, _ = self.run_cli("capture", "--file", str(self.tmp / "missing.json"))
        self.assertEqual(code, 2, "capture 文件不存在应返回 2")

        code, output = self.run_cli("import-reviewed", "--file", str(draft), "--no-vector")
        self.assertEqual(code, 0)
        self.assertIn("cli-new", output)

        code, _ = self.run_cli("import-reviewed", "--file", str(self.tmp / "missing.json"))
        self.assertEqual(code, 2)

        card = next((self.tmp / "notes").rglob("cli-new.md"), None)
        self.assertIsNotNone(card, "导入后应能在 notes 下找到卡片")
        code, output = self.run_cli("add", "--file", str(card), "--update", "--no-vector")
        self.assertEqual(code, 0, f"已存在的卡片加 --update 应成功；stderr={self.stderr}")

        code, _ = self.run_cli("add", "--file", str(self.tmp / "missing.md"))
        self.assertEqual(code, 2)

        code, output = self.run_cli("rebuild", "--no-vector")
        self.assertEqual(code, 0)
        self.assertIn('"notes"', output)

        code, _ = self.run_cli("doctor")
        self.assertIn(code, (0, 1), "doctor 只应返回 0 或 1")

    def test_backup_and_restore_dispatch(self) -> None:
        code, output = self.run_cli("backup")
        self.assertEqual(code, 0)
        archive = next((self.tmp / "backups").glob("*.zip"))
        self.assertIn(str(archive), output)

        code, _ = self.run_cli("restore-backup")
        self.assertEqual(code, 2, "缺备份路径时应返回 2")

        code, _ = self.run_cli("restore-backup", str(archive), "--no-vector")
        self.assertEqual(code, 0, f"恢复应成功；stderr={self.stderr}")

    def test_download_model_and_register_dispatch(self) -> None:
        class Fake:
            def query_embed(self, texts):
                import numpy as np
                return [np.ones(512, dtype=np.float32)]

        with mock.patch.object(knowledge.KnowledgeBase, "load_model", lambda self, offline=True: Fake()):
            code, output = self.run_cli("download-model")
        self.assertEqual(code, 0)
        self.assertIn("维度 512", output)

        with mock.patch.object(knowledge.KnowledgeBase, "register", lambda self: None):
            code, output = self.run_cli("register", "--no-vector")
        self.assertEqual(code, 0)
        self.assertIn('"notes"', output)


if __name__ == "__main__":
    unittest.main(verbosity=2)
