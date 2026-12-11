# -*- coding: utf-8 -*-
"""性能修复 P1/P2 的前后对比测量（非单测，供 docs/_perf-fix.md 取数）。

用法：
  python tests/perf_ab.py                 # P1：collect/stats 微基准 + HTTP stats/cards + 8 线程 QPS
  python tests/perf_ab.py --rebuild       # P2：1000 卡合成库重建的峰值 RSS 与耗时（前后各跑一次）
  python tests/perf_ab.py --serve before|after --port P   # 内部使用：起一个被测服务
  python tests/perf_ab.py --rebuild-child before|after --root DIR  # 内部使用：子进程跑一次重建

"before" 不是另一份老代码，而是把 P1 缓存关掉（_COLLECT_CACHE_MAX=0，collect 每请求全量
重读解析，等价修复前）、把分块哈希恢复成每次重算；P2 的 "before" 是把 batch 设到 4096
（>全库 chunk 数，等价原来一次性 embed 全部）。同一份数据、同一台机器、同一进程参数。
"""
import argparse
import hashlib
import inspect
import json
import os
import shutil
import socket
import statistics
import subprocess
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

PROJECT = Path(__file__).resolve().parents[1]
APP = PROJECT / "app"
PY = Path(sys.executable)
WORK = Path(r"D:\AI\downloads\_perf-measure")
SRC_SYNTH = Path(r"D:\AI\downloads\_qa-perf\synth")


def _pct(vals, p):
    if not vals:
        return None
    s = sorted(vals)
    k = (len(s) - 1) * p / 100.0
    lo, hi = int(k), min(int(k) + 1, len(s) - 1)
    return round(s[lo] + (s[hi] - s[lo]) * (k - lo), 1)


def summary(vals):
    return {"n": len(vals), "p50": _pct(vals, 50), "p95": _pct(vals, 95),
            "mean": round(statistics.mean(vals), 1) if vals else None,
            "max": round(max(vals), 1) if vals else None}


def prepare_lib():
    """把真实库（58 卡）复制成一份可写数据目录，避免测量写脏真实 growth/inbox。"""
    dest = WORK / "lib"
    if dest.exists():
        shutil.rmtree(dest)
    dest.mkdir(parents=True)
    shutil.copy2(PROJECT / "config.json", dest / "config.json")
    for name in ("notes", "templates", "imports"):
        if (PROJECT / name).exists():
            shutil.copytree(PROJECT / name, dest / name)
    (dest / "index").mkdir()
    shutil.copy2(PROJECT / "index" / "experience.db", dest / "index" / "experience.db")
    return dest


# ---- P1: HTTP
def serve_child(mode, port, root):
    sys.path.insert(0, str(APP))
    sys.path.insert(0, str(PROJECT / "desktop"))
    import knowledge as K
    if mode == "before":
        K._COLLECT_CACHE_MAX = 0  # collect 每请求全量重读解析（≈修复前）
        K.embedding_chunks_sha256 = lambda: hashlib.sha256(
            (inspect.getsource(K.embedding_chunks) + "\n" + inspect.getsource(K.note_text)).encode()
        ).hexdigest()
    import server as S
    httpd = S.serve(port)
    print("SERVING", httpd.server_address[1], flush=True)
    httpd.serve_forever()


def _wait_health(port, timeout=40.0):
    import http.client
    t0 = time.perf_counter()
    while time.perf_counter() - t0 < timeout:
        try:
            c = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
            c.request("GET", "/api/health")
            if c.getresponse().status == 200:
                c.close()
                return
            c.close()
        except Exception:
            pass
        time.sleep(0.05)
    raise TimeoutError("health timeout")


def _get(port, path):
    import http.client
    c = http.client.HTTPConnection("127.0.0.1", port, timeout=120)
    t0 = time.perf_counter()
    c.request("GET", path)
    r = c.getresponse()
    r.read()
    dt = (time.perf_counter() - t0) * 1000
    c.close()
    return r.status, dt


def measure_http(mode, root, n=60, threads=8, seconds=3.0):
    env = dict(os.environ, PYTHONIOENCODING="utf-8", PYTHONUTF8="1", MB_ROOT=str(root))
    port = _free_port()
    p = subprocess.Popen([str(PY), str(Path(__file__).resolve()), "--serve", mode, "--port", str(port),
                          "--root", str(root)], cwd=str(PROJECT), env=env,
                         stdout=subprocess.PIPE, stderr=subprocess.STDOUT)
    try:
        _wait_health(port)
        for _ in range(5):
            _get(port, "/api/stats")
        stats, cards = [], []
        for _ in range(n):
            stats.append(_get(port, "/api/stats")[1])
        for _ in range(n):
            cards.append(_get(port, "/api/cards")[1])
        stop = time.perf_counter() + seconds
        count = [0]
        lock = threading.Lock()

        def worker():
            local = 0
            while time.perf_counter() < stop:
                _get(port, "/api/stats")
                local += 1
            with lock:
                count[0] += local
        t0 = time.perf_counter()
        with ThreadPoolExecutor(max_workers=threads) as ex:
            list(ex.map(lambda _: worker(), range(threads)))
        elapsed = time.perf_counter() - t0
        return {"stats": summary(stats), "cards": summary(cards),
                "qps": {str(threads): round(count[0] / elapsed, 1)}}
    finally:
        subprocess.run(["taskkill", "/F", "/T", "/PID", str(p.pid)], capture_output=True)
        try:
            p.wait(timeout=10)
        except Exception:
            pass


def _free_port():
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    port = s.getsockname()[1]
    s.close()
    return port


