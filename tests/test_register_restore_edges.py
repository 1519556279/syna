# -*- coding: utf-8 -*-
"""register() 与 restore_backup() 的边界回归。

这两处爆炸半径最大：register 改写用户的全局规则文件，restore 整棵替换 notes/。
所有用例只写临时目录，绝不碰真实的 ~/.dsh/AGENTS.md 与 ~/.agents/skills。
"""
import contextlib
import hashlib
import io
import json
import shutil
import sqlite3
import sys
import tempfile
import unittest
import zipfile
from pathlib import Path

APP = Path(__file__).resolve().parent.parent / "app"
sys.path.insert(0, str(APP))

import knowledge as K  # noqa: E402

BEGIN, END = K.BEGIN, K.END
CARD = """---
id: seed-card
title: 种子卡
category: 测试
summary: 一句话摘要
status: documented
---
正文。
"""


class TempBase(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="edge-test-"))
        self.addCleanup(shutil.rmtree, self.tmp, True)

    def make_kb(self, name="kb"):
        kb = K.KnowledgeBase(self.tmp / name)
        kb.prepare()
        (kb.root / "app").mkdir(parents=True, exist_ok=True)
        shutil.copy2(Path(APP) / "SKILL.md", kb.root / "app" / "SKILL.md")
        return kb

    def make_indexed_kb(self):
        kb = self.make_kb()
        dest = kb.notes_dir / "测试" / "seed-card.md"
        dest.parent.mkdir(parents=True, exist_ok=True)
        dest.write_text(CARD, encoding="utf-8")
        kb.rebuild(use_vector=False)
        return kb


