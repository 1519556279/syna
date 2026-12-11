#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""30 轮 × 20 线程并发 POST /api/import 压测（Round 6 阻塞项验证）。

复现并验证 `_PROCESS_WRITE_LOCK` 竞态修复：真实 ThreadingHTTPServer + 随机端口，
每轮 20 个线程同时导入同一份备份包，强制 use_vector=False（与发货测试契约一致），
统计每轮状态码；任一 5xx / 非 200 即记一次失败。最终要求：30 轮 0 失败。

用法：runtime\\python\\...\\python.exe tests/import_stress_30x20.py [--rounds 30] [--workers 20]
不命名为 test_*.py，故不会被 unittest discover 收集，避免拖慢 audit_loop。
"""
from __future__ import annotations

import argparse
import hashlib
import http.client
import json
import os
import shutil
import sys
import tempfile
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

CODE = Path(__file__).resolve().parent.parent
TMP = Path(tempfile.mkdtemp(prefix="mb-stress-"))
for sub in ("notes", "imports/inbox", "index", "backups", "downloads"):
    (TMP / sub).mkdir(parents=True, exist_ok=True)
if (CODE / "config.json").exists():
    shutil.copy(CODE / "config.json", TMP / "config.json")

os.environ["MB_ROOT"] = str(TMP)
os.environ["MB_DOWNLOADS"] = str(TMP / "downloads")
os.environ["MB_VERSION_FILE"] = str(TMP / "version.json")
sys.path.insert(0, str(CODE / "desktop"))

import server  # noqa: E402

HTTPD = None
PORT = 0
TOKEN = ""

NOTE = """---
id: stress-seed-card
title: 并发压测种子卡
category: 测试
aliases:
  - 压测种子
tags: [test]
summary: 30x20 并发导入种子。
status: verified
created: 2026-12-07
updated: 2026-12-07
source: 测试
---

# 正文
并发压测基线正文。
"""


def call(method, path, body=None, headers=None, ctype=None):
    last = None
    for _ in range(4):
        c = http.client.HTTPConnection("127.0.0.1", PORT, timeout=30)
        h = {}
        if ctype:
            h["Content-Type"] = ctype
        h.update(headers or {})
        try:
            c.request(method, path, body=body, headers=h)
            r = c.getresponse()
            data = r.read()
            c.close()
            return r.status, data
        except (ConnectionResetError, http.client.RemoteDisconnected, BrokenPipeError) as e:
            last = e
            c.close()
            time.sleep(0.05)
    raise AssertionError(f"{method} {path} 反复被重置: {last!r}")


def main() -> int:
    global HTTPD, PORT, TOKEN
    ap = argparse.ArgumentParser()
    ap.add_argument("--rounds", type=int, default=30)
    ap.add_argument("--workers", type=int, default=20)
    args = ap.parse_args()

    server.ensure_token()
    TOKEN = server.current_token()
    HTTPD = server.ThreadingHTTPServer(("127.0.0.1", 0), server.Handler)
    HTTPD.daemon_threads = True
    PORT = HTTPD.server_address[1]
    threading.Thread(target=HTTPD.serve_forever, daemon=True).start()

    kb = server.kb()
    seed_dir = TMP / "_stress_seed"
    seed_dir.mkdir(parents=True, exist_ok=True)
    src = seed_dir / "stress-seed-card.md"
    src.write_text(NOTE, encoding="utf-8")
    kb.add(src, use_vector=False)
    archive = kb.backup(validate=False)
    payload = archive.read_bytes()
    # 强制 use_vector=False（与 tests/test_api_security.py:546 的发货契约一致）
    original_restore = kb.restore_backup
    kb.restore_backup = lambda source, **kw: original_restore(source, use_vector=False, **kw)

    total_bad = 0
    t0 = time.perf_counter()
    for rnd in range(args.rounds):
        codes: list[int] = []
        lock = threading.Lock()

        def worker(_i: int) -> None:
            try:
                st, _body = call("POST", "/api/import", payload,
                                 headers={"X-MB-Token": TOKEN}, ctype="application/zip")
            except Exception as exc:  # noqa: BLE001
                st = -1
                print(f"  round {rnd} worker {_i} exception: {exc!r}")
            with lock:
                codes.append(st)

        with ThreadPoolExecutor(max_workers=args.workers) as pool:
            list(pool.map(worker, range(args.workers)))

        ok = codes.count(200)
        bad = [c for c in codes if c != 200]
        total_bad += len(bad)
        dist = {}
        for c in codes:
            dist[c] = dist.get(c, 0) + 1
        mark = "OK" if not bad else "BAD"
        print(f"round {rnd:02d}: {ok}/{args.workers} 200  dist={dist}  {mark}")

    st, body = call("GET", "/api/health")
    elapsed = time.perf_counter() - t0
    print(f"\nhealth={st} ok={json.loads(body).get('ok')}  elapsed={elapsed:.1f}s")
    print(f"RESULT: rounds={args.rounds} workers={args.workers} total_failures={total_bad}")
    try:
        HTTPD.shutdown()
        HTTPD.server_close()
    except Exception:
        pass
    shutil.rmtree(TMP, ignore_errors=True)
    print("STRESS PASS" if total_bad == 0 else "STRESS FAIL")
    return 0 if total_bad == 0 else 1


if __name__ == "__main__":
    sys.exit(main())