# ---- P1: 微基准
def micro(root):
    sys.path.insert(0, str(APP))
    import knowledge as K
    memo = K.embedding_chunks_sha256
    plain = lambda: hashlib.sha256(
        (inspect.getsource(K.embedding_chunks) + "\n" + inspect.getsource(K.note_text)).encode()).hexdigest()
    out = {}
    for mode, maxv, sha in (("before", 0, plain), ("after", 20000, memo)):
        K._COLLECT_CACHE_MAX = 0 if maxv == 0 else 20000
        K.embedding_chunks_sha256 = sha
        K._COLLECT_CACHE.clear()
        kb = K.KnowledgeBase(Path(root))
        kb.collect(strict=False)  # 预热 _NOTE_CACHE
        cols, sts = [], []
        for _ in range(40):
            t = time.perf_counter()
            kb.collect(strict=False)
            cols.append((time.perf_counter() - t) * 1000)
        for _ in range(40):
            t = time.perf_counter()
            kb.stats()
            sts.append((time.perf_counter() - t) * 1000)
        out[mode] = {"collect": summary(cols), "stats": summary(sts)}
    return out


# ---- P2: 重建
def _peak_rss_watch(pid, stop_event, box):
    import ctypes
    from ctypes import wintypes

    class PMC(ctypes.Structure):
        _fields_ = [("cb", wintypes.DWORD), ("PageFaultCount", wintypes.DWORD),
                    ("PeakWorkingSetSize", ctypes.c_size_t), ("WorkingSetSize", ctypes.c_size_t),
                    ("QuotaPeakPagedPoolUsage", ctypes.c_size_t), ("QuotaPagedPoolUsage", ctypes.c_size_t),
                    ("QuotaPeakNonPagedPoolUsage", ctypes.c_size_t), ("QuotaNonPagedPoolUsage", ctypes.c_size_t),
                    ("PagefileUsage", ctypes.c_size_t), ("PeakPagefileUsage", ctypes.c_size_t)]
    k32 = ctypes.WinDLL("kernel32", use_last_error=True)
    psapi = ctypes.WinDLL("psapi")
    peak = 0
    while not stop_event.is_set():
        h = k32.OpenProcess(0x1000, False, int(pid))
        if h:
            try:
                pmc = PMC(); pmc.cb = ctypes.sizeof(PMC)
                psapi.GetProcessMemoryInfo(h, ctypes.byref(pmc), pmc.cb)
                peak = max(peak, pmc.PeakWorkingSetSize)
            finally:
                k32.CloseHandle(h)
        time.sleep(0.05)
    box["peak_mb"] = round(peak / 1048576, 1)


def rebuild_child(mode, root):
    sys.path.insert(0, str(APP))
    import knowledge as K
    kb = K.KnowledgeBase(Path(root))
    if mode == "before":
        kb.config["embedding_batch_size"] = 4096  # 一次 embed 全部 chunk（≈修复前）
    t = time.perf_counter()
    res = kb.rebuild(use_vector=True)
    dt = time.perf_counter() - t
    print(json.dumps({"elapsed_s": round(dt, 2), "vectors": res["vectors"],
                      "new_chunks": res["new_chunks"], "warning": res["warning"]}, ensure_ascii=False), flush=True)


def prepare_synth():
    dest = WORK / "synth"
    if dest.exists():
        shutil.rmtree(dest, ignore_errors=True)
    shutil.copytree(SRC_SYNTH, dest, symlinks=False,
                    ignore=shutil.ignore_patterns("index"))
    (dest / "index").mkdir(exist_ok=True)
    return dest


def measure_rebuild(mode, root):
    # 每种模式都从"没有索引"开始，否则第二种模式会命中上一轮已有向量、new_chunks=0，前后不可比
    idx = Path(root) / "index"
    if idx.exists():
        shutil.rmtree(idx, ignore_errors=True)
    idx.mkdir(parents=True, exist_ok=True)
    env = dict(os.environ, PYTHONIOENCODING="utf-8", PYTHONUTF8="1")
    p = subprocess.Popen([str(PY), str(Path(__file__).resolve()), "--rebuild-child", mode, "--root", str(root)],
                         cwd=str(PROJECT), env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    box = {}
    stop = threading.Event()
    th = threading.Thread(target=_peak_rss_watch, args=(p.pid, stop, box), daemon=True)
    th.start()
    out, err = p.communicate()
    stop.set()
    th.join(timeout=2)
    line = [l for l in out.decode("utf-8", "replace").splitlines() if l.startswith("{")]
    if p.returncode != 0 or not line:
        raise RuntimeError(f"rebuild {mode} failed: {err.decode('utf-8','replace')[-800:]}")
    data = json.loads(line[-1])
    data["peak_mb"] = box.get("peak_mb")
    return data


# ---- main
def main(argv=None):
    ap = argparse.ArgumentParser()
    ap.add_argument("--serve", choices=["before", "after"])
    ap.add_argument("--rebuild-child", choices=["before", "after"])
    ap.add_argument("--rebuild", action="store_true")
    ap.add_argument("--root", default="")
    ap.add_argument("--port", type=int, default=0)
    a = ap.parse_args(argv)
    if a.serve:
        serve_child(a.serve, a.port, a.root)
        return
    if a.rebuild_child:
        rebuild_child(a.rebuild_child, a.root)
        return
    WORK.mkdir(parents=True, exist_ok=True)
    if a.rebuild:
        synth = prepare_synth()
        report = {"cards": 1000}
        for mode in ("before", "after"):
            report[mode] = measure_rebuild(mode, synth)
        print(json.dumps(report, ensure_ascii=False, indent=2))
        return
    lib = prepare_lib()
    report = {"micro": micro(lib)}
    for mode in ("before", "after"):
        report[mode] = measure_http(mode, lib)
    print(json.dumps(report, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
