"""变异测试存活体回归（第二轮）：专攻"代码被改坏、测试却全绿"的位置。

来源：`tests\\mutation.py --only knowledge`（250 个变异体，存活 61 个）。
第一轮 `test_mutation_survivors.py` 已钉住边界值、口令、摘要回退；
本文件补第二轮里真实会变行为的那批：字段裁决的饱和门槛、stats 待算向量、
恢复子目录、代码跳过标记、manifest/注册文件中文不转义、register 更新备份、
路径越界（`..` 混在 notes 里）、doctor 的六个 FAIL 分支、CLI `--json` 中文不转义。

每条测试的 docstring 都写清"改哪一处会让它变红"，不写"测什么"。
"""
from __future__ import annotations

import importlib.util
import io
import json
import hashlib
import shutil
import sqlite3 as sqlite3
import struct
import subprocess
import sys
import tempfile
import unittest
import zipfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
spec = importlib.util.spec_from_file_location("knowledge", ROOT / "app" / "knowledge.py")
knowledge = importlib.util.module_from_spec(spec)
spec.loader.exec_module(knowledge)

import contextlib

MINIMAL = """---
id: mini
title: 最简卡
category: 测试
summary: 摘要句
---

正文内容
"""


class TempBase(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = Path(tempfile.mkdtemp(prefix="mutation-survivor2-"))
        self.kb = knowledge.KnowledgeBase(self.tmp)
        self.kb.prepare()
        shutil.copyfile(ROOT / "config.json", self.tmp / "config.json")
        (self.tmp / "app").mkdir(parents=True, exist_ok=True)
        shutil.copyfile(ROOT / "app" / "SKILL.md", self.tmp / "app" / "SKILL.md")

    def tearDown(self) -> None:
        shutil.rmtree(self.tmp, ignore_errors=True)

    def write(self, name: str, text: str) -> Path:
        path = self.tmp / "incoming" / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")
        return path

    def build_zip(self, entries: list[tuple[str, bytes]], manifest: dict | None = None) -> Path:
        path = self.tmp / "b.zip"
        # 审计 P0-4：恢复端要求每个文件在 manifest 里都有正确 sha256，默认 manifest 带上它，
        # 让用例继续验证真正想验证的分支（子目录、代码跳过等）。
        manifest = manifest if manifest is not None else {
            "files": {name: {"sha256": hashlib.sha256(data).hexdigest()}
                      for name, data in entries if not name.endswith("/")}}
        with zipfile.ZipFile(path, "w") as archive:
            for name, data in entries:
                archive.writestr(name, data)
            archive.writestr("manifest.json", json.dumps(manifest, ensure_ascii=False))
        return path


class RankFieldBonusTests(TempBase):
    def rank(self, cover: float, field: int) -> float:
        row = {"id": "a", "title": "t", "category": "c", "summary": "s",
               "aliases": "[]", "status": "draft", "updated": "2026-12-08", "path": "notes/a.md"}
        results = self.kb._rank([row], [1.0], [cover], [0.9], [False], [field], 0.5, 0.0, 0.3, 0.5, 0.4)
        return results[0]["score"]

    def test_field_bonus_only_when_coverage_saturated(self) -> None:
        # knowledge.py:789 `cover[i] >= scoring.SATURATED` 改成 `<` 时，
        # 覆盖度没饱和的候选也会拿到 0.02×字段分，低覆盖卡被错顶上来。
        self.assertAlmostEqual(self.rank(1.0, 2) - self.rank(1.0, 0), 0.04, places=4)
        self.assertEqual(self.rank(0.5, 2), self.rank(0.5, 0))


class StatsPendingTests(TempBase):
    def test_pending_vectors_is_notes_minus_vectors(self) -> None:
        # knowledge.py:872 `"pending_vectors": total - vectors` 改成 `+` 时，
        # 有向量的库会报"待算 = 卡片数 + 向量数"，运维照着它补向量永远补不完。
        self.kb.add(self.write("mini.md", MINIMAL), use_vector=False)
        con = sqlite3.connect(self.kb.db_path)
        try:
            con.execute("UPDATE notes SET embedding = ?", (struct.pack("f", 0.5),))
            con.commit()
        finally:
            con.close()
        stats = self.kb.stats()
        self.assertEqual((stats["notes"], stats["vectors"], stats["pending_vectors"]), (1, 1, 0))


class RestoreSubdirTests(TempBase):
    def test_restore_creates_nested_dirs(self) -> None:
        # knowledge.py:827/1005 `destination.parent.mkdir(parents=True, ...)` 的
        # `parents=True` 改成 `False` 时，`notes/sub/deep/card.md` 恢复会抛
        # FileNotFoundError（父目录不存在），整包恢复失败。
        card = b"---\nid: deep\ntitle: t\ncategory: c\n---\n\nbody\n"
        path = self.build_zip([("notes/sub/deep/card.md", card)])
        result = self.kb.restore_backup(path, use_vector=False)
        self.assertEqual(result["restored_files"], 1)
        self.assertTrue((self.kb.root / "notes" / "sub" / "deep" / "card.md").is_file())


class RestoreCodeSkippedTests(TempBase):
    def test_notes_only_does_not_set_code_skipped(self) -> None:
        # knowledge.py:917 `skipped_code = False` 改成 `True` 时，
        # 纯卡片备份也会被记成"跳过了代码"，恢复报告全错。
        card = b"---\nid: card\ntitle: t\ncategory: c\n---\n\nbody\n"
        path = self.build_zip([("notes/card.md", card)])
        result = self.kb.restore_backup(path, use_vector=False)
        self.assertIs(result["code_config_untouched"], False)

    def test_app_entry_sets_code_skipped(self) -> None:
        # 反过来：备份里有 app/ 文件时必须记 True，否则用户以为代码也恢复了。
        card = b"---\nid: card\ntitle: t\ncategory: c\n---\n\nbody\n"
        path = self.build_zip([("notes/card.md", card), ("app/tool.py", b"x = 1\n")])
        result = self.kb.restore_backup(path, use_vector=False)
        self.assertIs(result["code_config_untouched"], True)


class BackupManifestAsciiTests(TempBase):
    def test_manifest_keeps_chinese_paths_readable(self) -> None:
        # knowledge.py:904 `json.dumps(..., ensure_ascii=False)` 改成 `True` 时，
        # manifest 里的中文路径变成 \\uXXXX，人工核对备份内容看不懂。
        self.kb.add(self.write("mini.md", MINIMAL), use_vector=False)
        target = self.kb.backup()
        with zipfile.ZipFile(target) as archive:
            manifest = archive.read("manifest.json").decode("utf-8")
        self.assertIn("notes/测试", manifest)
        self.assertNotIn("\\u", manifest)


class RegisterAsciiTests(TempBase):
    def test_registration_keeps_paths_unescaped(self) -> None:
        # knowledge.py:1111 `json.dumps(registration, ensure_ascii=False)` 改成
        # `True` 时，registration.json 里的用户目录（含中文）变 \\uXXXX。
        agents = self.tmp / "AGENTS.md"
        agents.write_text("# 规则\n", encoding="utf-8")
        skill = self.tmp / "skills" / "SKILL.md"
        self.kb.register(agents_path=agents, skill_path=skill)
        raw = (self.kb.root / "index" / "registration.json").read_text(encoding="utf-8-sig")
        self.assertNotIn("\\u", raw)

    def test_register_backs_up_agents_when_block_updated(self) -> None:
        # knowledge.py:1113 `updated != original` 改成 `==` 时，
        # 规则块真被改写时反而不备份，用户改坏了没得回滚。
        agents = self.tmp / "AGENTS.md"
        agents.write_text("# 规则\n\n旧内容\n", encoding="utf-8")
        skill = self.tmp / "skills" / "SKILL.md"
        self.kb.register(agents_path=agents, skill_path=skill)
        before = len(list((self.kb.root / "backups").rglob("AGENTS-*.md")))
        agents.write_text("# 规则\n\n旧内容\n\n补充一段\n", encoding="utf-8")
        self.kb.register(agents_path=agents, skill_path=skill)
        after = len(list((self.kb.root / "backups").rglob("AGENTS-*.md")))
        self.assertEqual(after, before + 1)


class RestorePathEscapeTests(TempBase):
    def test_dotdot_inside_notes_is_rejected(self) -> None:
        # knowledge.py:940 `name.is_absolute() or ".." in name.parts or ...` 的
        # `or` 改成 `and` 时，`notes/../escape.md` 首段是 notes（白名单内），
        # 前置条件全部落空，文件被写到 notes 之外——路径穿越。
        card = b"---\nid: card\ntitle: t\ncategory: c\n---\n\nbody\n"
        path = self.build_zip([("notes/../escape.md", card)])
        with self.assertRaisesRegex(knowledge.KnowledgeError, "不允许的路径"):
            self.kb.restore_backup(path, use_vector=False)
        self.assertFalse((self.kb.root / "escape.md").exists())


class DoctorGateTests(TempBase):
    def doctor_stdout(self, deep: bool = False) -> tuple[bool, str]:
        buffer = io.StringIO()
        with contextlib.redirect_stdout(buffer):
            ok = self.kb.doctor(deep=deep)
        return ok, buffer.getvalue()

    def test_bad_card_flags_markdown_fail(self) -> None:
        # knowledge.py:1146 `collect(strict=True)` 改成 `False` 或
        # 1150 `("Markdown 解析", False, ...)` 改成 `True` 时，
        # 坏卡（缺 frontmatter）会让 doctor 报 PASS，坏数据直接进库。
        path = self.kb.notes_dir / "bad.md"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("没有 frontmatter 的正文\n", encoding="utf-8")
        ok, out = self.doctor_stdout()
        self.assertFalse(ok)
        self.assertIn("[FAIL] Markdown 解析", out)

    def test_registration_with_other_root_flags_fail(self) -> None:
        # knowledge.py:1158/1159 的 `False` 改成 `True` 时，
        # 副本注册到别处 doctor 也会报 PASS，用户永远发现不了。
        index = self.kb.root / "index"
        index.mkdir(parents=True, exist_ok=True)
        (index / "registration.json").write_text(json.dumps({
            "root": str(self.tmp / "别处"), "skill_path": str(self.tmp / "s" / "SKILL.md"),
            "agents_path": str(self.tmp / "AGENTS.md")}), encoding="utf-8")
        ok, out = self.doctor_stdout()
        self.assertFalse(ok)
        self.assertIn("[FAIL] Skill 注册", out)

    def test_broken_registration_flags_fail(self) -> None:
        # knowledge.py:1177 `("Skill/全局规则", False, ...)` 改成 `True` 时，
        # registration.json 坏掉也会 PASS。
        index = self.kb.root / "index"
        index.mkdir(parents=True, exist_ok=True)
        (index / "registration.json").write_text("{坏掉的 json", encoding="utf-8")
        ok, out = self.doctor_stdout()
        self.assertFalse(ok)
        self.assertIn("[FAIL] Skill/全局规则", out)

    def test_notes_without_db_is_not_treated_as_empty_library(self) -> None:
        # knowledge.py:1178 `not self.db_path.exists() and not notes` 的 `and` 改成
        # `or` 时，有卡片但没建索引的库会被当成"空库尚未初始化"直接 PASS。
        path = self.kb.notes_dir / "card.md"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(MINIMAL, encoding="utf-8")
        ok, out = self.doctor_stdout()
        self.assertFalse(ok)
        # 变异体（`or`）会把这条记成"空库尚未初始化"并直接 PASS。
        self.assertNotIn("空库尚未初始化", out)

    def test_empty_model_dir_flags_cache_fail(self) -> None:
        # knowledge.py:1219 `model_dir.exists() and any(...)` 的 `and` 改成 `or` 时，
        # 模型目录存在但里面没有 onnx，deep doctor 也会报 PASS。
        (self.kb.root / "models" / "fastembed").mkdir(parents=True, exist_ok=True)
        ok, out = self.doctor_stdout(deep=True)
        self.assertFalse(ok)
        self.assertIn("[FAIL] 本地模型缓存", out)


class CliJsonTests(unittest.TestCase):
    """CLI 的 --json 输出必须人能读：中文不转义成 \\uXXXX。"""

    def run_cli(self, *args: str) -> str:
        done = subprocess.run([sys.executable, str(ROOT / "app" / "knowledge.py"), *args],
                              capture_output=True, text=True, encoding="utf-8",
                              env={**__import__("os").environ, "PYTHONIOENCODING": "utf-8"})
        return done.stdout

    def test_search_json_keeps_chinese_readable(self) -> None:
        # knowledge.py:1243 `ensure_ascii=False` 改成 `True` 时，
        # `search --json` 的中文标题全变 \\uXXXX，管道给别的工具看不懂。
        out = self.run_cli("search", "知识库", "--json", "--no-vector")
        self.assertIn("results", out)
        self.assertNotIn("\\u", out)

    def test_stats_json_keeps_chinese_readable(self) -> None:
        # knowledge.py:1305 同上：stats 的 categories 键是中文分类名。
        out = self.run_cli("stats")
        self.assertIn("categories", out)
        self.assertNotIn("\\u", out)


if __name__ == "__main__":
    unittest.main()