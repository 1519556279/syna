"""覆盖率缺口测试：专攻 77 项主测试从未执行到的错误分支与回滚路径。

用 D:\\AI\\scripts\\code_line_coverage.py 生成缺口清单后逐条补测；
本文件不加载向量模型，全部 use_vector=False，保证 5 秒内跑完。
"""
from __future__ import annotations

import importlib.util
import io
import json
import hashlib
import shutil
import sqlite3
import tempfile
import unittest
import zipfile
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
spec = importlib.util.spec_from_file_location("knowledge", ROOT / "app" / "knowledge.py")
knowledge = importlib.util.module_from_spec(spec)
spec.loader.exec_module(knowledge)

CARD = """---
id: {id}
title: 标题 {id}
category: 测试
aliases: [别名一, 别名二]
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


def lock_timeout():
    fake = mock.MagicMock()
    fake.return_value.__enter__.side_effect = knowledge.FileLockTimeout("busy")
    return mock.patch.object(knowledge, "FileLock", fake)


class AuditGapTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = Path(tempfile.mkdtemp(prefix="knowledge-gap-"))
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

    def card(self, note_id: str = "gap-card", body: str = "内容") -> Path:
        text = CARD.format(id=note_id).replace("# 正文\n内容 " + note_id, "# 正文\n" + body)
        return self.write(f"{note_id}.md", text)

    # ---------- read_note 错误分支 ----------
    def test_read_note_error_paths(self) -> None:
        cases = {
            "unclosed.md": "---\nid: x\ntitle: t\n",
            "yaml.md": "---\nid: [\ntitle: t\n---\n正文",
            "notdict.md": "---\n- a\n- b\n---\n正文",
            "notitle.md": "---\nid: notitle\ncategory: 测试\n---\n正文",
            "badbody.md": "---\nid: badbody\ntitle: t\ncategory: 测试\n---\n   \n",
            "badtags.md": "---\nid: badtags\ntitle: t\ncategory: 测试\ntags: 5\n---\n正文",
            "badcat.md": "---\nid: badcat\ntitle: t\ncategory: a/b\n---\n正文",
            "badid.md": "---\nid: Bad_ID\ntitle: t\ncategory: 测试\n---\n正文",
        }
        for name, text in cases.items():
            with self.subTest(name=name), self.assertRaises(knowledge.KnowledgeError):
                knowledge.read_note(self.write(name, text))

    def test_overlong_category_is_rejected_not_oserror(self) -> None:
        text = CARD.format(id="long-cat").replace("category: 测试", f"category: {'长' * 300}")
        with self.assertRaisesRegex(knowledge.KnowledgeError, "过长"):
            self.kb.add(self.write("long-cat.md", text), use_vector=False)
        self.assertFalse(list(self.kb.notes_dir.rglob("*.md")), "拒绝后不应留下任何卡片文件")

    def test_read_note_rejects_directory_and_missing_file(self) -> None:
        # 实测：传目录抛 PermissionError [WinError 5]、传不存在路径抛 FileNotFoundError，
        # 都是未包装的 OSError，CLI 拿到的是崩溃栈而不是"路径不对"。
        with self.assertRaisesRegex(knowledge.KnowledgeError, "不存在或不是文件"):
            knowledge.read_note(self.tmp)
        with self.assertRaisesRegex(knowledge.KnowledgeError, "不存在或不是文件"):
            knowledge.read_note(self.tmp / "nope.md")

    def test_show_rejects_non_string_id(self) -> None:
        # 实测：show(None) 原本抛 AttributeError: 'NoneType' object has no attribute 'lower'。
        for bad in (None, 5, ["a"]):
            with self.subTest(bad=bad), self.assertRaisesRegex(knowledge.KnowledgeError, "必须是字符串"):
                self.kb.show(bad)

    def test_read_note_accepts_string_alias_and_defaults(self) -> None:
        path = self.write("ok.md", "---\nid: ok-card\ntitle: t\ncategory: 测试\naliases: 单个别名\n---\n正文行\n")
        note = knowledge.read_note(path)
        self.assertEqual(note["aliases"], ["单个别名"])
        self.assertEqual(note["summary"], "正文行")
        self.assertEqual(note["status"], "draft")

    def test_field_names_tolerates_non_list_json_values(self) -> None:
        # aliases 被手改成一个裸数字/对象时，field_names 必须摊平成文本而不是崩。
        self.assertEqual(knowledge.field_names({"aliases": 5}, "aliases"), "5")
        self.assertEqual(knowledge.field_names({"tags": ["a", "b"]}, "tags"), "a\nb")

    def test_field_accessors_cover_all_odd_shapes(self) -> None:
        # 四种输入形态都要能过：缺列（IndexError/KeyError）、None、非 list、坏 JSON 串。
        self.assertEqual(knowledge.field_names({}, "aliases"), "")
        self.assertEqual(knowledge.field_names({"aliases": None}, "aliases"), "")
        self.assertEqual(knowledge.field_names({"aliases": "[bad"}, "aliases"), "[bad")
        self.assertEqual(knowledge.field_list({}, "aliases"), [])
        self.assertEqual(knowledge.field_list({"aliases": None}, "aliases"), [])
        self.assertEqual(knowledge.field_list({"aliases": 5}, "aliases"), ["5"])
        self.assertEqual(knowledge.field_list({"aliases": "[bad"}, "aliases"), ["[bad"])

    def test_note_text_tolerates_partial_columns(self) -> None:
        # 实测：实验脚本只 SELECT id,title 时 note_text 抛 IndexError: No item with that key，
        # 报错信息完全没提是缺列。改成缺列按空串处理，只含部分列的字典同样适用。
        self.assertEqual(knowledge.note_text({"title": "t"}), "t\n\n\n\n")
        self.assertEqual(knowledge.note_text({"body": "b"}), "\n\n\n\nb")
        self.assertEqual(knowledge.note_text({}, include_body=False), "\n\n\n")

    def test_note_text_accepts_plain_string_columns(self) -> None:
        row = {"title": "t", "aliases": '["a"]', "tags": "plain", "summary": "s", "body": "b"}
        text = knowledge.note_text(row)
        self.assertIn("a", text)
        self.assertIn("plain", text)

    def test_projection_mismatch_returns_false(self) -> None:
        self.kb.add(self.card("proj-card"), use_vector=False)
        row = sqlite3.connect(self.kb.db_path).execute("SELECT * FROM notes").fetchone()
        columns = [d[0] for d in sqlite3.connect(self.kb.db_path).execute("SELECT * FROM notes").description]
        bad = dict(zip(columns, row))
        bad["aliases"] = "not json"
        path = self.kb.notes_dir / "测试" / "proj-card.md"
        note = knowledge.read_note(path)
        self.assertFalse(knowledge.sqlite_projection_matches(note, path, self.tmp, bad))

    # ---------- 配置与路径 ----------
    def test_bad_config_and_unsafe_component(self) -> None:
        (self.tmp / "broken.json").write_text("{not json", encoding="utf-8")
        with self.assertRaises(knowledge.KnowledgeError):
            knowledge.load_json(self.tmp / "broken.json", {})
        for value in ("", ".", "..", "a/b", "a\\b", "a:b"):
            with self.subTest(value=value), self.assertRaises(knowledge.KnowledgeError):
                knowledge.safe_component(value, "category")

    def test_component_with_trailing_dot_or_space_is_rejected(self) -> None:
        # Windows 会静默去掉结尾的点和空格：category "a." 落盘到 notes/a/，但 add() 返回
        # notes/a./x.md —— 返回路径与磁盘真实路径不一致，update 与备份相对路径全错位。
        # 结尾空格在 strip 阶段就已归一（"a " → "a"），不需要报错，只有结尾点必须拒绝。
        for value in ("a.", "测试.", "...", "a. ", "a.."):
            with self.subTest(value=value), self.assertRaisesRegex(
                knowledge.KnowledgeError, "不能以点或空格结尾"
            ):
                knowledge.safe_component(value, "category")
        self.assertEqual(knowledge.safe_component("a ", "category"), "a")

    def test_chinese_credential_is_rejected_but_prose_is_not(self) -> None:
        # SECRET_PATTERNS 只认英文键名，中文"密码：Abc12345"原本被静默放行入库。
        for text in ("密码：Abc12345", "口令 = Qwe98765", "mysql 密码: My57Pass"):
            with self.subTest(text=text), self.assertRaisesRegex(
                knowledge.KnowledgeError, "疑似真实口令"
            ):
                knowledge.check_sensitive(text)
        for text in ("密码为空", "密码：<你的密码>", "密码：********", "密码不对",
                     "密码错误时返回 400", "鉴权配置缺失或为空时默认拒绝", "密码长度至少 8 位"):
            with self.subTest(text=text):
                knowledge.check_sensitive(text)
        for text in ("密码为空", "密码：<你的密码>", "密码：********", "密码不对",
                     "密码错误时返回 400", "鉴权配置缺失或为空时默认拒绝", "密码长度至少 8 位"):
            with self.subTest(text=text):
                knowledge.check_sensitive(text)

    def test_windows_reserved_names_are_rejected_before_touching_disk(self) -> None:
        # 实测 category: CON 时 add() 落盘抛 OSError [WinError 123]，被包成"写入经验卡失败"
        # 后用户只看到临时路径，不知道是名字本身不能用。
        for value in ("CON", "nul", "com1", "LPT9", "aux.txt", "PRN"):
            with self.subTest(value=value), self.assertRaisesRegex(
                knowledge.KnowledgeError, "Windows 设备保留名"
            ):
                knowledge.safe_component(value, "category")
        for value in ("CONSOLE", "my-nul", "com10", "aux2"):
            with self.subTest(value=value):
                self.assertEqual(knowledge.safe_component(value, "category"), value)

    def test_search_rejects_non_string_query_and_non_int_limit(self) -> None:
        with self.assertRaisesRegex(knowledge.KnowledgeError, "检索词必须是字符串"):
            self.kb.search(None)  # type: ignore[arg-type]
        self.kb.add(self.card("limit-guard"), use_vector=False)
        for limit in (2.9, "3", None):
            with self.subTest(limit=limit), self.assertRaisesRegex(
                knowledge.KnowledgeError, "limit 必须是整数"
            ):
                self.kb.search("limit-guard", limit=limit, use_vector=False)  # type: ignore[arg-type]

    # ---------- search ----------
    def test_search_empty_query_and_empty_index(self) -> None:
        with self.assertRaisesRegex(knowledge.KnowledgeError, "检索词为空"):
            self.kb.search("   ", use_vector=False)
        self.kb.rebuild(use_vector=False)
        self.assertEqual(self.kb.search("任意查询", use_vector=False), ([], []))

    def test_search_reports_index_read_failure(self) -> None:
        self.kb.rebuild(use_vector=False)
        with mock.patch.object(knowledge.sqlite3, "connect", side_effect=sqlite3.DatabaseError("boom")):
            with self.assertRaisesRegex(knowledge.KnowledgeError, "索引读取失败"):
                self.kb.search("查询", use_vector=False, auto_index=False)

    def test_search_skips_rows_without_embedding(self) -> None:
        self.kb.add(self.card("no-vector"), use_vector=False)
        self.kb.add(self.card("with-vector"), use_vector=False)
        con = sqlite3.connect(self.kb.db_path)
        con.execute("UPDATE notes SET embedding=? WHERE id='with-vector'", (b"\x00\x00\x80?" * 512,))
        con.commit()
        con.close()
        results, _ = self.kb.search("with-vector", use_vector=False)
        self.assertTrue(results)

    # ---------- show / add ----------
    def test_show_missing_card(self) -> None:
        with self.assertRaisesRegex(knowledge.KnowledgeError, "找不到经验卡"):
            self.kb.show("no-such-card")

    def test_add_update_requires_existing_card(self) -> None:
        source = self.card("update-target")
        with self.assertRaisesRegex(knowledge.KnowledgeError, "要更新的经验卡不存在"):
            self.kb.add(source, update=True, use_vector=False)

    def test_add_reports_index_failure_and_warning(self) -> None:
        source = self.card("index-fail")
        with mock.patch.object(self.kb, "_rebuild", side_effect=RuntimeError("index down")):
            with self.assertRaisesRegex(knowledge.KnowledgeError, "索引待补"):
                self.kb.add(source, use_vector=False)
        source2 = self.card("warn-card")
        with mock.patch.object(self.kb, "_rebuild", return_value={"notes": 1, "vectors": 0, "warning": "降级"}):
            stderr = io.StringIO()
            with redirect_stdout(io.StringIO()), redirect_stderr(stderr):
                self.kb.add(source2, use_vector=False)
        self.assertIn("降级", stderr.getvalue())

    def test_add_and_rebuild_lock_timeout(self) -> None:
        with lock_timeout():
            with self.assertRaisesRegex(knowledge.KnowledgeError, "另一个进程正在写入"):
                self.kb.add(self.card("lock-add"), use_vector=False)
            with self.assertRaisesRegex(knowledge.KnowledgeError, "另一个进程正在写索引"):
                self.kb.rebuild(use_vector=False)

    # ---------- rebuild ----------
    def test_rebuild_vector_failure_and_invalid_vector(self) -> None:
        self.kb.add(self.card("vec-fail"), use_vector=False)
        with mock.patch.object(knowledge.KnowledgeBase, "load_model", side_effect=RuntimeError("no model")):
            result = self.kb.rebuild(use_vector=True)
        self.assertIn("向量生成失败", result["warning"])
        for item in ([], [0.0] * 512, [float("nan")] * 512):
            with self.subTest(item=str(item)[:12]), self.assertRaises(knowledge.KnowledgeError):
                knowledge.KnowledgeBase.vectors([item])

    def test_rebuild_rejects_inconsistent_index(self) -> None:
        self.kb.add(self.card("count-mismatch"), use_vector=False)
        real_connect = sqlite3.connect

        class ZeroCount:
            """只把计数查询改成 0，模拟索引少写卡片。"""

            def __init__(self):
                self._con = real_connect(":memory:")

            def __getattr__(self, name):
                return getattr(self._con, name)

            def execute(self, sql, *args):
                if sql.startswith("SELECT COUNT(*) FROM notes"):
                    return mock.Mock(fetchone=lambda: (0,))
                return self._con.execute(sql, *args)

        with mock.patch.object(knowledge.sqlite3, "connect", lambda *a, **k: ZeroCount()):
            with self.assertRaisesRegex(knowledge.KnowledgeError, "新索引校验失败"):
                self.kb._rebuild(use_vector=False)

    def test_rebuild_gives_up_when_index_file_locked(self) -> None:
        self.kb.add(self.card("locked-index"), use_vector=False)
        with mock.patch.object(knowledge.os, "replace", side_effect=PermissionError("locked")), \
                mock.patch.object(knowledge.time, "sleep", return_value=None):
            with self.assertRaisesRegex(knowledge.KnowledgeError, "索引被其他进程占用"):
                self.kb._rebuild(use_vector=False)

    def test_ensure_index_tolerates_broken_sqlite(self) -> None:
        self.kb.add(self.card("broken-db"), use_vector=False)
        self.kb.db_path.write_bytes(b"not a database")
        self.assertIn("notes", self.kb.stats())

    # ---------- backup ----------
    def test_backup_lock_timeout_and_sensitive_rejection(self) -> None:
        with lock_timeout():
            with self.assertRaisesRegex(knowledge.KnowledgeError, "备份尚未执行"):
                self.kb.backup()
        self.write("secret.md", "---\nid: secret-card\ntitle: t\ncategory: 测试\n---\nsk-" + "a" * 30 + "\n")
        bad = self.tmp / "notes" / "测试" / "secret-card.md"
        bad.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(self.tmp / "incoming" / "secret.md", bad)
        with self.assertRaises(knowledge.KnowledgeError):
            self.kb.backup()

    def zip_with(self, name: str, members: list[tuple[str, bytes]], stream: int = 0) -> Path:
        target = self.tmp / "backups" / name
        target.parent.mkdir(parents=True, exist_ok=True)
        with zipfile.ZipFile(target, "w", zipfile.ZIP_DEFLATED) as archive:
            for arc, data in members:
                archive.writestr(arc, data)
            # 审计 P0-4：真实备份每个文件都带 sha256，恢复端必须逐字节校验；
            # 这些用例考的是路径/冲突/回滚，不是完整性校验，所以给每个成员补上正确 sha。
            archive.writestr("manifest.json",
                             json.dumps({"files": {arc: {"sha256": hashlib.sha256(data).hexdigest()}
                                                   for arc, data in members if not arc.endswith("/")}}))
            if stream:
                with archive.open("notes/测试/big.md", "w") as handle:
                    for _ in range(stream):
                        handle.write(b"0" * (1024 * 1024))
        return target

    def test_restore_rejects_missing_and_oversized_and_duplicate(self) -> None:
        with self.assertRaisesRegex(knowledge.KnowledgeError, "备份文件不存在"):
            self.kb.restore_backup(self.tmp / "nope.zip")

        many = self.zip_with("many.zip", [])
        with zipfile.ZipFile(many, "a") as archive:
            for index in range(5001):
                archive.writestr(f"notes/测试/{index}.md", b"x")
        with self.assertRaisesRegex(knowledge.KnowledgeError, "条目过多"):
            self.kb.restore_backup(many)

        big = self.zip_with("big.zip", [], stream=201)
        with self.assertRaisesRegex(knowledge.KnowledgeError, "超过200MB"):
            self.kb.restore_backup(big)

        duplicate = self.tmp / "backups" / "dup.zip"
        with zipfile.ZipFile(duplicate, "w") as archive:
            archive.writestr("notes/测试/a.md", b"1")
            archive.writestr("notes/测试/a.md", b"2")
        with self.assertRaisesRegex(knowledge.KnowledgeError, "重复路径"):
            self.kb.restore_backup(duplicate)

    def test_restore_skips_directory_entries_and_code(self) -> None:
        archive = self.zip_with("dirs.zip", [
            ("notes/", b""),
            ("notes/测试/dir-card.md", CARD.format(id="dir-card").encode()),
            ("app/knowledge.py", b"# untouched"),
        ])
        result = self.kb.restore_backup(archive, use_vector=False)
        self.assertEqual(result["restored_files"], 1)
        self.assertTrue(result["code_config_untouched"])
        # 变异体把 `"data_only": True` 改成 False 时这条会红：恢复只动数据，
        # 调用方靠这个字段判断"代码没被覆盖"。
        self.assertIs(result["data_only"], True)
        self.assertFalse((self.tmp / "app" / "knowledge.py").exists(), "恢复只导入 notes/templates，不覆盖代码")

    def test_restore_rejects_traversal_and_case_conflict(self) -> None:
        traversal = self.zip_with("trav.zip", [("../evil.md", b"x")])
        with self.assertRaisesRegex(knowledge.KnowledgeError, "不允许的路径"):
            self.kb.restore_backup(traversal)
        conflict = self.zip_with("case.zip", [("notes/测试/Case.md", CARD.format(id="case-card").encode()),
                                             ("notes/测试/case.md", CARD.format(id="case2-card").encode())])
        with self.assertRaisesRegex(knowledge.KnowledgeError, "大小写冲突"):
            self.kb.restore_backup(conflict)

    def test_restore_rolls_back_when_rebuild_fails(self) -> None:
        self.kb.add(self.card("live-card"), use_vector=False)
        before = {p.relative_to(self.tmp).as_posix(): p.read_bytes() for p in (self.tmp / "notes").rglob("*.md")}
        archive = self.zip_with("rollback.zip", [("notes/测试/live-card.md", CARD.format(id="live-card").encode())])
        with mock.patch.object(knowledge.KnowledgeBase, "_rebuild", side_effect=OSError("disk full")):
            with self.assertRaisesRegex(knowledge.KnowledgeError, "原数据已回滚"):
                self.kb.restore_backup(archive, use_vector=False)
        after = {p.relative_to(self.tmp).as_posix(): p.read_bytes() for p in (self.tmp / "notes").rglob("*.md")}
        self.assertEqual(before, after)

    def test_restore_lock_timeout(self) -> None:
        archive = self.zip_with("lock.zip", [("notes/测试/x.md", CARD.format(id="x-card").encode())])
        with lock_timeout():
            with self.assertRaisesRegex(knowledge.KnowledgeError, "恢复尚未执行"):
                self.kb.restore_backup(archive, use_vector=False)

    # ---------- doctor / register ----------
    def test_doctor_reports_broken_layers(self) -> None:
        self.kb.add(self.card("doctor-card"), use_vector=False)
        broken = self.tmp / "notes" / "测试" / "broken.md"
        broken.write_text("no frontmatter", encoding="utf-8")
        self.kb.db_path.write_bytes(b"broken")
        (self.tmp / "index" / "registration.json").write_text("{not json", encoding="utf-8")
        stdout = io.StringIO()
        with redirect_stdout(stdout):
            ok = self.kb.doctor()
        self.assertFalse(ok)
        output = stdout.getvalue()
        self.assertIn("Markdown 解析", output)
        self.assertIn("Skill/全局规则", output)
        self.assertIn("SQLite 索引", output)

    def test_doctor_flags_unregistered_copy(self) -> None:
        self.kb.add(self.card("copy-card"), use_vector=False)
        (self.tmp / "index" / "registration.json").write_text(json.dumps({"root": str(self.tmp.parent / "other")}), encoding="utf-8")
        stdout = io.StringIO()
        with redirect_stdout(stdout):
            self.kb.doctor()
        output = stdout.getvalue()
        self.assertIn("尚未注册", output)
        self.assertIn("register", output)

    def test_doctor_deep_covers_model_and_retrieval(self) -> None:
        self.kb.add(self.card("deep-card"), use_vector=False)
        stdout = io.StringIO()
        with redirect_stdout(stdout):
            self.kb.doctor(deep=True)
        output = stdout.getvalue()
        for label in ("本地模型缓存", "离线深度测试", "运行依赖"):
            self.assertIn(label, output)

    def test_register_without_skill_source(self) -> None:
        (self.tmp / "app" / "SKILL.md").unlink()
        with self.assertRaisesRegex(knowledge.KnowledgeError, "缺少 Skill 源文件"):
            self.kb.register()

    def test_register_replaces_old_managed_block(self) -> None:
        # 必须落到临时路径：默认参数会写真实用户的 ~/.agents/skills 和 ~/.dsh/AGENTS.md，
        # 之前这里用默认路径跑测试，把真实 SKILL.md 覆盖成了临时库路径（doctor 因此报 Skill 不完整）。
        agents = self.tmp / "home" / ".dsh" / "AGENTS.md"
        skill = self.tmp / "home" / ".agents" / "skills" / "knowledge-first" / "SKILL.md"
        agents.parent.mkdir(parents=True, exist_ok=True)
        agents.write_text("# 原有规则\n\n<!-- AI-KNOWLEDGE:BEGIN -->\n旧块\n<!-- AI-KNOWLEDGE:END -->\n", encoding="utf-8")
        self.kb.register(agents_path=agents, skill_path=skill)
        text = agents.read_text(encoding="utf-8")
        self.assertEqual(text.count(knowledge.BEGIN), 1)
        self.assertNotIn("旧块", text)
        self.assertIn("# 原有规则", text, "受管块之外的原有规则不能被吞掉")
        self.assertTrue(skill.is_file())

    # ── 检索与恢复的剩余分支 ──
    def test_english_token_counts_as_strong_evidence(self) -> None:
        # 长中文段（>5 字）不会被当成口语短词，英文整 token 命中必须单独给强证据
        self.assertTrue(knowledge.KnowledgeBase.strong_evidence(
            "virtualbox 快照回滚之后怎么恢复", ["virtualbox"], "virtualbox 快照"))
        # 同一个词不在卡里时不能给强证据
        self.assertFalse(knowledge.KnowledgeBase.strong_evidence(
            "virtualbox 快照回滚之后怎么恢复", ["virtualbox"], "vmware 快照"))

    def test_rows_without_embedding_are_skipped_during_scoring(self) -> None:
        # 部分卡有向量、部分没有（离线降级后再联网）时，不能因为 None 抛异常
        self.kb.add(self.card("with-vector"), use_vector=False)
        self.kb.add(self.card("no-vector"), use_vector=False)

        class Model:
            def embed(self, texts):
                return [[1.0, 0.0] for _ in texts]

            def query_embed(self, texts):
                return [[1.0, 0.0] for _ in texts]

        self.kb._model = Model()
        con = sqlite3.connect(self.kb.db_path)
        con.execute("UPDATE notes SET embedding=? WHERE id='with-vector'",
                    (b"".join(__import__("struct").pack("<f", 1.0) for _ in range(2)),))
        con.commit()
        con.close()
        results, warnings = self.kb.search("内容", use_vector=True, auto_index=False)
        self.assertFalse([w for w in warnings if "语义检索失败" in w], warnings)
        self.assertTrue(results)

    def test_restore_recreates_missing_templates_directory(self) -> None:
        # templates 被外部删掉时，restore 不能崩：live 不存在就直接建回来
        shutil.rmtree(self.tmp / "templates", ignore_errors=True)
        archive = self.zip_with("no-templates.zip", [("notes/测试/t.md", CARD.format(id="t-card").encode())])
        self.kb.restore_backup(archive, use_vector=False)
        self.assertTrue((self.tmp / "templates").is_dir(), "恢复后 templates 目录必须存在")


if __name__ == "__main__":
    unittest.main()