class RegisterMarkerTests(TempBase):
    """受管标记的行级识别：只认独占一行的标记，不配对就拒绝，多块自愈。"""

    def run_register(self, existing: str):
        kb = self.make_kb()
        agents = self.tmp / "home" / "AGENTS.md"
        agents.parent.mkdir(parents=True, exist_ok=True)
        if existing is not None:
            agents.write_text(existing, encoding="utf-8")
        kb.register(agents_path=agents, skill_path=self.tmp / "skill" / "SKILL.md")
        return kb, agents

    def marker_lines(self, text):
        lines = text.split("\n")
        return (sum(1 for line in lines if line.strip() == BEGIN),
                sum(1 for line in lines if line.strip() == END))

    def test_begin_without_end_is_rejected_not_appended(self):
        # 真实故障：旧实现用正则找块，BEGIN 缺 END 时匹配不到就走"追加"分支，
        # 文件里从此有两个 BEGIN，doctor 永久 FAIL 且每跑一次多一个。
        kb = self.make_kb()
        agents = self.tmp / "AGENTS.md"
        agents.write_text(f"# 前\n{BEGIN}\n## 半截块\n- 内容\n\n# 后\n", encoding="utf-8")
        before = agents.read_bytes()
        with self.assertRaises(K.KnowledgeError) as ctx:
            kb.register(agents_path=agents, skill_path=self.tmp / "s" / "SKILL.md")
        self.assertIn("不配对", str(ctx.exception))
        self.assertEqual(agents.read_bytes(), before)

    def test_end_without_begin_is_rejected(self):
        kb = self.make_kb()
        agents = self.tmp / "AGENTS.md"
        agents.write_text(f"# 前\n{END}\n\n# 后\n", encoding="utf-8")
        with self.assertRaises(K.KnowledgeError):
            kb.register(agents_path=agents, skill_path=self.tmp / "s" / "SKILL.md")

    def test_end_before_begin_is_rejected(self):
        kb = self.make_kb()
        agents = self.tmp / "AGENTS.md"
        agents.write_text(f"{END}\n中间\n{BEGIN}\n", encoding="utf-8")
        with self.assertRaises(K.KnowledgeError) as ctx:
            kb.register(agents_path=agents, skill_path=self.tmp / "s" / "SKILL.md")
        self.assertIn("之前", str(ctx.exception))

    def test_two_blocks_collapse_to_one(self):
        kb = self.make_kb()
        agents = self.tmp / "AGENTS.md"
        block = f"{BEGIN}\n- 旧\n{END}"
        agents.write_text(f"# 前\n\n{block}\n\n# 中\n\n{block}\n\n# 后\n", encoding="utf-8")
        kb.register(agents_path=agents, skill_path=self.tmp / "s" / "SKILL.md")
        text = agents.read_text(encoding="utf-8")
        self.assertEqual(self.marker_lines(text), (1, 1))
        self.assertIn("# 前", text)
        self.assertIn("# 中", text)
        self.assertIn("# 后", text)
        self.assertIn(kb.global_block(), text)

    def test_inline_marker_mention_is_not_treated_as_block(self):
        # 用户在规则里顺口提到标记名时，子串计数会误判；行级识别必须忽略它。
        kb = self.make_kb()
        agents = self.tmp / "AGENTS.md"
        agents.write_text(f"# 规则\n- 不要手改 {BEGIN} 这段\n", encoding="utf-8")
        kb.register(agents_path=agents, skill_path=self.tmp / "s" / "SKILL.md")
        text = agents.read_text(encoding="utf-8")
        self.assertEqual(self.marker_lines(text), (1, 1))
        self.assertIn(f"- 不要手改 {BEGIN} 这段", text)

    def test_register_is_idempotent(self):
        kb = self.make_kb()
        agents = self.tmp / "AGENTS.md"
        agents.write_text("# 全局\n- 规则一\n", encoding="utf-8")
        skill = self.tmp / "s" / "SKILL.md"
        kb.register(agents_path=agents, skill_path=skill)
        first = agents.read_bytes()
        kb.register(agents_path=agents, skill_path=skill)
        self.assertEqual(agents.read_bytes(), first)

    def test_bom_is_preserved(self):
        # 用户文件带 BOM 时必须写回 BOM，否则整文件 diff 全变。
        kb = self.make_kb()
        agents = self.tmp / "AGENTS.md"
        agents.write_bytes("\ufeff# 全局\n- 规则一\n".encode("utf-8"))
        kb.register(agents_path=agents, skill_path=self.tmp / "s" / "SKILL.md")
        self.assertTrue(agents.read_bytes().startswith(b"\xef\xbb\xbf"))

    def test_user_content_survives_register(self):
        kb = self.make_kb()
        agents = self.tmp / "AGENTS.md"
        user = "# 全局指令\n\n- 规则一\n- 规则二\n\n## 第二节\n- 规则三\n"
        agents.write_text(user, encoding="utf-8")
        kb.register(agents_path=agents, skill_path=self.tmp / "s" / "SKILL.md")
        text = agents.read_text(encoding="utf-8")
        self.assertTrue(text.startswith("# 全局指令\n\n- 规则一\n- 规则二\n\n## 第二节\n- 规则三"))

    def test_doctor_flags_missing_block(self):
        kb = self.make_kb()
        agents = self.tmp / "AGENTS.md"
        agents.write_text("# 全局\n", encoding="utf-8")
        kb.register(agents_path=agents, skill_path=self.tmp / "s" / "SKILL.md")
        agents.write_text("# 全局\n", encoding="utf-8")
        self.assertFalse(self.doctor_agents_ok(kb, agents))

    def test_doctor_flags_unpaired_markers(self):
        # 标记不配对时 managed_block_spans 会抛错，doctor 必须把它算成 FAIL 而不是崩掉。
        kb = self.make_kb()
        agents = self.tmp / "AGENTS.md"
        agents.write_text("# 全局\n", encoding="utf-8")
        kb.register(agents_path=agents, skill_path=self.tmp / "s" / "SKILL.md")
        agents.write_text(f"# 全局\n{BEGIN}\n- 半截\n", encoding="utf-8")
        self.assertFalse(self.doctor_agents_ok(kb, agents))
        # 再走真实 doctor 链路，确认 except 分支把它记成 FAIL 而不是抛出去。
        buffer = io.StringIO()
        with contextlib.redirect_stdout(buffer):
            ok = kb.doctor()
        self.assertFalse(ok)
        self.assertIn("[FAIL] 全局受管规则唯一且完整", buffer.getvalue())

    def test_doctor_accepts_inline_marker_mention(self):
        kb = self.make_kb()
        agents = self.tmp / "AGENTS.md"
        agents.write_text(f"# 规则\n- 提到 {BEGIN} 这个标记\n", encoding="utf-8")
        kb.register(agents_path=agents, skill_path=self.tmp / "s" / "SKILL.md")
        self.assertTrue(self.doctor_agents_ok(kb, agents))

    @staticmethod
    def doctor_agents_ok(kb, agents: Path) -> bool:
        text = agents.read_text(encoding="utf-8-sig")
        try:
            spans = kb.managed_block_spans(text.split("\n"))
        except K.KnowledgeError:
            return False
        return len(spans) == 1 and kb.global_block() in text


