# -*- coding: utf-8 -*-
"""变异测试：衡量"测试能不能抓住改坏的地方"，而不是"我想到了哪些用例"。

为什么需要它：覆盖率只说明某行被执行过，不说明它的行为被断言过。每次抽查都能
挖出新 bug，是因为测试覆盖的是"我想到的输入"，不是"代码可能错的方式"。变异测试
反过来——主动把代码改坏，看测试是否变红；活下来的变异体就是"没有任何测试真正
约束住的行为"，也就是下一个 bug 的藏身处。

用法：
    python mutation.py                 # 跑 scoring.py + knowledge.py 的核心函数
    python mutation.py --only scoring  # 只跑一个文件
    python mutation.py --list          # 只列变异体，不执行

安全：直接改 app/ 下的源文件（测试用 sys.path 指向那里），每个变异体跑完立刻还原，
并在启动时把原始字节另存到 backups/_mutation-orig/，中途被杀也能手工还原。
"""
from __future__ import annotations

import argparse
import ast
import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
APP = ROOT / "app"
PY = ROOT / "runtime" / "python" / "cpython-3.12.16-windows-x86_64-none" / "python.exe"
ORIG = ROOT / "backups" / "_mutation-orig"

# 只挑"改一个字符就可能改变行为"的位置，跳过文档与注释。
OPS = [
    ("==", "!="), ("!=", "=="), ("<=", ">"), (">=", "<"),
    ("+", "-"), ("-", "+"),
]
WORD_OPS = [(" and ", " or "), (" or ", " and "), ("True", "False"), ("False", "True"),
            ("is not None", "is None"), ("is None", "is not None")]
NUMBERS = re.compile(r"(?<![\w.])(\d+)(?![\w.])")


def strip_strings(line: str) -> str:
    """把字符串字面量挖空，避免在提示语/正则里造变异体。"""
    out, quote, i = [], None, 0
    while i < len(line):
        ch = line[i]
        if quote:
            if ch == "\\":
                i += 2
                continue
            if ch == quote:
                quote = None
                out.append(quote or "")
            i += 1
            continue
        if ch in "'\"":
            quote = ch
            out.append(ch)
            i += 1
            continue
        out.append(ch)
        i += 1
    return "".join(out)


def mutants_for(path: Path) -> list[tuple[int, str, str, str]]:
    """返回 [(行号, 原文, 变异后, 说明)]，每行只造一个变异体，控制数量。"""
    source = path.read_text(encoding="utf-8").splitlines()
    try:
        tree = ast.parse("\n".join(source))
    except SyntaxError:
        return []
    skip = set()
    # 模块级 docstring 也是常量折叠，改它只会在注释文字里造变异体。
    if tree.body and isinstance(tree.body[0], ast.Expr) and isinstance(tree.body[0].value, ast.Constant):
        skip.update(range(tree.body[0].lineno, (tree.body[0].end_lineno or tree.body[0].lineno) + 1))
    for node in ast.walk(tree):
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            body = node.body
            if body and isinstance(body[0], ast.Expr) and isinstance(body[0].value, ast.Constant):
                skip.update(range(body[0].lineno, (body[0].end_lineno or body[0].lineno) + 1))
    out = []
    for index, line in enumerate(source, start=1):
        stripped = line.strip()
        if index in skip or stripped.startswith("#"):
            continue
        # 函数签名/导入行里替换 `->`、`def` 只会造语法错，纯浪费一轮测试。
        if "->" in line or re.match(r"(def |class |async def |@|from |import )", stripped):
            continue
        bare = strip_strings(line)
        if not bare.strip():
            continue
        made = None
        for old, new in OPS:
            if old in bare:
                made = (line.replace(old, new, 1), f"{old} → {new}")
                break
        if made is None:
            for old, new in WORD_OPS:
                if old in bare:
                    made = (line.replace(old, new, 1), f"{old.strip()} → {new.strip()}")
                    break
        if made is None:
            hit = NUMBERS.search(bare)
            if hit and int(hit.group(1)) > 0:
                made = (line[:hit.start(1)] + str(int(hit.group(1)) + 1) + line[hit.end(1):],
                        f"{hit.group(1)} → {int(hit.group(1)) + 1}")
        if made is None or made[0] == line:
            continue
        out.append((index, line, made[0], made[1]))
    return out


def clear_caches() -> None:
    """删掉 app/ 与 tests/ 的 __pycache__。不删会让测试"测旧代码"。

    真实故障：变异体与原文件常常**同样字节数**，而 Python 的 .pyc 只按
    (源 mtime, 源 size) 失效。变异体跑完把原文件写回时，若落在同一秒内，
    importlib 认为旧 .pyc 仍然有效，接着加载的是变异体（或上一版源码）
    的字节码——测试全绿，但跑的根本不是当前文件。
    """
    for base in (APP, ROOT / "tests"):
        shutil.rmtree(base / "__pycache__", ignore_errors=True)


