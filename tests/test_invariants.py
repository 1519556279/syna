"""不变量随机测试：用随机查询/随机配置/随机畸形输入攻击检索与入库路径。

不变量（任何一条失败都算 bug，不是"预期行为"）：
1. 除 KnowledgeError/ValueError 外不得抛异常；不得泄漏 sqlite3/numpy 原始异常。
2. 返回结果必须能被 json.dumps(allow_nan=False) 序列化（禁止 NaN/Infinity 进入输出）。
3. 失败操作不得改变 notes 目录内容，也不得改变索引卡片数（要么成功，要么零副作用）。
4. 结果条数 ≤ limit，id 必须真实存在于库中，分数单调不增。

用法：
  python tests/test_invariants.py            # 默认 20 个种子
  python tests/test_invariants.py 200        # 200 个种子（找 bug 用）
"""
from __future__ import annotations

import importlib.util
import json
import random
import shutil
import sqlite3
import string
import sys
import tempfile
import traceback
import zipfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "app"))
spec = importlib.util.spec_from_file_location("knowledge", ROOT / "app" / "knowledge.py")
knowledge = importlib.util.module_from_spec(spec)
spec.loader.exec_module(knowledge)
sys.modules["knowledge"] = knowledge  # 让 capture/import 复用同一份模块，否则异常类不是同一个

CARD = """---
id: {id}
title: 标题 {id}
category: 测试
aliases: [别名 {id}]
tags: [test]
summary: 摘要 {id}
status: draft
created: 2026-12-07
updated: 2026-12-07
source: 测试
---

# 正文
内容 {id}
"""

QUERY_ALPHABET = string.printable + "中文测试虚拟机脱壳加壳噪声" + "🔥\u3000\ufeff"
EMBEDDING_CORRUPTIONS = [
    b"",
    b"\x00\x01\x02",
    b"\x00\x00\xc0\x7f" * 512,          # NaN
    b"\x00\x00\x80\x7f" * 512,          # +Inf
    b"\x00\x00\x80\xff" * 512,          # -Inf
    b"\x00\x00\x80\x3f" * 511,          # 长度不是 512 的倍数
    bytes(range(256)) * 8,
]


class Failure(Exception):
    pass


def check(condition: bool, message: str) -> None:
    if not condition:
        raise Failure(message)


def snapshot(root: Path) -> dict:
    return {p.relative_to(root).as_posix(): p.read_bytes() for p in (root / "notes").rglob("*.md")}


def make_kb(tmp: Path, count: int = 3):
    kb = knowledge.KnowledgeBase(tmp)
    kb.prepare()
    shutil.copyfile(ROOT / "config.json", tmp / "config.json")
    for index in range(count):
        note_id = f"fuzz-card-{index}"
        source = tmp / "incoming" / f"{note_id}.md"
        source.parent.mkdir(parents=True, exist_ok=True)
        source.write_text(CARD.format(id=note_id), encoding="utf-8")
        target = kb.notes_dir / "测试" / f"{note_id}.md"
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(source, target)
    kb.rebuild(use_vector=False)
    return kb


def count_cards(kb) -> int:
    con = sqlite3.connect(kb.db_path)
    try:
        return con.execute("SELECT COUNT(*) FROM notes").fetchone()[0]
    finally:
        con.close()


def fuzz_search(rng: random.Random, kb, rounds: int) -> None:
    ids = {note["id"] for _, note in kb.collect()}
    for _ in range(rounds):
        length = rng.choice([0, 1, 2, 3, 5, 12, 60, 500, 5000])
        query = "".join(rng.choice(QUERY_ALPHABET) for _ in range(length))
        limit = rng.choice([1, 2, 3, 10])
        try:
            results, warnings = kb.search(query, limit=limit, use_vector=False)
        except knowledge.KnowledgeError:
            check(not query.strip(), f"非空查询不应报错: {query[:20]!r}")
            continue
        except Exception as exc:  # noqa: BLE001
            raise Failure(f"search 抛了未包装异常 {type(exc).__name__}: {exc}; query={query[:40]!r}") from exc
        check(isinstance(results, list) and isinstance(warnings, list), "search 返回类型不对")
        check(len(results) <= limit, f"返回 {len(results)} 条超过 limit={limit}")
        try:
            json.dumps(results, ensure_ascii=False, allow_nan=False)
        except ValueError as exc:
            raise Failure(f"结果含 NaN/Infinity，JSON 输出会非法: {exc}; query={query[:40]!r}") from exc
        scores = [item["score"] for item in results]
        check(scores == sorted(scores, reverse=True), "结果未按分数降序")
        for item in results:
            check(item["id"] in ids, f"返回了不存在的卡片 {item['id']}")
            check(item["semantic"] == item["semantic"], f"semantic 是 NaN: {item}")


def fuzz_embeddings(rng: random.Random, kb, rounds: int) -> None:
    ids = [note["id"] for _, note in kb.collect()]
    for _ in range(rounds):
        note_id = rng.choice(ids)
        blob = rng.choice(EMBEDDING_CORRUPTIONS)
        con = sqlite3.connect(kb.db_path)
        con.execute("UPDATE notes SET embedding=? WHERE id=?", (blob, note_id))
        con.commit()
        con.close()
        try:
            results, _ = kb.search("标题", use_vector=False)
            json.dumps(results, ensure_ascii=False, allow_nan=False)
        except knowledge.KnowledgeError:
            pass
        except Exception as exc:  # noqa: BLE001
            raise Failure(f"损坏向量({len(blob)}字节)导致未包装异常 {type(exc).__name__}: {exc}") from exc
    kb.rebuild(use_vector=False)


