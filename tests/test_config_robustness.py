"""配置健壮性：坏 config 必须当场报错，不许静默降级或抛裸异常。

抓的是三类真 bug（都由 experiments/retrieval-bench/sweep_config.py 扫出来）：
1. config.json 顶层不是对象 → `{**default, **loaded}` 抛裸 TypeError，调用方不知道哪个文件坏了。
2. coverage_weight 写成 "nan"/Infinity → 分数全 NaN，`json.dumps(allow_nan=False)` 失败。
3. model 写成 null/list → sqlite 抛 IntegrityError/ProgrammingError，不是 KnowledgeError。
"""
from __future__ import annotations

import json
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "app"))

import knowledge as K  # noqa: E402

GOOD_CONFIG = {
    "model": "BAAI/bge-small-zh-v1.5", "threads": 4,
    "semantic_min_score": 0.556, "lexical_min_score": 0.0,
    "weak_evidence_min_score": 0.50, "coverage_min_score": 0.35,
    "coverage_weight": 0.40, "embedding_chunk_chars": 1200,
}


class ConfigRobustness(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = Path(tempfile.mkdtemp(prefix="cfg-test-"))

    def tearDown(self) -> None:
        import shutil
        shutil.rmtree(self.tmp, ignore_errors=True)

    def make(self, raw: str) -> K.KnowledgeBase:
        (self.tmp / "config.json").write_text(raw, encoding="utf-8")
        return K.KnowledgeBase(self.tmp)

    def assert_config_error(self, raw: str, fragment: str) -> None:
        with self.assertRaises(K.KnowledgeError) as ctx:
            self.make(raw)
        self.assertIn(fragment, str(ctx.exception))

    # ---- 顶层结构 ----

    def test_non_object_config_is_wrapped_error(self) -> None:
        for raw in ("[]", "null", '"hi"', "123"):
            with self.subTest(raw=raw):
                self.assert_config_error(raw, "配置必须是 JSON 对象")

    def test_broken_json_is_wrapped_error(self) -> None:
        self.assert_config_error("{oops", "配置读取失败")
        self.assert_config_error("", "配置读取失败")

    # ---- 数值字段 ----

    def test_nan_and_infinity_are_rejected(self) -> None:
        for literal in ("NaN", "Infinity", "-Infinity"):
            for key in ("coverage_weight", "semantic_min_score", "weak_evidence_min_score"):
                with self.subTest(literal=literal, key=key):
                    raw = json.dumps({**GOOD_CONFIG, key: 0.4}).replace(
                        f'"{key}": 0.4', f'"{key}": {literal}')
                    self.assert_config_error(raw, "不能是 NaN/Inf")

    def test_string_number_is_rejected_not_coerced(self) -> None:
        # 手改 config 常写成 "0.5"，静默转换会掩盖拼写错误
        self.assert_config_error(json.dumps({**GOOD_CONFIG, "coverage_weight": "0.5"}),
                                 "必须是数字")

    def test_bool_is_rejected_not_treated_as_number(self) -> None:
        # True 是 int 的子类，不显式排除会把 true 当成 1.0
        self.assert_config_error(json.dumps({**GOOD_CONFIG, "coverage_weight": True}),
                                 "必须是数字")

    def test_out_of_range_is_rejected(self) -> None:
        cases = [("coverage_weight", -1), ("coverage_weight", 2),
                 ("semantic_min_score", 2), ("semantic_min_score", -0.1),
                 ("weak_evidence_min_score", 5), ("coverage_min_score", 1.5),
                 ("lexical_min_score", 1e9), ("threads", 0), ("threads", 1000)]
        for key, value in cases:
            with self.subTest(key=key, value=value):
                self.assert_config_error(json.dumps({**GOOD_CONFIG, key: value}), "超出范围")

    # ---- 字符串字段 ----

    def test_model_must_be_non_empty_string(self) -> None:
        for value in (None, "", "   ", 123, ["a"], {"a": 1}):
            with self.subTest(value=value):
                self.assert_config_error(json.dumps({**GOOD_CONFIG, "model": value}),
                                         "model 必须是非空字符串")

    # ---- 正常路径与规范化 ----

    def test_normal_config_is_accepted_and_normalized(self) -> None:
        kb = self.make(json.dumps(GOOD_CONFIG))
        self.assertEqual(kb.semantic_min, 0.556)
        self.assertEqual(kb.coverage_weight, 0.40)
        self.assertEqual(kb.chunk_chars, 1200)
        self.assertEqual(kb.model_name, "BAAI/bge-small-zh-v1.5")
        # 规范化后的值写回 config，后续读取点看到的都是干净数值
        self.assertIsInstance(kb.config["coverage_weight"], float)

    def test_missing_optional_keys_fall_back_to_constants(self) -> None:
        kb = self.make(json.dumps({"model": "BAAI/bge-small-zh-v1.5"}))
        self.assertEqual(kb.semantic_min, K.DEFAULT_SEMANTIC_MIN)
        self.assertEqual(kb.coverage_min, K.DEFAULT_COVERAGE_MIN)
        self.assertEqual(kb.coverage_weight, K.DEFAULT_COVERAGE_WEIGHT)
        self.assertEqual(kb.weak_min, K.DEFAULT_WEAK_EVIDENCE_MIN)

    def test_missing_file_uses_defaults(self) -> None:
        kb = K.KnowledgeBase(self.tmp)  # 没有 config.json
        self.assertEqual(kb.semantic_min, K.DEFAULT_SEMANTIC_MIN)
        self.assertEqual(kb.threads, 4)

    def test_chunk_chars_floors_at_200_instead_of_rejecting(self) -> None:
        # 传 80 是有意的压力测试（头部会占满分块），保持夹到 200 的既有语义
        kb = self.make(json.dumps({**GOOD_CONFIG, "embedding_chunk_chars": 80}))
        self.assertEqual(kb.chunk_chars, 200)

    def test_chunk_chars_rejects_non_numeric(self) -> None:
        self.assert_config_error(json.dumps({**GOOD_CONFIG, "embedding_chunk_chars": "1200"}),
                                 "必须是数字")


if __name__ == "__main__":
    unittest.main(verbosity=2)