def run_tests() -> bool:
    """测试全绿返回 True。用 -f（fail fast）省时间，任何一个失败就算抓住。"""
    clear_caches()
    env = {**os.environ, "PYTHONIOENCODING": "utf-8"}
    result = subprocess.run([str(PY), "-m", "unittest", "discover", "-s", "tests", "-p", "test_*.py", "-f"],
                            cwd=ROOT, capture_output=True, text=True, encoding="utf-8", errors="replace",
                            env=env)
    return result.returncode == 0


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--only", choices=["scoring", "knowledge"])
    ap.add_argument("--list", action="store_true")
    ap.add_argument("--max", type=int, default=0, help="最多跑多少个变异体")
    ap.add_argument("--start", type=int, default=0, help="从第几个变异体开始（分段跑用）")
    ap.add_argument("--replay", help="只重跑上次存活的变异体（传 results/mutation-*.json 路径）")
    # 存活体基线：已逐条定性过的那些（等价 + 需要重夹具），详见 PROJECT-MEMORY.md。
    # 阈值不设成"越少越好"——为了过闸门去放宽判定才是真的坏。
    ap.add_argument("--check", type=int, default=0, help="存活数不超过这个阈值就算通过")
    a = ap.parse_args()

    targets = [APP / "scoring.py"] if a.only == "scoring" else [APP / "knowledge.py"] if a.only == "knowledge" else [APP / "scoring.py", APP / "knowledge.py"]
    ORIG.mkdir(parents=True, exist_ok=True)
    # 上次被强杀会留下改坏的源文件。用锁文件区分"被中断"和"备份太旧"：
    # 只有锁还在时才还原，否则会把手改过的正常代码退回旧版本。
    lock = ORIG / "_running.lock"
    if lock.exists():
        for path in targets:
            backup = ORIG / path.name
            if backup.exists() and path.read_bytes() != backup.read_bytes():
                path.write_bytes(backup.read_bytes())
                print(f"上次运行被中断，已从 {backup} 还原 {path.name}", flush=True)
        lock.unlink()
    lock.write_text("1", encoding="utf-8")

    plan = []
    for path in targets:
        original = path.read_bytes()
        (ORIG / path.name).write_bytes(original)
        for lineno, old, new, label in mutants_for(path):
            plan.append((path, original, lineno, old, new, label))
    if a.replay:
        # 只重跑上次活下来的：改完测试后确认它们真的被抓死，不用整轮重来
        wanted = {(m["file"], m["line"], m["label"]) for m in json.loads(Path(a.replay).read_text(encoding="utf-8"))["mutants"]}
        plan = [item for item in plan if (item[0].name, item[2], item[5]) in wanted]
        if not plan:
            print("没有匹配的变异体：行号或标签已经变了，重跑整轮")
            return 2
    if a.start:
        plan = plan[a.start:]
    if a.max:
        plan = plan[:a.max]
    if a.list:
        for path, _, lineno, old, new, label in plan:
            print(f"{path.name}:{lineno}  {label}  | {new.strip()[:90]}")
        print(f"MUTANTS {len(plan)}")
        return 0

    print(f"MUTANTS {len(plan)}  基线先跑一次", flush=True)
    if not run_tests():
        lock.unlink(missing_ok=True)
        print("基线测试不是全绿，先修测试再跑变异")
        return 2

    survived, killed, broken = [], 0, 0
    for index, (path, original, lineno, old, new, label) in enumerate(plan, start=1):
        lines = original.decode("utf-8").splitlines(keepends=True)
        lines[lineno - 1] = new + "\n"
        try:
            path.write_bytes("".join(lines).encode("utf-8"))
            try:
                ast.parse(path.read_text(encoding="utf-8"))
            except SyntaxError:
                broken += 1
                continue
            if run_tests():
                survived.append((path.name, lineno, label, old.strip(), new.strip()))
                print(f"  存活 {path.name}:{lineno}  {label}  | {old.strip()[:100]}", flush=True)
            else:
                killed += 1
        finally:
            path.write_bytes(original)
            clear_caches()
            if hashlib.sha256(path.read_bytes()).hexdigest() != hashlib.sha256(original).hexdigest():
                print(f"!!! 还原失败 {path}，原始文件在 {ORIG / path.name}")
                return 3
        if index % 10 == 0:
            print(f"  ...{index}/{len(plan)}  抓住 {killed}  存活 {len(survived)}", flush=True)

    lock.unlink(missing_ok=True)

    print(f"\nKILLED {killed}  SURVIVED {len(survived)}  SKIPPED(语法坏) {broken}")
    for name, lineno, label, old, new in survived:
        print(f"  存活 {name}:{lineno}  {label}  | {old.strip()[:100]}")
    # 存活清单落盘：终端被截断时还能拿全量，也方便后续逐条处置
    tag = f"{a.only or 'all'}-{a.start}-{a.start + len(plan)}"
    report = ROOT / "experiments" / "retrieval-bench" / "results" / f"mutation-{tag}.json"
    report.parent.mkdir(parents=True, exist_ok=True)
    report.write_text(json.dumps(
        {"killed": killed, "survived": len(survived), "broken": broken,
         "mutants": [{"file": n, "line": l, "label": lb, "old": o, "new": w} for n, l, lb, o, w in survived]},
        ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    print(f"存活清单 {report}")
    ok = len(survived) <= a.check
    print(f"MUTATION {'PASS' if ok else 'GAPS ' + str(len(survived))}（阈值 {a.check}）")
    return 0 if ok else 1


if __name__ == "__main__":
    raise SystemExit(main())