def fuzz_config(rng: random.Random, kb, rounds: int) -> None:
    base = json.loads((ROOT / "config.json").read_text(encoding="utf-8"))
    for _ in range(rounds):
        value = rng.choice([0, -1, 0.0, 0.48, 1.0, 2.0, float("nan"), "0.5", None, True])
        kb.config["semantic_min_score"] = value
        try:
            results, _ = kb.search("标题", use_vector=False)
            json.dumps(results, ensure_ascii=False, allow_nan=False)
        except (knowledge.KnowledgeError, TypeError, ValueError):
            pass
        except Exception as exc:  # noqa: BLE001
            raise Failure(f"semantic_min_score={value!r} 导致未包装异常 {type(exc).__name__}: {exc}") from exc
    kb.config.update(base)


def fuzz_capture(rng: random.Random, tmp: Path, kb, rounds: int) -> None:
    import importlib
    capture = importlib.import_module("capture_lessons")
    importer = importlib.import_module("import_lessons")
    good = {
        "id": "fuzz-import", "title": "标题", "category": "测试", "aliases": ["别名"],
        "tags": ["t"], "summary": "摘要", "steps": ["步骤"], "verification": "验证",
        "limitations": "限制", "source": "D:/x/PROJECT-MEMORY.md", "status": "runtime-verified",
        "evidence": ["python -m unittest：1 项通过"], "review": {"decision": "global",
        "counterargument": "反方理由", "dedup_queries": ["查询"]},
    }
    junk = [None, 0, "", [], {}, [1, 2], {"a": 1}, "x" * 500, float("nan"), True]
    for _ in range(rounds):
        card = dict(good)
        for _ in range(rng.randint(1, 4)):
            key = rng.choice(list(good) + ["unknown"])
            card[key] = rng.choice(junk) if rng.random() < 0.7 else card.get(key)
        before = snapshot(tmp)
        try:
            capture.stage_candidate(card, tmp, None)
        except (ValueError, knowledge.KnowledgeError, TypeError):
            pass
        except Exception as exc:  # noqa: BLE001
            raise Failure(f"capture 抛了未包装异常 {type(exc).__name__}: {exc}; card={card}") from exc
        check(before == snapshot(tmp), "capture 候选阶段不应写入 notes")
        before_cards = count_cards(kb)
        try:
            importer.import_cards([card], kb, use_vector=False)
        except (ValueError, knowledge.KnowledgeError):
            pass
        except Exception as exc:  # noqa: BLE001
            raise Failure(f"import 抛了未包装异常 {type(exc).__name__}: {exc}; card={card}") from exc
        after_cards = count_cards(kb)
        check(after_cards in (before_cards, before_cards + 1), "import 失败却改了索引条数")


def fuzz_restore(rng: random.Random, tmp: Path, rounds: int) -> None:
    kb = knowledge.KnowledgeBase(tmp)
    names = [
        "../evil.md", "/abs.md", "C:/x.md", "notes/测试/a.md", "notes/测试/A.md",
        "notes/" + "深/" * 40 + "x.md", "app/knowledge.py", "manifest.json",
        "notes/测试/" + "长" * 200 + ".md", "notes//double.md", "notes/测试/a.md:b",
    ]
    for _ in range(rounds):
        archive = tmp / "backups" / f"fuzz-{rng.randrange(10**9)}.zip"
        archive.parent.mkdir(parents=True, exist_ok=True)
        with zipfile.ZipFile(archive, "w") as handle:
            for _ in range(rng.randint(1, 4)):
                handle.writestr(rng.choice(names), rng.choice([b"", b"x", CARD.format(id="z-card").encode()]))
        before = snapshot(tmp)
        try:
            kb.restore_backup(archive, use_vector=False)
        except (knowledge.KnowledgeError, ValueError):
            check(before == snapshot(tmp), "恢复失败后 notes 内容被改动")
        except Exception as exc:  # noqa: BLE001
            raise Failure(f"restore 抛了未包装异常 {type(exc).__name__}: {exc}") from exc
        archive.unlink()


def run(seeds: int) -> int:
    findings = []
    for seed in range(seeds):
        rng = random.Random(seed)
        tmp = Path(tempfile.mkdtemp(prefix="fuzz-kb-"))
        try:
            kb = make_kb(tmp, 3)
            for name, action in (
                ("search", lambda: fuzz_search(rng, kb, 6)),
                ("embeddings", lambda: fuzz_embeddings(rng, kb, 3)),
                ("config", lambda: fuzz_config(rng, kb, 4)),
                ("capture", lambda: fuzz_capture(rng, tmp, kb, 3)),
                ("restore", lambda: fuzz_restore(rng, tmp, 3)),
            ):
                try:
                    action()
                except Failure as exc:
                    findings.append(f"seed={seed} {name}: {exc}")
                    break
                except Exception as exc:  # noqa: BLE001
                    findings.append(f"seed={seed} {name}: 崩溃 {type(exc).__name__}: {exc}\n{traceback.format_exc(limit=3)}")
                    break
        finally:
            shutil.rmtree(tmp, ignore_errors=True)
    if findings:
        print(f"FUZZ FAILED seeds={seeds} findings={len(findings)}")
        for item in findings[:20]:
            print(" -", item)
        return 1
    print(f"FUZZ OK seeds={seeds} 零新发现")
    return 0


if __name__ == "__main__":
    sys.exit(run(int(sys.argv[1]) if len(sys.argv) > 1 else 20))
