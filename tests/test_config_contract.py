"""配置契约：config.json 与代码读取点必须一一对齐。

抓的是一类真 bug：代码里 `config.get("key", 14.0)` 的 key 拼错或默认值另写一份，
于是 config.json 改了不生效、删了不报错、默认值悄悄覆盖用户设置。
"""
from __future__ import annotations

import ast
import importlib.util
import json
import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
APP = ROOT / "app"
CONFIG = json.loads((ROOT / "config.json").read_text(encoding="utf-8"))

# 只用于文档/元数据，代码不读也不算漏读
META_KEYS = {"version", "platform", "notes_are_source_of_truth"}

RANGES = {
    "semantic_min_score": (0.0, 1.0),
    "lexical_min_score": (0.0, 100.0),
    "weak_evidence_min_score": (0.0, 1.0),
    "threads": (1, 64),
    "embedding_chunk_chars": (200, 20000),
}


def load(name: str, filename: str):
    spec = importlib.util.spec_from_file_location(name, APP / filename)
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


def scan_reads() -> dict[str, list[tuple[str, str | None]]]:
    """返回 {config 键: [(文件名, 默认值表达式或 None)]}。"""
    reads: dict[str, list[tuple[str, str | None]]] = {}
    for path in sorted(APP.glob("*.py")):
        tree = ast.parse(path.read_text(encoding="utf-8"))
        for node in ast.walk(tree):
            if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute):
                owner = node.func.value
                if not (isinstance(owner, ast.Attribute) and owner.attr == "config"):
                    continue
                if node.func.attr == "get" and node.args:
                    key = node.args[0]
                    if isinstance(key, ast.Constant) and isinstance(key.value, str):
                        default = ast.unparse(node.args[1]) if len(node.args) > 1 else None
                        reads.setdefault(key.value, []).append((path.name, default))
            elif isinstance(node, ast.Subscript) and isinstance(node.value, ast.Attribute):
                if node.value.attr != "config":
                    continue
                key = node.slice
                if isinstance(key, ast.Constant) and isinstance(key.value, str):
                    reads.setdefault(key.value, []).append((path.name, None))
    return reads


class ConfigContract(unittest.TestCase):
    def test_every_code_key_exists_in_config(self) -> None:
        missing = sorted(set(scan_reads()) - set(CONFIG))
        self.assertEqual(missing, [], f"代码读取了 config.json 里不存在的键（拼写错误会静默走默认值）: {missing}")

    def test_every_config_key_is_used_or_metadata(self) -> None:
        unused = sorted(set(CONFIG) - set(scan_reads()) - META_KEYS)
        self.assertEqual(unused, [], f"config.json 里有代码从不读取的键（死配置，改了不起作用）: {unused}")

    def test_defaults_match_module_constants(self) -> None:
        knowledge = load("knowledge", "knowledge.py")
        reads = scan_reads()
        for key, name in (("semantic_min_score", "DEFAULT_SEMANTIC_MIN"),
                          ("lexical_min_score", "DEFAULT_LEXICAL_MIN"),
                          ("weak_evidence_min_score", "DEFAULT_WEAK_EVIDENCE_MIN")):
            defaults = {default for _, default in reads[key] if default is not None}
            self.assertEqual(defaults, {name},
                             f"{key} 的代码默认值必须引用常量 {name}，实际是 {defaults}（另写一份字面量就会漂移）")
            self.assertTrue(hasattr(knowledge, name), f"缺少常量 {name}")

    def test_config_values_are_in_range(self) -> None:
        for key, (low, high) in RANGES.items():
            value = CONFIG[key]
            self.assertIsInstance(value, (int, float), f"{key} 必须是数字")
            self.assertTrue(low <= value <= high, f"{key}={value} 超出合理范围 [{low}, {high}]")

    def test_no_query_instruction_prefix(self) -> None:
        # 库内文档向量不带指令前缀；只给查询加前缀会把查询推出文档分布（实测 89 升 0 降）。
        # 这条断言锁住"两边都不加"，防止有人再把它加回来。
        self.assertNotIn("query_instruction", CONFIG, "查询指令前缀已废弃：文档侧不加前缀，查询侧也不能加")

if __name__ == "__main__":
    unittest.main(verbosity=2)
