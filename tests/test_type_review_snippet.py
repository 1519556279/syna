"""卡片类型 / 今日回看 / 可解释检索（snippet + match_type）三块新能力的回归测试。

覆盖点：
  * type 校验（缺省 fact、大小写归一、非法值报错）、旧库缺 type 列时自动重建、检索结果带 type
  * review/daily 的当日稳定性、去重、limit 边界、状态加权、坏日期降级、参数类型守卫
  * snippet 的空正文 / 超长截断 / HTML 转义 / 高亮标记 / 命中在尾部时的前省略号
  * /api/cards?type= 过滤与 /api/review/daily 契约（走 test_api_security 的临时实例）
"""
from __future__ import annotations

import importlib.util
import http.client
import json
import os
import shutil
import sqlite3
import sys
import tempfile
import threading
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
spec = importlib.util.spec_from_file_location("knowledge", ROOT / "app" / "knowledge.py")
knowledge = importlib.util.module_from_spec(spec)
spec.loader.exec_module(knowledge)
sys.modules["knowledge"] = knowledge

SNIPPET_MARKS = ("[[", "]]", "…")


def card_md(cid: str, *, type=None, status: str = "draft", updated: str = "2026-12-07",
            body: str = "正文内容", title: str | None = None) -> str:
    head = ["---", f"id: {cid}", f"title: {title or ('标题 ' + cid)}", "category: 测试",
            "aliases: [别名]", "tags: [test]", "summary: 摘要 " + cid, f"status: {status}"]
    if type is not None:
        head.append(f"type: {type}")
    head += [f"created: {updated}", f"updated: {updated}", "source: 测试", "---", "", "# 正文", body, ""]
    return "\n".join(head)


def snippet_width(text: str) -> int:
    """去掉高亮标记与省略号后的窗口字数（用来验证 ≤160 的上限）。"""
    for mark in SNIPPET_MARKS:
        text = text.replace(mark, "")
    return len(text)


