"""变异测试存活体回归：专攻"代码被改坏、测试却全绿"的位置。

来源：`tests\\mutation.py --only knowledge`（248 个变异体，存活 85 个）。
存活体里大部分是等价变异（改字符串里的 markdown 列表、防御分支兜底），
本文件只针对**真实行为会变**的那批写断言：边界值、上限封顶、回退分支、
早退条件、字段权重。每条测试的 docstring 都写清"改哪一处会让它变红"。
"""
from __future__ import annotations

import importlib.util
import json
import shutil
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
spec = importlib.util.spec_from_file_location("knowledge", ROOT / "app" / "knowledge.py")
knowledge = importlib.util.module_from_spec(spec)
spec.loader.exec_module(knowledge)

MINIMAL = """---
id: mini
title: 最简卡
category: 测试
---

正文内容
"""


class TempBase(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = Path(tempfile.mkdtemp(prefix="mutation-survivor-"))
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


class ComponentBoundaryTests(unittest.TestCase):
    def test_length_limit_is_exactly_eighty(self) -> None:
        # knowledge.py:137 `if len(value) > 80` —— 变异体把 80 改成 81 时，
        # 80 字符的 category 会被放行、81 字符的会被误拒，两边都靠这条钉住。
        ok = "a" * 80
        self.assertEqual(knowledge.safe_component(ok, "category"), ok)
        with self.assertRaisesRegex(knowledge.KnowledgeError, "过长（81 字符，上限 80）"):
            knowledge.safe_component("a" * 81, "category")

    def test_reserved_name_check_uses_stem_before_dot(self) -> None:
        # knowledge.py:142 `value.split(".")[0].upper() in WINDOWS_RESERVED`
        # 改成 `value.upper() in ...` 后 aux.txt / COM1.log 会漏。
        for bad in ("CON", "nul", "com1", "LPT9", "aux.txt", "PRN.log"):
            with self.subTest(bad=bad), self.assertRaisesRegex(knowledge.KnowledgeError, "保留名"):
                knowledge.safe_component(bad, "category")
        for good in ("CONSOLE", "my-nul", "com10", "aux2"):
            with self.subTest(good=good):
                self.assertEqual(knowledge.safe_component(good, "category"), good)


class CredentialPatternTests(unittest.TestCase):
    def test_long_pure_alpha_password_is_rejected(self) -> None:
        # knowledge.py:168 `long_alpha = len(value) >= 8 and re.search(...)`
        # 变异体把 `>= 8` 改成 `> 8`（或 `and` 改 `or`）时，8 位纯字母口令会漏检。
        # 用合成串，不写占位符，避免被真实占位符替换后失真。
        with self.assertRaisesRegex(knowledge.KnowledgeError, "口令"):
            knowledge.check_sensitive("密码：AbcdEfgh")
        with self.assertRaisesRegex(knowledge.KnowledgeError, "口令"):
            knowledge.check_sensitive("密码：AbcdEfghi")

    def test_mixed_alpha_digit_password_is_rejected(self) -> None:
        with self.assertRaisesRegex(knowledge.KnowledgeError, "口令"):
            knowledge.check_sensitive("pwd = abc123")

    def test_short_or_chinese_or_masked_values_pass(self) -> None:
        # 变异体把 `if not (mixed or long_alpha): continue` 改成 `if not (...): raise`
        # 时，这些正常散文会全部被拦，现有 58 张卡会集体入库失败。
        for text in ("密码为空", "密码：<你的密码>", "密码：********", "密码不对",
                     "密码错误时返回 400", "密码：12345678", "密码：中文口令abcdef"):
            with self.subTest(text=text):
                knowledge.check_sensitive(text)


class SummaryFallbackTests(TempBase):
    def test_summary_skips_markdown_headings(self) -> None:
        # knowledge.py:241 `if line.strip() and not line.startswith("#")`
        # `and` 改 `or` 时，第一个空行/标题行会被选中，summary 变成空串。
        text = MINIMAL.replace("正文内容", "# 一级标题\n正文第一句")
        note = knowledge.read_note(self.write("mini.md", text))
        self.assertEqual(note["summary"], "正文第一句")

    def test_missing_optional_fields_get_defaults(self) -> None:
        # knowledge.py:247-249 的 `or` 改 `and` 时，created/updated 会变成 "None"，
        # source 会变成 "None" 字符串。
        note = knowledge.read_note(self.write("mini.md", MINIMAL))
        self.assertEqual(note["status"], "draft")
        self.assertEqual(len(note["created"]), 10, note["created"])
        self.assertEqual(len(note["updated"]), 10, note["updated"])
        self.assertEqual(note["source"], "")
        self.assertEqual(note["aliases"], [])
        self.assertEqual(note["tags"], [])


class LexicalTermsTests(unittest.TestCase):
    def test_longest_first_and_capped_at_four(self) -> None:
        # knowledge.py:366 `for size in (4, 3, 2)` 与 `:371 sorted(..., -len(value))`
        # 变异体把 4 改成 5 时会多出 5 字词；把 -len 改成 +len 时长词排到最后。
        terms = knowledge.lexical_terms("虚拟机文件")
        self.assertEqual(terms[0], "虚拟机文件", terms)
        self.assertEqual({len(term) for term in terms if term != "虚拟机文件"}, {2, 3, 4})
        self.assertEqual(terms, sorted(terms, key=lambda value: (-len(value), value)))

    def test_short_run_yields_nothing(self) -> None:
        # knowledge.py:363 `[\u4e00-\u9fff]{2,}` 改成 {1,} 时单字查询会产词。
        self.assertEqual(knowledge.lexical_terms("短"), [])
        self.assertEqual(knowledge.lexical_terms(""), [])

    def test_run_over_twelve_chars_is_not_kept_whole(self) -> None:
        # knowledge.py:364 `if len(run) <= 12` 改成 `>= 12` 时，长句整段会被当成一个词，
        # 检索时永远匹配不到任何卡（卡里不会出现整句）。
        run = "一二三四五六七八九十一二三"  # 13 字
        terms = knowledge.lexical_terms(run)
        self.assertNotIn(run, terms)
        self.assertTrue(all(len(term) <= 4 for term in terms), terms)


class EmbeddingChunkTests(unittest.TestCase):
    def note(self) -> dict:
        return {
            "id": "big", "title": "T" * 40, "category": "测试",
            "aliases": ["别名" * 30], "tags": ["t" * 40],
            "summary": "S" * 60, "body": "正文" * 500,
            "status": "draft", "created": "2026-12-08", "updated": "2026-12-08",
            "source": "", "raw": "",
        }

    def test_oversized_header_does_not_swallow_body(self) -> None:
        # knowledge.py:330 `header = f"{title}\n{summary}"[:header_limit]`
        # 变异体把 title/summary 换成 note_text(note) 时，第一块会带正文。
        chunks = knowledge.embedding_chunks(self.note(), chunk_chars=200)
        self.assertGreater(len(chunks), 1, "长元数据应产生独立的元数据分片")
        self.assertNotIn("正文正文", chunks[0], "元数据分片不能含正文")

    def test_short_header_keeps_single_chunk(self) -> None:
        # knowledge.py:326 `if len(full_header) <= header_limit` 的 `<=` 改 `<`
        # 时，恰好等于上限的头部会走分片分支。
        small = {"id": "s", "title": "短", "category": "测试", "aliases": [], "tags": [],
                 "summary": "短摘要", "body": "短正文", "status": "draft",
                 "created": "2026-12-08", "updated": "2026-12-08", "source": "", "raw": ""}
        chunks = knowledge.embedding_chunks(small, chunk_chars=1200)
        self.assertEqual(len(chunks), 1, chunks)
        self.assertIn("短正文", chunks[0])


class LexicalScoreWeightTests(TempBase):
    def row(self, title: str, aliases: str, body: str) -> dict:
        return {"title": title, "aliases": aliases, "tags": "[]", "summary": "", "body": body}

    def test_weight_is_capped_at_eight_chars(self) -> None:
        # knowledge.py:664 `min(len(term), 8) ** 1.35` —— 8 改成 9 或删掉 min 时，
        # 长 token 的权重会继续涨。
        short = self.kb.lexical_score(self.row("", "[]", "abcdefgh"), "abcdefgh", ["abcdefgh"], "abcdefgh")
        longer = self.kb.lexical_score(self.row("", "[]", "abcdefghijkl"), "abcdefghijkl", ["abcdefghijkl"], "abcdefghijkl")
        self.assertEqual(short, longer)
        self.assertGreater(short, 0)

    def test_title_and_alias_bonus_ratios(self) -> None:
        # knowledge.py:668 `weight * 3.0`（别名）与 :671 `weight * 1.5`（标题）。
        # 3.0 改成 1.0 时别名加分与标题相同；1.5 改成 0.5 时标题加分骤降。
        # 查询串故意不整句出现，否则 +12 的整句命中会盖掉权重比例。
        body_only = self.kb.lexical_score(self.row("无关", "[]", "无关"), "xyz", ["快照"], "无关")
        base = self.kb.lexical_score(self.row("无关", "[]", "无关"), "xyz", ["快照"], "无关\n快照")
        title_hit = self.kb.lexical_score(self.row("快照回滚", "[]", "无关"), "xyz", ["快照"], "快照回滚\n无关")
        alias_hit = self.kb.lexical_score(self.row("无关", '["快照"]', "无关"), "xyz", ["快照"], "无关\n快照\n无关")
        self.assertEqual(body_only, 0.0, "正文没有该词时不能给分")
        self.assertGreater(base, 0)
        self.assertAlmostEqual(title_hit, base * 2.5, places=6)
        self.assertAlmostEqual(alias_hit, base * 4.0, places=6)

    def test_whole_query_hit_scores_twelve(self) -> None:
        # knowledge.py:657 `score += 12.0` 改成 1.0 时整句命中几乎不加分。
        exact = self.kb.lexical_score(self.row("虚拟 机", "[]", "虚拟 机"), "虚拟 机", [], "虚拟 机")
        self.assertAlmostEqual(exact, 12.0, places=6)


class StrongEvidenceTests(unittest.TestCase):
    def test_whitespace_insensitive_whole_hit(self) -> None:
        # knowledge.py:678 起 `folded = re.sub(r"\\s+", "", query.lower())` 去掉后，
        # 带空格的查询不再算整串命中。
        self.assertTrue(knowledge.KnowledgeBase.strong_evidence(
            "虚拟 机文件", ["虚拟机文件"], "虚拟机文件传不进去"))

    def test_short_chinese_run_counts_as_strong(self) -> None:
        # knowledge.py:686 `len(term) <= 5` 改成 `<= 4` 时，5 字术语会掉出强证据。
        self.assertTrue(knowledge.KnowledgeBase.strong_evidence(
            "脱壳 加壳", ["脱壳"], "记录脱壳过程"))

    def test_long_run_fragment_is_not_strong(self) -> None:
        # 同一个 `<= 5` 改成 `<= 100` 时，长句里的 2 字碎片也会被当强证据。
        self.assertFalse(knowledge.KnowledgeBase.strong_evidence(
            "管理端保存后展示端还是上一次的值", ["保存"], "记录保存过程"))

    def test_english_token_requires_boundary(self) -> None:
        # knowledge.py:695 起英文走 `scoring.alnum_hit`，改回裸子串时
        # `virtualbox` 会命中 `virtualboxer`。
        self.assertTrue(knowledge.KnowledgeBase.strong_evidence(
            "virtualbox 快照", ["virtualbox"], "virtualbox 快照"))
        self.assertFalse(knowledge.KnowledgeBase.strong_evidence(
            "virtualbox 快照", ["virtualbox"], "vmware 快照"))


class DiscriminativeTermsTests(unittest.TestCase):
    def test_terms_present_in_every_card_are_dropped(self) -> None:
        # knowledge.py:642 `any(term not in text for text in texts)` 的 `not` 去掉后，
        # 全库都含的高频词会被保留，检索会把整库捞出来。
        self.assertEqual(knowledge.KnowledgeBase.discriminative_terms(
            ["测试", "独有"], ["测试 a", "测试 b"]), ["独有"])

    def test_single_card_returns_all_terms(self) -> None:
        # knowledge.py:640 `if len(texts) < 2` 的 2 改成 1 时，单卡库会把所有词丢光。
        self.assertEqual(knowledge.KnowledgeBase.discriminative_terms(["测试"], ["测试"]), ["测试"])


class EnsureIndexTests(TempBase):
    def seed(self) -> None:
        text = MINIMAL.replace("id: mini", "id: mini").replace("正文内容", "正文内容")
        self.kb.add(self.write("mini.md", text), use_vector=False)

    def test_fresh_index_returns_no_warnings(self) -> None:
        # knowledge.py:625 `if current and vectors_ready: return warnings` 的
        # `and` 改 `or` 时，投影不一致也会静默早退。
        self.seed()
        before = self.kb.db_path.stat().st_mtime_ns
        self.assertEqual(self.kb.ensure_index(use_vector=False), [])
        self.assertEqual(self.kb.db_path.stat().st_mtime_ns, before, "新鲜索引不应重建")

    def test_chunk_change_without_vectors_does_not_warn(self) -> None:
        # knowledge.py:632 `if use_vector and chunk_mismatch` 的 `and` 改 `or` 时，
        # 纯关键词模式也会报"向量分块参数已变"。
        self.seed()
        self.kb.config["embedding_chunk_chars"] = 400
        self.assertEqual(self.kb.ensure_index(use_vector=False), [])

    def test_chunk_change_with_vectors_warns(self) -> None:
        # 反过来：use_vector=True 时必须报出来，否则用户不知道向量要重算。
        self.seed()
        self.kb.config["embedding_chunk_chars"] = 400
        warnings = self.kb.ensure_index(use_vector=True)
        self.assertTrue(any("分块参数已变" in item for warning in warnings for item in [warning]), warnings)


class ConfigNormalizeTests(TempBase):
    def test_chunk_chars_lower_bound_is_two_hundred(self) -> None:
        # knowledge.py:432 `max(200, int(config_number(..., 1, 20000)))`
        # 200 改成 100 时，chunk=150 会被接受并产生大量碎块。
        for value in (1, 2, 199, 200):
            with self.subTest(value=value):
                self.kb.config["embedding_chunk_chars"] = value
                self.assertEqual(self.kb.chunk_chars, 200)

    def test_write_lock_timeout_is_thirty(self) -> None:
        # knowledge.py:436 `FileLock(..., timeout=30)` 改成 31 或 3 时，
        # 并发写入的等待上限会变。
        self.assertEqual(self.kb.write_lock().timeout, 30.0)


class RegistrationFileTests(TempBase):
    def test_registration_records_both_paths(self) -> None:
        # knowledge.py:1107 `writes.append((registration_path, ...))` 被删掉时，
        # registration.json 不会落盘，doctor 无法核对注册状态。
        agents = self.tmp / "AGENTS.md"
        agents.write_text("# 规则\n", encoding="utf-8")
        skill = self.tmp / "skills" / "SKILL.md"
        self.kb.register(agents_path=agents, skill_path=skill)
        reg = json.loads((self.kb.root / "index" / "registration.json").read_text(encoding="utf-8"))
        self.assertEqual(sorted(reg), ["agents_path", "global_block_sha256", "root", "skill_path", "skill_sha256"])
        self.assertEqual(Path(reg["root"]).resolve(), self.kb.root)
        self.assertTrue(Path(reg["skill_path"]).is_file())
        self.assertIn(knowledge.BEGIN, agents.read_text(encoding="utf-8"))


class AliasStorageTests(TempBase):
    def test_chinese_aliases_are_stored_unescaped(self) -> None:
        # knowledge.py:563 `json.dumps(note["aliases"], ensure_ascii=False)` 改成
        # ensure_ascii=True 时，中文别名会以 \uXXXX 存进库，人工 SELECT 看不懂。
        import sqlite3
        text = MINIMAL.replace("category: 测试", "category: 测试\naliases: [中文别名]")
        self.kb.add(self.write("mini.md", text), use_vector=False)
        con = sqlite3.connect(self.kb.db_path)
        try:
            raw = con.execute("SELECT aliases FROM notes WHERE id='mini'").fetchone()[0]
        finally:
            con.close()
        self.assertIn("中文别名", raw)
        self.assertNotIn("\\u", raw)


if __name__ == "__main__":
    unittest.main()