class RestoreManifestTests(TempBase):
    """manifest.json 是外部输入，任何形状都不许抛未包装异常，也不许留副作用。"""

    def snapshot(self, kb):
        files = {p.relative_to(kb.notes_dir).as_posix(): hashlib.sha256(p.read_bytes()).hexdigest()
                 for p in sorted(kb.notes_dir.rglob("*")) if p.is_file()}
        con = sqlite3.connect(kb.db_path)
        try:
            count = con.execute("SELECT COUNT(*) FROM notes").fetchone()[0]
        finally:
            con.close()
        return files, count

    def build(self, entries, manifest):
        path = self.tmp / "b.zip"
        with zipfile.ZipFile(path, "w") as archive:
            for name, data in entries:
                archive.writestr(name, data)
            if isinstance(manifest, str):
                archive.writestr("manifest.json", manifest)
            elif manifest is not None:
                archive.writestr("manifest.json", json.dumps(manifest, ensure_ascii=False))
        return path

    NOTE = ("notes/测试/new-card.md",
            b"---\nid: new-card\ntitle: t\ncategory: \xe6\xb5\x8b\xe8\xaf\x95\nsummary: s\n---\n\nbody\n")

    def check_no_side_effect(self, manifest, expect_ok, entries=None):
        kb = self.make_indexed_kb()
        before = self.snapshot(kb)
        archive = self.build(entries or [self.NOTE], manifest)
        try:
            kb.restore_backup(archive, use_vector=False)
        except (K.KnowledgeError, ValueError, OSError):
            self.assertEqual(self.snapshot(kb), before, "失败但有副作用")
            self.assertFalse(expect_ok, "本应成功却被拒绝")
            return
        self.assertTrue(expect_ok, "本应拒绝却成功了")

    def test_manifest_files_is_string(self):
        # P0-4：files 必须是对象；字符串属于类型混淆，直接拒绝。
        self.check_no_side_effect({"files": "not-a-dict"}, False)

    def test_manifest_files_is_list(self):
        self.check_no_side_effect({"files": ["a", "b"]}, False)

    def test_manifest_files_is_int(self):
        self.check_no_side_effect({"files": 42}, False)

    def test_manifest_entry_is_string(self):
        self.check_no_side_effect({"files": {self.NOTE[0]: "abc"}}, False)

    def test_manifest_sha_is_not_string(self):
        self.check_no_side_effect({"files": {self.NOTE[0]: {"sha256": 123}}}, False)

    def test_manifest_modified_ns_is_string_keeps_live_note(self):
        # modified_ns 写成字符串时，与 int 比较会抛 TypeError；必须被当作 0 处理。
        # 当作 0 的后果是"备份时间视为最早"，于是较新的本地卡片被保留，备份版本落到 restore-conflicts。
        kb = self.make_indexed_kb()
        live = kb.notes_dir / "测试" / "seed-card.md"
        entry = ("notes/测试/seed-card.md",
                 live.read_bytes().replace("种子卡".encode("utf-8"), "备份版".encode("utf-8")))
        archive = self.build([entry], {"files": {entry[0]: {"modified_ns": "not-an-int", "sha256": hashlib.sha256(entry[1]).hexdigest()}}})
        result = kb.restore_backup(archive, use_vector=False, prefer_backup=False)
        self.assertIn("种子卡", live.read_text(encoding="utf-8"))
        self.assertGreaterEqual(result["newer_live_cards_kept"], 1)
        conflicts = list((kb.root / "backups" / "restore-conflicts").rglob("seed-card.md"))
        self.assertTrue(conflicts, "被保留的本地版本必须留档，不能直接丢弃备份版本")

    def test_manifest_modified_ns_is_bool_keeps_live_note(self):
        # bool 是 int 的子类，不显式排除的话 True 会被当成"1 纳秒"，语义完全错。
        kb = self.make_indexed_kb()
        live = kb.notes_dir / "测试" / "seed-card.md"
        entry = ("notes/测试/seed-card.md", live.read_bytes())
        archive = self.build([entry], {"files": {entry[0]: {"modified_ns": True, "sha256": hashlib.sha256(entry[1]).hexdigest()}}})
        result = kb.restore_backup(archive, use_vector=False, prefer_backup=False)
        self.assertGreaterEqual(result["newer_live_cards_kept"], 1)

    def test_manifest_not_json(self):
        self.check_no_side_effect("{{{ not json", False)

    def test_manifest_top_level_list(self):
        # P0-4：顶层必须是对象或对象数组；[1,2,3] 是非法元素，拒绝。
        self.check_no_side_effect([1, 2, 3], False)

    def test_no_manifest_rejected(self):
        # 审计 P1-3：没有 manifest.json 的包无法确认来源与完整性，以前会"恢复成功 0 条"。
        self.check_no_side_effect(None, False)

    def test_empty_zip_rejected(self):
        # 空 zip（0 个文件）必须明确报错，不能 restored_files=0 静默成功。
        kb = self.make_indexed_kb()
        before = self.snapshot(kb)
        archive = self.tmp / "empty.zip"
        with zipfile.ZipFile(archive, "w"):
            pass
        with self.assertRaises(K.KnowledgeError) as ctx:
            kb.restore_backup(archive, use_vector=False)
        self.assertIn("空的", str(ctx.exception))
        self.assertEqual(self.snapshot(kb), before, "失败但有副作用")

    def test_manifest_only_zip_rejected(self):
        # 有 manifest 但一个 notes/templates 条目都没有：restored_files 会是 0，必须拒绝。
        kb = self.make_indexed_kb()
        before = self.snapshot(kb)
        archive = self.build([], {"files": {}})
        with self.assertRaises(K.KnowledgeError) as ctx:
            kb.restore_backup(archive, use_vector=False)
        self.assertIn("restored_files=0", str(ctx.exception))
        self.assertEqual(self.snapshot(kb), before, "失败但有副作用")


if __name__ == "__main__":
    unittest.main()