class TempBase(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = Path(tempfile.mkdtemp(prefix="type-review-snippet-"))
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

    def add(self, cid: str, **kwargs) -> Path:
        return self.kb.add(self.write(cid + ".md", card_md(cid, **kwargs)), use_vector=False)


class TypeFieldTests(TempBase):
    def test_missing_type_defaults_to_fact(self) -> None:
        self.add("no-type")
        note = knowledge.read_note(next((self.tmp / "notes").rglob("no-type.md")))
        self.assertEqual(note["type"], "fact")

    def test_type_is_normalized_and_validated(self) -> None:
        self.add("upper-type", type="Fact")
        note = knowledge.read_note(next((self.tmp / "notes").rglob("upper-type.md")))
        self.assertEqual(note["type"], "fact")          # 大小写归一，不写进索引成 Fact
        path = self.write("bad-type.md", card_md("bad-type", type="factt"))
        with self.assertRaises(knowledge.KnowledgeError):
            knowledge.read_note(path)                   # 拼错必须报错，不能静默变 fact

    def test_index_stores_type_and_old_index_rebuilds(self) -> None:
        self.add("proc-card", type="procedure", body="虚拟机里文件传不进去")
        con = sqlite3.connect(self.kb.db_path)
        try:
            cols = [row[1] for row in con.execute("PRAGMA table_info(notes)")]
            self.assertIn("type", cols)
            self.assertEqual(con.execute("SELECT type FROM notes WHERE id='proc-card'").fetchone()[0], "procedure")
            # 模拟老版本索引（没有 type 列）：ensure_index 必须识别出投影不一致并重建
            con.execute("DROP INDEX idx_notes_type")
            con.execute("ALTER TABLE notes DROP COLUMN type")
            con.commit()
        finally:
            con.close()
        self.kb.ensure_index(use_vector=False)
        con = sqlite3.connect(self.kb.db_path)
        try:
            cols = [row[1] for row in con.execute("PRAGMA table_info(notes)")]
            self.assertIn("type", cols)
        finally:
            con.close()

    def test_search_results_carry_type(self) -> None:
        self.add("proc-search", type="procedure", body="虚拟机里文件传不进去")
        self.add("dec-search", type="decision", body="虚拟机方案定为 vbox")
        results, _ = self.kb.search("虚拟机", limit=5, use_vector=False)
        self.assertTrue(results)
        self.assertTrue(all(item["type"] in knowledge.NOTE_TYPES for item in results))

    def test_row_helpers_tolerate_missing_columns(self) -> None:
        self.assertEqual(knowledge.field_str({"a": 1}, "type"), "")
        self.assertEqual(knowledge.field_str({"type": None}, "type"), "")
        self.assertEqual(knowledge.note_type({"type": None}), "fact")
        self.assertEqual(knowledge.note_type({"type": ""}), "fact")
        self.assertEqual(knowledge.note_type({"type": "decision"}), "decision")


class DailyReviewTests(TempBase):
    def seed(self) -> None:
        for index in range(5):
            self.add(f"card-{index}", updated="2026-12-01", body=f"正文 {index}")

    def test_stable_within_day_and_unique(self) -> None:
        self.seed()
        first = self.kb.review_daily(limit=3, day="2026-12-09")
        again = self.kb.review_daily(limit=3, day="2026-12-09")
        self.assertEqual(first, again)                 # 同一天同库 → 完全一致
        ids = [card["id"] for card in first["cards"]]
        self.assertEqual(len(ids), 3)
        self.assertEqual(len(set(ids)), 3)             # 不重复
        self.assertEqual(first["total"], 5)
        self.assertEqual(first["day"], "2026-12-09")
        self.assertEqual(first["limit"], 3)
        self.assertEqual(set(first["cards"][0]), {"id", "title", "category", "type", "status",
                                                  "summary", "updated", "path", "idle_days"})

    def test_seed_rotates_across_days(self) -> None:
        self.seed()
        seen = {json.dumps(self.kb.review_daily(limit=3, day=f"2026-12-{d:02d}")["cards"],
                           ensure_ascii=False) for d in range(9, 16)}
        self.assertGreater(len(seen), 1)               # 换一天会轮换，不是永远同一批

    def test_priority_prefers_stale_and_needs_retest(self) -> None:
        self.add("fresh-retest", status="needs-retest", updated="2026-12-08", body="待复测")
        self.add("stale-plain", updated="2026-11-01", body="很久没看")
        self.add("fresh-plain", updated="2026-12-08", body="昨天刚看")
        cards = self.kb.review_daily(limit=2, day="2026-12-09")["cards"]
        ids = [card["id"] for card in cards]
        self.assertIn("fresh-retest", ids)             # needs-retest 加权进前列
        self.assertIn("stale-plain", ids)
        self.assertNotIn("fresh-plain", ids)

    def test_limit_and_bad_day_and_bad_dates(self) -> None:
        self.add("bad-date", updated="not-a-date")
        self.assertEqual(self.kb.review_daily(limit=0, day="2026-12-09")["cards"], [])
        card = self.kb.review_daily(limit=1, day="2026-12-09")["cards"][0]
        self.assertEqual(card["idle_days"], 0)         # 坏日期按今天算，不炸
        with self.assertRaises(knowledge.KnowledgeError):
            self.kb.review_daily(limit="3")
        with self.assertRaises(knowledge.KnowledgeError):
            self.kb.review_daily(limit=True)
        with self.assertRaises(knowledge.KnowledgeError):
            self.kb.review_daily(day=20261209)

    def test_default_day_is_today(self) -> None:
        self.add("today-card")
        self.assertEqual(self.kb.review_daily(limit=1)["day"], knowledge.date.today().isoformat())


class SnippetTests(TempBase):
    def row(self, **kwargs) -> dict:
        base = {"title": "标题", "summary": "摘要", "body": "", "aliases": "[]", "tags": "[]"}
        base.update(kwargs)
        return base

    def test_empty_card_gives_empty_snippet(self) -> None:
        self.assertEqual(knowledge.make_snippet(self.row(title="", summary=""), ["虚拟机"]), "")

    def test_long_body_is_truncated_to_window(self) -> None:
        body = "前" * 300 + "命中词" + "后" * 300
        snippet = knowledge.make_snippet(self.row(body=body), ["命中词"])
        self.assertLessEqual(snippet_width(snippet), knowledge.SNIPPET_CHARS)
        self.assertIn("[[命中词]]", snippet)
        self.assertTrue(snippet.startswith("…"))
        self.assertTrue(snippet.endswith("…"))

    def test_html_is_escaped_before_marking(self) -> None:
        body = "<script>alert(1)</script> 虚拟机里文件传不进去"
        snippet = knowledge.make_snippet(self.row(body=body), ["虚拟机"])
        self.assertNotIn("<script>", snippet)
        self.assertIn("&lt;script&gt;", snippet)
        self.assertIn("[[虚拟机]]", snippet)

    def test_hit_at_head_has_no_leading_ellipsis(self) -> None:
        snippet = knowledge.make_snippet(self.row(title="虚拟机", body="短正文"), ["虚拟机"])
        self.assertFalse(snippet.startswith("…"))
        self.assertTrue(snippet.startswith("[[虚拟机]]"))
        self.assertNotIn("…", snippet)

    def test_no_hit_falls_back_to_head_window(self) -> None:
        snippet = knowledge.make_snippet(self.row(body="完全没有关键词的正文"), ["不存在"])
        self.assertNotIn("[[", snippet)
        self.assertTrue(snippet.startswith("标题"))

    def test_empty_unit_is_ignored(self) -> None:
        snippet = knowledge.make_snippet(self.row(title="虚拟机", body="虚拟机里文件传不进去"), ["", "虚拟机"])
        self.assertIn("[[虚拟机]]", snippet)
        self.assertNotIn("[[]]", snippet)

    def test_parse_day_falls_back(self) -> None:
        self.assertEqual(knowledge.parse_day("2026-12-09"), knowledge.date(2026, 12, 9))
        self.assertEqual(knowledge.parse_day("2026-12-09T10:00:00"), knowledge.date(2026, 12, 9))
        self.assertEqual(knowledge.parse_day("nope", knowledge.date(2026, 1, 2)), knowledge.date(2026, 1, 2))
        self.assertEqual(knowledge.parse_day("nope"), knowledge.date.today())


class SearchExplainTests(TempBase):
    def test_search_keeps_old_fields_and_adds_explainability(self) -> None:
        self.add("proc-explain", type="procedure", body="虚拟机里文件传不进去，用共享目录")
        results, _ = self.kb.search("虚拟机", limit=3, use_vector=False)
        self.assertTrue(results)
        item = results[0]
        for key in ("id", "title", "category", "summary", "aliases", "status", "updated", "path",
                    "score", "semantic", "coverage", "lexical", "match"):
            self.assertIn(key, item)                   # 旧字段一个不少
        self.assertIsInstance(item["match"], str)
        self.assertIn("关键词覆盖", item["match"])       # 前端 chip 契约不变
        self.assertIn(item["match_type"], ("semantic", "lexical", "both"))
        self.assertIsInstance(item["match_score"], float)
        self.assertEqual(item["type"], "procedure")
        self.assertIn("[[虚拟机]]", item["snippet"])
        self.assertLessEqual(snippet_width(item["snippet"]), knowledge.SNIPPET_CHARS)


class ApiContractTests(unittest.TestCase):
    """独立临时实例（随机端口 + 自己的 temp 根），验证两条新接口契约。

    不复用 test_api_security 的实例：全量 discover 跑到这里时它已经 tearDownModule
    （端口关闭、temp 根已删），复用会 ConnectionRefused。
    """

    @classmethod
    def setUpClass(cls) -> None:
        cls.tmp = Path(tempfile.mkdtemp(prefix="type-api-"))
        for sub in ("notes/测试", "imports/inbox", "index", "backups", "downloads"):
            (cls.tmp / sub).mkdir(parents=True, exist_ok=True)
        shutil.copyfile(ROOT / "config.json", cls.tmp / "config.json")
        cls._env = {key: os.environ.get(key) for key in ("MB_ROOT", "MB_DOWNLOADS", "MB_VERSION_FILE")}
        os.environ["MB_ROOT"] = str(cls.tmp)
        os.environ["MB_DOWNLOADS"] = str(cls.tmp / "downloads")
        os.environ["MB_VERSION_FILE"] = str(cls.tmp / "version.json")
        spec = importlib.util.spec_from_file_location("server_type_probe", ROOT / "desktop" / "server.py")
        cls.server = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(cls.server)
        (cls.tmp / "notes" / "测试" / "type-api-probe.md").write_text(
            card_md("type-api-probe", type="procedure", body="接口过滤探测正文"), encoding="utf-8")
        cls.httpd = cls.server.ThreadingHTTPServer(("127.0.0.1", 0), cls.server.Handler)
        cls.httpd.daemon_threads = True
        cls.port = cls.httpd.server_address[1]
        cls.thread = threading.Thread(target=cls.httpd.serve_forever, daemon=True)
        cls.thread.start()

    @classmethod
    def tearDownClass(cls) -> None:
        try:
            cls.httpd.shutdown()
            cls.httpd.server_close()
        except Exception:  # noqa: BLE001
            pass
        for key, value in cls._env.items():
            if value is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = value
        shutil.rmtree(cls.tmp, ignore_errors=True)

    def get(self, path: str) -> tuple[int, dict]:
        last: Exception | None = None
        for _ in range(3):
            conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=15)
            try:
                conn.request("GET", path)
                resp = conn.getresponse()
                return resp.status, json.loads(resp.read() or b"{}")
            except (ConnectionResetError, http.client.RemoteDisconnected, BrokenPipeError) as exc:
                last = exc
            finally:
                conn.close()
        raise AssertionError(f"GET {path} 连不上: {last}")

    def test_cards_type_filter(self) -> None:
        status, data = self.get("/api/cards?type=procedure")
        self.assertEqual(status, 200)
        cards = data["cards"]
        self.assertTrue(cards)
        self.assertTrue(all(card["type"] == "procedure" for card in cards))
        self.assertIn("type-api-probe", [card["id"] for card in cards])
        status, data = self.get("/api/cards?type=decision")
        self.assertEqual(status, 200)
        self.assertEqual(data["cards"], [])
        status, data = self.get("/api/cards")
        self.assertEqual(status, 200)
        self.assertTrue(all("type" in card for card in data["cards"]))

    def test_cards_bad_type_is_400(self) -> None:
        status, data = self.get("/api/cards?type=bogus")
        self.assertEqual(status, 400)
        self.assertIn("type must be one of", data["error"])

    def test_review_daily_contract(self) -> None:
        status, data = self.get("/api/review/daily?limit=2")
        self.assertEqual(status, 200)
        self.assertEqual(set(data), {"day", "limit", "total", "cards"})
        self.assertEqual(data["limit"], 2)
        self.assertLessEqual(len(data["cards"]), 2)
        self.assertEqual([card["id"] for card in data["cards"]], ["type-api-probe"])
        status, _ = self.get("/api/review/daily?limit=abc")
        self.assertEqual(status, 400)


if __name__ == "__main__":
    unittest.main()
