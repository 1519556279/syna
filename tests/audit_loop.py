"""审计环：把"查干净了没有"变成可执行门槛，而不是靠人感觉。

十一道闸门全过才算完成：
  1. 单元测试全绿
  2. 覆盖率：未申明缺口 = 0（允许清单必须写理由，见 coverage-allow.json）
  3. 随机不变量：N 个种子零发现
  4. 配置空间穷举：坏 config 必须报错，不许静默降级（sweep_config）
  5. 接口输入空间穷举：查询/limit/show 的类别枚举（sweep_api）
  6. 全局规则写入穷举：AGENTS.md 的 24 种既有形态（sweep_register）
  7. 备份恢复穷举：41 个畸形备份包（sweep_restore）
  8. 卡片录入穷举：frontmatter 字段 × 坏值 × 正文形态共 327 种（sweep_notes）
  9. 并发写入穷举：多进程 add/rebuild/backup 与强杀恢复（sweep_concurrency）
 10. 对抗输入穷举：类型投毒 / 极端字符串 / 配置投毒 / 卡片编码 / 并发读取（sweep_adversarial）
 11. 变异测试：把源码里的运算符/常量逐个改坏，看测试能不能抓住（mutation，可选 --mutation）
 12. 真实库 doctor（可选，--doctor）

用法：
  python tests/audit_loop.py                       # 默认 50 个 fuzz 种子
  python tests/audit_loop.py --seeds 300 --doctor
  python tests/audit_loop.py --mutation            # 加上变异测试（约 50 分钟）
退出码：0 全过；1 有闸门失败。
"""
from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
PY = sys.executable
COVERAGE = Path(r"D:\AI\scripts\code_line_coverage.py")
ALLOW = ROOT / "tests" / "coverage-allow.json"
REPORT = ROOT / "experiments" / "coverage.json"
BENCH = ROOT / "experiments" / "retrieval-bench"


def run(name: str, args: list[str], check_output: str | None = None) -> bool:
    print(f"\n=== {name} ===", flush=True)
    result = subprocess.run(args, cwd=ROOT, capture_output=True, text=True,
                            encoding="utf-8", errors="replace", env={**os.environ, "PYTHONIOENCODING": "utf-8"})
    output = (result.stdout or "") + (result.stderr or "")
    tail = [line for line in output.splitlines() if line.strip()][-6:]
    print("\n".join(tail))
    ok = result.returncode == 0
    if check_output:
        ok = ok and check_output in output
    print(f"{'PASS' if ok else 'FAIL'} {name} (exit={result.returncode})")
    return ok


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--seeds", type=int, default=50)
    parser.add_argument("--doctor", action="store_true")
    parser.add_argument("--skip-fuzz", action="store_true")
    parser.add_argument("--mutation", action="store_true", help="跑变异测试（约 50 分钟）")
    parser.add_argument("--mutation-max", type=int, default=0, help="变异测试最多跑多少个")
    args = parser.parse_args()

    gates = [("单元测试", run("单元测试", [PY, "-m", "unittest", "discover", "-s", "tests"], "OK"))]

    coverage = subprocess.run(
        [PY, str(COVERAGE), "--root", str(ROOT / "app"), "--json", str(REPORT),
         "--allow", str(ALLOW), "--strict", "--", "-m", "unittest", "discover", "-s", "tests"],
        cwd=ROOT, capture_output=True, text=True, encoding="utf-8", errors="replace",
        env={**os.environ, "PYTHONIOENCODING": "utf-8"})
    lines = [line for line in ((coverage.stdout or "") + (coverage.stderr or "")).splitlines() if line.strip()]
    print("\n=== 覆盖率 ===")
    print("\n".join([line for line in lines if line.startswith(("COVERAGE", "UNEXPLAINED"))] or lines[-5:]))
    covered = coverage.returncode == 0 and any(line.startswith("UNEXPLAINED 0") for line in lines)
    print(f"{'PASS' if covered else 'FAIL'} 覆盖率（未申明缺口必须为 0）")
    gates.append(("覆盖率", covered))

    if not args.skip_fuzz:
        gates.append(("随机不变量", run(f"随机不变量 {args.seeds} 种子",
                                       [PY, "tests/test_invariants.py", str(args.seeds)], "FUZZ OK")))

    # 下面两道是"类别穷举"闸门：不靠灵感挑用例，按输入空间分类枚举。
    # 历史教训：指标全绿 + 覆盖率 99.8% 时，这两类扫描仍各挖出 9 个与 3 个真 bug。
    gates.append(("配置空间穷举", run("配置空间穷举", [PY, str(BENCH / "sweep_config.py")],
                                    "PROBLEM 0")))
    gates.append(("接口输入空间穷举", run("接口输入空间穷举", [PY, str(BENCH / "sweep_api.py")],
                                      "FAIL 0")))
    gates.append(("全局规则写入穷举", run("全局规则写入穷举", [PY, str(BENCH / "sweep_register.py")],
                                      "PROBLEM 0")))
    gates.append(("备份恢复穷举", run("备份恢复穷举", [PY, str(BENCH / "sweep_restore.py")],
                                    "PROBLEM 0")))
    gates.append(("卡片录入穷举", run("卡片录入穷举", [PY, str(BENCH / "sweep_notes.py")],
                                    "PROBLEM 0")))
    gates.append(("并发写入穷举", run("并发写入穷举", [PY, str(BENCH / "sweep_concurrency.py")],
                                    "PROBLEM 0")))
    gates.append(("对抗输入穷举", run("对抗输入穷举", [PY, str(BENCH / "sweep_adversarial.py")],
                                    "PROBLEM 0")))

    # 变异测试：唯一能回答"测试本身够不够"的闸门。前面十道都是"给代码喂输入"，
    # 只有这道是"给测试喂坏代码"—— 代码改坏了但测试全绿，就是测试漏了。
    # 跑得慢（250 个变异体 × 全套测试 ≈ 50 分钟），默认不开。
    if args.mutation:
        args_list = [PY, str(ROOT / "tests" / "mutation.py"), "--check", "38"]
        if args.mutation_max:
            args_list += ["--max", str(args.mutation_max)]
        gates.append(("变异测试", run("变异测试", args_list, "MUTATION PASS")))

    if args.doctor:
        gates.append(("真实库 doctor", run("真实库 doctor", [PY, "app/knowledge.py", "doctor", "--deep", "--no-registry"], "PASS")))

    failed = [name for name, ok in gates if not ok]
    summary = {"gates": [{"name": name, "passed": ok} for name, ok in gates], "failed": failed}
    (ROOT / "experiments" / "audit-loop.json").write_text(json.dumps(summary, ensure_ascii=False, indent=1), encoding="utf-8")
    print("\n" + ("AUDIT PASS 全部闸门通过" if not failed else f"AUDIT FAIL 未过: {failed}"))
    return 0 if not failed else 1


if __name__ == "__main__":
    sys.exit(main())
