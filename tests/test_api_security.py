"""desktop/server.py 的 HTTP 安全面测试（P0 CSRF / Host / SSRF / 异常入参）。

全部在临时目录 + 随机端口上跑，不读写生产数据、不碰注册表：
    MB_ROOT / MB_DOWNLOADS / MB_VERSION_FILE 都指到 tempfile 目录后再 import server。
"""
from __future__ import annotations

import hashlib
import http.client
import json
import os
import shutil
import socket
import subprocess
import sys
import tempfile
import time
import threading
import unittest
import uuid
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

CODE = Path(__file__).resolve().parent.parent
TMP = Path(tempfile.mkdtemp(prefix="mb-sec-"))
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
THREAD = None
FEED_SHA = hashlib.sha256(b"not-a-real-package").hexdigest()

CARD = {
    "id": "csrf-probe-card",
    "title": "跨源写入探测用例",
    "category": "决策记录",
    "aliases": [],
    "tags": ["测试"],
    "summary": "仅用于 API 安全测试的占位卡片。",
    "steps": ["发起一次 POST", "检查 inbox 是否新增文件"],
    "verification": "inbox 文件数不变即为通过。",
    "limitations": "仅本地测试",
    "source": "tests/test_api_security.py",
}


def setUpModule():
    global HTTPD, PORT, TOKEN, THREAD
    server.ensure_token()
    TOKEN = server.current_token()
    HTTPD = server.ThreadingHTTPServer(("127.0.0.1", 0), server.Handler)
    HTTPD.daemon_threads = True
    PORT = HTTPD.server_address[1]
    # 待装清单指向本机回环：用来验证 apply 的 SSRF 拦截（而不是只验证"没缓存"）
    (TMP / "version.json").write_text(json.dumps({
        "app_version": "0.1.0",
        "engine": "knowledge.py",
        "feed": "",
        "latest_version": "0.2.0",
        "download_url": f"http://127.0.0.1:{PORT}/pkg.zip",
        "sha256": FEED_SHA,
        "release_notes": "test",
    }), encoding="utf-8")
    THREAD = threading.Thread(target=HTTPD.serve_forever, daemon=True)
    THREAD.start()


def tearDownModule():
    try:
        HTTPD.shutdown()
        HTTPD.server_close()
    except Exception:
        pass
    shutil.rmtree(TMP, ignore_errors=True)


def inbox_count() -> int:
    return len(list((TMP / "imports" / "inbox").rglob("*.json")))


def downloads() -> list[str]:
    return sorted(p.name for p in (TMP / "downloads").glob("*"))


def call(method, path, body=None, headers=None, host=None, origin=None, ctype=None):
    last = None
    for attempt in range(3):          # 服务端拒绝时会断连，Windows 上偶发 RST，重试即可
        c = http.client.HTTPConnection("127.0.0.1", PORT, timeout=15)
        h = {}
        if host:
            h["Host"] = host
        if origin:
            h["Origin"] = origin
        if ctype:
            h["Content-Type"] = ctype
        if isinstance(body, (dict, list)):
            body = json.dumps(body).encode("utf-8")
            h.setdefault("Content-Type", "application/json")
        elif isinstance(body, str):
            body = body.encode("utf-8")
        h.update(headers or {})
        try:
            c.request(method, path, body=body, headers=h)
            r = c.getresponse()
            data = r.read()
            hdrs = {k.lower(): v for k, v in r.getheaders()}
            c.close()
            return r.status, hdrs, data
        except (ConnectionResetError, http.client.RemoteDisconnected, BrokenPipeError) as e:
            last = e
            c.close()
            time.sleep(0.05)
    raise AssertionError(f"{method} {path} 连接反复被重置: {last!r}")


_UNSET = object()   # 默认参数在 import 时就绑定，不能用 TOKEN（那时还是空串）


def post_json(path, payload, origin=None, token=_UNSET, ctype="application/json", extra=None):
    if token is _UNSET:
        token = TOKEN
    headers = dict(extra or {})
    if token is not None:
        headers["X-MB-Token"] = token
    return call("POST", path, payload, headers=headers, origin=origin, ctype=ctype)


def raw_exchange(payload: bytes) -> bytes:
    s = socket.create_connection(("127.0.0.1", PORT), timeout=10)
    s.sendall(payload)
    s.settimeout(5)
    buf = b""
    try:
        while True:
            chunk = s.recv(4096)
            if not chunk:
                break
            buf += chunk
    except (socket.timeout, ConnectionResetError):
        pass
    s.close()
    return buf


EVIL = "http://127.0.0.1:19200"


class TokenTests(unittest.TestCase):
    def setUp(self):
        # 快照，测试内会临时改 _TOKEN 和 .runtime-token，结束后恢复，避免污染其它用例
        self._orig_token = server._TOKEN
        self._token_path = TMP / ".runtime-token"
        self._orig_file = self._token_path.read_text(encoding="utf-8")

    def tearDown(self):
        server._TOKEN = self._orig_token
        self._token_path.write_text(self._orig_file, encoding="utf-8")

    def test_token_file_is_32_hex(self):
        tok = (TMP / ".runtime-token").read_text(encoding="utf-8")
        self.assertRegex(tok, r"^[0-9a-f]{32}$")
        self.assertEqual(tok, TOKEN)

    def test_index_html_injects_token(self):
        st, h, body = call("GET", "/")
        self.assertEqual(st, 200)
        self.assertIn(f'window.__MB_TOKEN__="{TOKEN}"'.encode(), body)
        self.assertIn("content-security-policy", h)
        self.assertIn("frame-ancestors 'none'", h["content-security-policy"])
        self.assertEqual(h.get("x-frame-options"), "DENY")

    def test_no_cors_headers(self):
        for path in ("/", "/api/cards", "/web/app.js"):
            st, h, _ = call("GET", path)
            self.assertNotIn("access-control-allow-origin", h, path)
            self.assertNotIn("access-control-allow-credentials", h, path)

    def test_token_reused_across_instances(self):
        # O3：模拟第二个实例——清掉进程内缓存重新 ensure_token，必须复用磁盘令牌且不覆盖文件
        self._token_path.write_text("a" * 32, encoding="utf-8")
        server._TOKEN = ""
        tok1 = server.ensure_token()
        self.assertEqual(tok1, "a" * 32)
        self.assertEqual(self._token_path.read_text(encoding="utf-8"), "a" * 32)
        server._TOKEN = ""
        tok2 = server.ensure_token()
        self.assertEqual(tok2, "a" * 32)          # 连续两实例读到同一令牌
        self.assertEqual(self._token_path.read_text(encoding="utf-8"), "a" * 32)

    def test_existing_64_hex_token_reused(self):
        # 已存在且为 64 hex → 复用不覆盖
        self._token_path.write_text("b" * 64, encoding="utf-8")
        server._TOKEN = ""
        tok = server.ensure_token()
        self.assertEqual(tok, "b" * 64)
        self.assertEqual(self._token_path.read_text(encoding="utf-8"), "b" * 64)

    def test_invalid_token_file_regenerated(self):
        # 非法内容 → 生成新的 32 hex 并落盘
        self._token_path.write_text("not-a-valid-token", encoding="utf-8")
        server._TOKEN = ""
        tok = server.ensure_token()
        self.assertRegex(tok, r"^[0-9a-f]{32}$")
        self.assertEqual(self._token_path.read_text(encoding="utf-8"), tok)


class HostTests(unittest.TestCase):
    def test_forged_host_rejected(self):
        st, _, body = call("GET", "/api/cards", host="evil.example.com")
        self.assertEqual(st, 403)
        self.assertEqual(json.loads(body)["error"], "bad host")

    def test_allowed_hosts(self):
        for host in (f"127.0.0.1:{PORT}", f"localhost:{PORT}", f"[::1]:{PORT}"):
            st, _, body = call("GET", "/api/cards", host=host)
            self.assertEqual(st, 200, host)
            self.assertIn("cards", json.loads(body))

    def test_forged_host_blocks_post(self):
        st, _, _ = post_json("/api/precipitate", {"card": CARD}, extra={"Host": "evil.example.com"})
        self.assertEqual(st, 403)


class CsrfTests(unittest.TestCase):
    def test_cross_origin_text_plain_415(self):
        before = inbox_count()
        st, _, _ = post_json("/api/precipitate", {"card": CARD}, origin=EVIL,
                             token=None, ctype="text/plain")
        self.assertIn(st, (403, 415))      # 跨源先被 Origin 拦（403），类型也非法
        self.assertEqual(inbox_count(), before)
        # 无 Origin（非浏览器/本页之外的本地脚本）时，类型校验必须 415
        st, _, _ = post_json("/api/precipitate", {"card": CARD}, token=None, ctype="text/plain")
        self.assertEqual(st, 415)
        st, _, _ = post_json("/api/precipitate", {"card": CARD}, ctype="application/x-www-form-urlencoded")
        self.assertEqual(st, 415)
        self.assertEqual(inbox_count(), before)

    def test_cross_origin_json_403(self):
        before = inbox_count()
        st, _, body = post_json("/api/precipitate", {"card": CARD}, origin=EVIL)
        self.assertEqual(st, 403)
        self.assertEqual(json.loads(body)["error"], "cross-origin not allowed")
        self.assertEqual(inbox_count(), before)

    def test_cross_origin_with_stolen_token_still_403(self):
        before = inbox_count()
        st, _, _ = post_json("/api/precipitate", {"card": CARD}, origin=EVIL, token=TOKEN)
        self.assertEqual(st, 403)
        self.assertEqual(inbox_count(), before)

    def test_missing_or_wrong_token_403(self):
        before = inbox_count()
        st, _, _ = post_json("/api/precipitate", {"card": CARD}, token=None)
        self.assertEqual(st, 403)
        st, _, _ = post_json("/api/precipitate", {"card": CARD}, token="0" * 32)
        self.assertEqual(st, 403)
        self.assertEqual(inbox_count(), before)

    def test_autostart_cross_origin_rejected(self):
        before = server.autostart_state()
        st, _, _ = post_json("/api/autostart", {"enabled": True}, origin=EVIL, token=None,
                             ctype="text/plain")
        self.assertIn(st, (403, 415))
        st, _, _ = post_json("/api/autostart", {"enabled": True}, origin=EVIL)
        self.assertEqual(st, 403)
        self.assertEqual(server.autostart_state(), before)

    def test_same_origin_json_with_token_ok(self):
        before = inbox_count()
        st, _, body = post_json("/api/precipitate", {"card": CARD},
                                origin=f"http://127.0.0.1:{PORT}")
        self.assertEqual(st, 200, body)
        self.assertTrue(json.loads(body)["ok"])
        self.assertEqual(inbox_count(), before + 1)

    def test_import_requires_token_and_binary_type(self):
        before = inbox_count()
        st, _, _ = post_json("/api/import", {"x": 1}, ctype="application/json")
        self.assertEqual(st, 415)
        st, _, _ = post_json("/api/import", {"x": 1}, ctype="text/plain", token=None)
        self.assertEqual(st, 415)
        st, _, _ = post_json("/api/import", b"PK\x03\x04", ctype="application/zip", token=None)
        self.assertEqual(st, 403)
        self.assertEqual(inbox_count(), before)

    def test_options_not_501_and_cross_origin_blocked(self):
        st, h, _ = call("OPTIONS", "/api/precipitate", origin=EVIL,
                        headers={"Access-Control-Request-Method": "POST"})
        self.assertEqual(st, 403)
        self.assertNotIn("access-control-allow-origin", h)
        st, h, _ = call("OPTIONS", "/api/precipitate")
        self.assertIn(st, (403, 405))
        self.assertNotIn("access-control-allow-origin", h)


class UpdateSsrfTests(unittest.TestCase):
    def apply(self, payload, token=_UNSET):
        return post_json("/api/update/apply", payload, token=token)

    def test_file_scheme_rejected(self):
        st, _, body = self.apply({"url": "file:///C:/Windows/win.ini"})
        self.assertEqual(st, 400, body)
        self.assertIn("http", json.loads(body)["error"])
        self.assertFalse((TMP / "downloads" / "win.ini").exists())
        self.assertEqual(downloads(), [])

    def test_loopback_private_linklocal_rejected(self):
        for url in (f"http://127.0.0.1:{PORT}/api/health",
                    "http://10.0.0.5/pkg.zip",
                    "http://192.168.1.10/pkg.zip",
                    "http://169.254.169.254/latest/meta-data/",
                    f"http://[::1]:{PORT}/pkg.zip",
                    "http://[fd00::1]/pkg.zip",
                    "http://[fe80::1]/pkg.zip"):
            st, _, body = self.apply({"url": url})
            self.assertEqual(st, 400, url)
            self.assertEqual(json.loads(body)["error"].startswith("更新地址被拒绝"), True, url)
        self.assertEqual(downloads(), [])

    def test_cached_manifest_pointing_to_loopback_is_rejected(self):
        """清单里就是 127.0.0.1：version+sha256 全对，仍然必须 400（真 SSRF 拦截）。"""
        st, _, body = self.apply({"version": "0.2.0", "sha256": FEED_SHA})
        self.assertEqual(st, 400, body)
        self.assertIn("公网", json.loads(body)["error"])
        self.assertEqual(downloads(), [])

    def test_manifest_mismatch_rejected(self):
        st, _, _ = self.apply({"version": "9.9.9", "sha256": FEED_SHA})
        self.assertEqual(st, 400)
        st, _, _ = self.apply({"version": "0.2.0", "sha256": "0" * 64})
        self.assertEqual(st, 400)

    def test_url_outside_manifest_rejected(self):
        st, _, body = self.apply({"version": "0.2.0", "sha256": FEED_SHA,
                                  "url": "http://93.184.216.34/pkg.zip"})
        self.assertEqual(st, 400, body)
        self.assertIn("待装清单", json.loads(body)["error"])

    def test_update_requires_token(self):
        st, _, _ = self.apply({"version": "0.2.0", "sha256": FEED_SHA}, token=None)
        self.assertEqual(st, 403)

    def test_url_allowed_unit(self):
        bad = ["file:///C:/Windows/win.ini", "ftp://example.com/a.zip",
               "http://127.0.0.1/a", "http://10.1.2.3/a", "http://169.254.169.254/a",
               "http://[::1]/a", "http://[fe80::1]/a", "http://[fd00::1]/a",
               "http://0.0.0.0/a", "http://user:pw@93.184.216.34/a", "javascript:alert(1)"]
        for url in bad:
            ok, _why = server.url_allowed(url)
            self.assertFalse(ok, url)
        ok, _ = server.url_allowed("http://93.184.216.34/pkg.zip")
        self.assertTrue(ok)

    def test_redirect_handler_blocks_internal_target(self):
        h = server._SafeRedirect()
        self.assertIsNone(h.redirect_request(None, None, 302, "Found", {},
                                             "http://127.0.0.1:8080/pkg.zip"))
        self.assertIsNone(h.redirect_request(None, None, 302, "Found", {},
                                             "http://169.254.169.254/x"))


class BadInputTests(unittest.TestCase):
    def test_bad_content_length_headers(self):
        for cl in ("abc", "-5", "999999999", "300000", "1e6", ""):
            payload = (f"POST /api/search HTTP/1.1\r\nHost: 127.0.0.1:{PORT}\r\n"
                       f"Content-Type: application/json\r\nX-MB-Token: {TOKEN}\r\n"
                       f"Content-Length: {cl}\r\n\r\n").encode()
            resp = raw_exchange(payload)
            self.assertTrue(resp.startswith(b"HTTP/1.1 400"), (cl, resp[:80]))
            self.assertIn(b'"error"', resp)

    def test_bad_query_params_400(self):
        for path in ("/api/activity?limit=abc", "/api/inbox?limit=-1",
                     "/api/search?q=x&limit=abc", "/api/search?q=a&limit=1e3"):
            st, _, body = call("GET", path)
            self.assertEqual(st, 400, path)
            self.assertIn("error", json.loads(body))

    def test_bad_json_bodies_400(self):
        for payload in ({"q": ["a"]}, {"q": 1}, {"limit": "abc"}, [1, 2]):
            st, _, body = post_json("/api/search", payload)
            self.assertEqual(st, 400, payload)
            self.assertNotIn("Traceback", body.decode("utf-8", "ignore"))
        st, _, _ = call("POST", "/api/search", b"not json",
                        headers={"X-MB-Token": TOKEN}, ctype="application/json")
        self.assertEqual(st, 400)
        st, _, _ = post_json("/api/precipitate", {})
        self.assertEqual(st, 400)
        st, _, _ = post_json("/api/precipitate", {"card": {}})
        self.assertEqual(st, 400)

    def test_server_alive_after_bad_input(self):
        st, _, body = call("GET", "/api/health")
        self.assertEqual(st, 200)
        self.assertTrue(json.loads(body)["ok"])


class InternalErrorMaskingTests(unittest.TestCase):
    def test_500_returns_internal_only(self):
        original = server.kb

        def boom():
            raise RuntimeError("boom-secret-detail /C:/private/path")

        server.kb = boom
        try:
            st, _, body = call("GET", "/api/stats")
            self.assertEqual(st, 500)
            self.assertEqual(json.loads(body), {"error": "internal"})
            self.assertNotIn(b"boom-secret-detail", body)
            st, _, body = post_json("/api/reindex", {})
            self.assertEqual(st, 500)
            self.assertEqual(json.loads(body), {"error": "internal"})
        finally:
            server.kb = original
        log = (TMP / "index" / "server-errors.log").read_text(encoding="utf-8")
        self.assertIn("boom-secret-detail", log)


class PrecipitateValidationTests(unittest.TestCase):
    """O1：/api/precipitate 缺/空/类型错字段 → 400 {"error":"missing field: X"}，不产生 inbox 文件。"""

    REQUIRED = ["id", "title", "category", "aliases", "tags", "summary",
                "steps", "verification", "limitations", "source"]

    def _assert_400(self, payload, field=None, ctype="application/json"):
        before = inbox_count()
        if isinstance(payload, (dict, list)):
            st, _, body = post_json("/api/precipitate", payload)
        else:
            st, _, body = call("POST", "/api/precipitate", payload,
                               headers={"X-MB-Token": TOKEN}, ctype=ctype)
        self.assertEqual(st, 400, (payload, body))
        self.assertEqual(inbox_count(), before, "400 却写了 inbox")
        if field is not None:
            self.assertEqual(json.loads(body)["error"], "missing field: " + field)
        else:
            self.assertIn("error", json.loads(body))

    def test_missing_each_required_field(self):
        for field in self.REQUIRED:
            card = dict(CARD)
            card.pop(field)
            self._assert_400({"card": card}, field)

    def test_empty_object_and_null_container(self):
        self._assert_400({})                       # 顶层无 card
        self._assert_400({"card": {}})              # 空卡 → 首个必填 id
        self._assert_400({"card": None})            # card 非 dict
        self._assert_400(b"")                        # 空 body
        self._assert_400(b"null")                    # JSON null，非对象

    def test_type_errors(self):
        cases = [("id", 123), ("title", 123), ("category", []),
                 ("tags", "not-a-list"), ("steps", [1, 2]),
                 ("summary", None), ("verification", ""), ("source", 0)]
        for field, val in cases:
            card = dict(CARD)
            card[field] = val
            self._assert_400({"card": card}, field)


    def test_unknown_field_rejected(self):
        card = dict(CARD)
        card["surprise"] = "x"
        before = inbox_count()
        st, _, body = post_json("/api/precipitate", {"card": card})
        self.assertEqual(st, 400, body)
        self.assertEqual(json.loads(body)["error"], "unknown field: surprise")
        self.assertEqual(inbox_count(), before, "未知字段 400 却写了 inbox")

    def test_unknown_field_checked_after_required(self):
        # 缺必填优先报 missing；必填齐全后才报 unknown
        card = dict(CARD)
        card["foo"] = 1
        self._assert_400({"card": card})
        self.assertIn("unknown field", post_json("/api/precipitate", {"card": card})[2].decode("utf-8"))

    def test_allowed_optional_fields_not_rejected(self):
        # 合法可选字段不得被白名单误杀（直接走校验函数，不落 inbox）
        card = dict(CARD)
        card.update(status="draft", evidence=[], review={"by": "qa"},
                    created="2026-01-01", updated="2026-01-02")
        server._validate_candidate(card)          # 不抛即通过
        bad = dict(CARD)
        bad["unexpected_key"] = 1
        with self.assertRaises(server.BadRequest):
            server._validate_candidate(bad)


class ConcurrentImportHttpTests(unittest.TestCase):
    """T4：20 线程并发 /api/import 必须全部 200，0 个 400、0 个 5xx，数据无损。"""

    NOTE_TEXT = """---
id: seed-import-card
title: 并发导入种子卡
category: 测试
aliases:
  - 并发导入种子
tags: [test]
summary: 并发导入基线。
status: verified
created: 2026-12-07
updated: 2026-12-07
source: 测试
---

# 正文
并发导入基线正文。
"""

    def test_20_concurrent_http_imports(self):
        kb = server.kb()
        seed_dir = TMP / "_seedimport"
        seed_dir.mkdir(parents=True, exist_ok=True)
        src = seed_dir / "seed-import-card.md"
        src.write_text(self.NOTE_TEXT, encoding="utf-8")
        kb.add(src, use_vector=False)
        archive = kb.backup(validate=False)
        payload = archive.read_bytes()
        # 隔离向量重建（不改变并发切换路径），避免测试机无模型导致无关失败
        original_restore = kb.restore_backup
        kb.restore_backup = lambda source, **kw: original_restore(source, use_vector=False, **kw)

        codes: list[int] = []
        lock = threading.Lock()

        def worker(_index: int) -> None:
            st, _hdrs, _body = call("POST", "/api/import", payload,
                                    headers={"X-MB-Token": TOKEN}, ctype="application/zip")
            with lock:
                codes.append(st)

        with ThreadPoolExecutor(max_workers=20) as pool:
            list(pool.map(worker, range(20)))
        self.assertEqual(codes.count(200), 20, f"import 状态码分布: {codes}")
        self.assertFalse([c for c in codes if c >= 500], f"出现 5xx: {codes}")
        st, _h, body = call("GET", "/api/health")
        self.assertEqual(st, 200)
        self.assertTrue(json.loads(body).get("ok"), body[:200])


class ExportImportRoundTripTests(unittest.TestCase):
    """Round 6 次要项：/api/export 产物必须能被 /api/import 直接回灌（小写 manifest.json + 逐文件 sha256）。"""

    NOTE = """---
id: roundtrip-card-export
title: 导出回灌往返卡片
category: 测试
aliases:
  - 往返卡
tags: [test]
summary: export→import 往返一致性用卡。
status: verified
created: 2026-12-07
updated: 2026-12-07
source: 测试
---

# 正文
导出回灌往返正文，用于验证内容与卡数一致。
"""

    def test_export_then_import_roundtrip(self):
        import io as _io
        import zipfile as _zipfile
        kb = server.kb()
        seed_dir = TMP / "_roundtrip_seed"
        seed_dir.mkdir(parents=True, exist_ok=True)
        src = seed_dir / "roundtrip-card-export.md"
        src.write_text(self.NOTE, encoding="utf-8")
        kb.add(src, use_vector=False)

        notes_dir = TMP / "notes"
        live_before = {p.relative_to(notes_dir).as_posix(): p.read_bytes()
                       for p in notes_dir.rglob("*.md")}
        rel = next((k for k in live_before if k.endswith("roundtrip-card-export.md")), None)
        self.assertIsNotNone(rel, f"未找到刚落库的卡片: {list(live_before)}")
        content = live_before[rel]

        st, _h, zip_bytes = call("POST", "/api/export", body={},
                                 headers={"X-MB-Token": TOKEN}, ctype="application/json")
        self.assertEqual(st, 200, f"export 状态: {st}")
        self.assertEqual(zip_bytes[:2], b"PK", "export 未返回 zip")
        with _zipfile.ZipFile(_io.BytesIO(zip_bytes)) as z:
            names = z.namelist()
            self.assertIn("manifest.json", names, f"导出包未见 manifest.json: {names[:5]}")
            self.assertNotIn("MANIFEST.json", names, "导出仍写大写 MANIFEST.json")
            man = json.loads(z.read("manifest.json"))
            zip_rel = "notes/" + rel
            self.assertIn(zip_rel, man.get("files", {}), "manifest.files 缺少逐文件条目")
            self.assertEqual(
                man["files"][zip_rel]["sha256"],
                hashlib.sha256(content).hexdigest(),
                "manifest 内 sha256 与被导出文件不一致")

        # 删掉这张卡模拟丢失，再用导出包回灌，要求内容逐字节恢复、卡集合不变
        target = notes_dir / rel
        target.unlink()
        self.assertFalse(target.exists())
        st2, _h2, body2 = call("POST", "/api/import", zip_bytes,
                               headers={"X-MB-Token": TOKEN}, ctype="application/zip")
        self.assertEqual(st2, 200, f"import 状态: {st2} body={body2[:300]}")
        self.assertTrue(json.loads(body2).get("ok"), body2[:300])
        self.assertTrue(target.exists(), "回灌后卡片未恢复")
        self.assertEqual(target.read_bytes(), content, "回灌内容不一致")
        live_after = {p.relative_to(notes_dir).as_posix(): p.read_bytes()
                      for p in notes_dir.rglob("*.md")}
        self.assertEqual(set(live_after), set(live_before), "回灌后卡集合不一致")


# ── QA round9 §2：POST /api/mcp/setup 的 project_root 白名单 ──────────────────
ALLOWED_ERROR = "project_root outside allowed roots"


def _junction(link: Path, target: Path) -> bool:
    try:
        subprocess.run(["cmd", "/c", "mklink", "/J", str(link), str(target)],
                       capture_output=True, check=False, timeout=20)
    except (OSError, subprocess.SubprocessError):
        return False
    return link.exists()


class McpSetupRootGuardHttpTests(unittest.TestCase):
    """6 类逃逸一律 400 + 零落盘；合法项目根 200。"""

    def setUp(self):
        self.base = TMP / ("_mcp_guard_" + uuid.uuid4().hex[:8])
        self.base.mkdir(parents=True, exist_ok=True)
        self.outside = CODE.parent / ("_qa9_escape_" + uuid.uuid4().hex)
        self.outside.mkdir(parents=True, exist_ok=True)

    def tearDown(self):
        shutil.rmtree(self.base, ignore_errors=True)
        shutil.rmtree(self.outside, ignore_errors=True)

    def _post(self, project_root, targets="claude", write=True):
        st, _h, body = post_json("/api/mcp/setup", {
            "targets": targets, "write": write, "project_root": str(project_root)})
        return st, body

    def assertEscapeDenied(self, project_root):
        st, body = self._post(project_root)
        self.assertEqual(st, 400, f"{project_root} → {st} {body[:200]}")
        self.assertEqual(json.loads(body), {"error": ALLOWED_ERROR})

    def test_relative_traversal_denied(self):
        self.assertEscapeDenied(r"..\..\Windows\System32")
        self.assertEscapeDenied("../../Windows/System32")

    def test_absolute_system_dir_denied(self):
        win_tmp = Path(r"C:\Windows\Temp") / ("mb-qa9-" + uuid.uuid4().hex[:8])
        self.assertEscapeDenied(Path(r"C:\Windows\System32"))
        self.assertEscapeDenied(win_tmp)
        self.assertFalse(win_tmp.exists(), "越界目录被创建")

    def test_unc_denied(self):
        self.assertEscapeDenied(r"\\127.0.0.1\share\mb")

    def test_env_var_literal_denied(self):
        self.assertEscapeDenied(r"%APPDATA%\MemoryBase\..\..\..\Windows")

    def test_junction_escape_denied_and_empty(self):
        link = self.base / "link"
        if not _junction(link, self.outside):
            self.skipTest("本机无法创建 junction")
        self.assertEscapeDenied(link)
        self.assertEqual(list(self.outside.rglob(".mcp.json")), [])

    def test_missing_dir_denied_and_not_created(self):
        missing = self.base / "does-not-exist"
        self.assertEscapeDenied(missing)
        self.assertFalse(missing.exists(), "不存在的 project_root 被创建")

    def test_legit_root_writes_200(self):
        proj = self.base / "proj"
        proj.mkdir()
        (proj / ".mcp.json").write_text(
            json.dumps({"other": {"keep": True}}), encoding="utf-8")
        st, body = self._post(proj)
        self.assertEqual(st, 200, body[:300])
        data = json.loads(body)
        self.assertTrue(data.get("ok"), body[:300])
        self.assertTrue(data["results"][0]["ok"])
        cfg = json.loads((proj / ".mcp.json").read_text(encoding="utf-8"))
        self.assertEqual(list(cfg["mcpServers"]), ["memory-base"])
        self.assertEqual(cfg["other"], {"keep": True})

    def test_10_concurrent_writes_all_ok_single_segment(self):
        proj = self.base / "conc"
        proj.mkdir()
        (proj / ".mcp.json").write_text(json.dumps({"other": 1}), encoding="utf-8")
        out = []

        def hit():
            out.append(self._post(proj))

        threads = [threading.Thread(target=hit) for _ in range(10)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        self.assertEqual(len(out), 10)
        bad = [(st, b[:160]) for st, b in out if st != 200 or not json.loads(b).get("ok")]
        self.assertEqual(bad, [])
        cfg = json.loads((proj / ".mcp.json").read_text(encoding="utf-8"))
        self.assertEqual(list(cfg["mcpServers"]), ["memory-base"])
        self.assertEqual(cfg["other"], 1)

    def test_write_failure_error_body_has_no_abs_path(self):
        proj = self.base / "bad"
        proj.mkdir()
        (proj / ".cursor").write_text("not a dir", encoding="utf-8")  # 让 mkdir 失败
        st, body = self._post(proj, targets="cursor")
        self.assertEqual(st, 500, body[:300])
        data = json.loads(body)
        self.assertFalse(data.get("ok"))
        text = json.dumps(data, ensure_ascii=False)
        self.assertNotIn(str(TMP), text, "错误体泄露了绝对路径")
        self.assertNotIn("C:\\", text, "错误体泄露了绝对路径")
        self.assertNotIn(str(proj), text, "错误体泄露了绝对路径")
        for item in data.get("results", []):
            self.assertNotIn("path", item)
            self.assertNotIn("backup", item)


def _build_import_payload() -> bytes:
    """落一张种子卡并打包成可 /api/import 的备份包（禁向量，隔离模型依赖）。"""
    kb = server.kb()
    seed_dir = TMP / "_prune_seed"
    seed_dir.mkdir(parents=True, exist_ok=True)
    src = seed_dir / "prune-seed-card.md"
    src.write_text(
        "---\nid: prune-seed-card\ntitle: 清理并发种子卡\ncategory: 测试\n"
        "aliases: [清理种子]\ntags: [test]\nsummary: 200 并发与混合读写种子。\n"
        "status: verified\ncreated: 2026-12-07\nupdated: 2026-12-07\nsource: 测试\n---\n\n"
        "# 正文\n清理并发基线正文。\n",
        encoding="utf-8")
    kb.add(src, use_vector=False)
    return kb.backup(validate=False).read_bytes()


def _force_no_vector(kb):
    """把 kb.restore_backup 固定为 use_vector=False，返回原实例方法以便还原。

    直接取「类实现」调用，避开同类其它用例遗留的实例级包装 lambda（否则多层包装会重复
    传 use_vector 关键字 → TypeError → 500）。测试机无向量模型时也隔离掉无关失败。
    """
    impl = server.KnowledgeBase.restore_backup
    prev = kb.restore_backup
    kb.restore_backup = lambda source, **kw: impl(
        kb, source, use_vector=False, prefer_backup=kw.get("prefer_backup", False))
    return prev


class ConcurrentImport200HttpTests(unittest.TestCase):
    """QA round10 #7：40 线程 × 5 = 200 次并发 /api/import 必须全部 200。

    复现旧缺陷：并发时别的线程 prune 把在途 _upload-*.zip 当旧备份删掉 → 166/200 返回 400。
    修复后：在途临时包受 _BACKUP_LOCK 保护且被 prune 保留名单排除，应 200/200。
    """

    def test_200_concurrent_imports_all_200(self):
        payload = _build_import_payload()
        kb = server.kb()
        original_restore = _force_no_vector(kb)
        codes: list[int] = []
        lock = threading.Lock()

        def worker(_i: int) -> None:
            for _ in range(5):
                st, _h, body = call("POST", "/api/import", payload,
                                    headers={"X-MB-Token": TOKEN}, ctype="application/zip")
                with lock:
                    codes.append(st)
                if st != 200:
                    with lock:
                        self.fail("import 非 200: %s body=%s" % (st, body[:160]))

        try:
            with ThreadPoolExecutor(max_workers=40) as pool:
                list(pool.map(worker, range(40)))
        finally:
            kb.restore_backup = original_restore
        self.assertEqual(len(codes), 200, "实际请求数: %d" % len(codes))
        self.assertEqual(codes.count(200), 200, "状态码分布: %s" % codes)
        self.assertFalse([c for c in codes if c >= 500], "出现 5xx: %s" % codes)
        st, _h, body = call("GET", "/api/health")
        self.assertEqual(st, 200)
        self.assertTrue(json.loads(body).get("ok"), body[:200])


class MixedReadWriteNoDeadlockTests(unittest.TestCase):
    """QA round10 #7：20 轮 × 20 并发混合读写（10 读 health + 10 写 import）无死锁、全 200。"""

    def test_20x20_mixed_read_write(self):
        payload = _build_import_payload()
        kb = server.kb()
        original_restore = _force_no_vector(kb)

        def do_read(_i: int):
            st, _h, b = call("GET", "/api/health")
            return st, b

        def do_write(_i: int):
            st, _h, b = call("POST", "/api/import", payload,
                             headers={"X-MB-Token": TOKEN}, ctype="application/zip")
            return st, b

        results: list = []
        try:
            with ThreadPoolExecutor(max_workers=20) as pool:
                for _round in range(20):
                    futs = [pool.submit(do_read, k) if k % 2 == 0 else pool.submit(do_write, k)
                            for k in range(20)]
                    for f in futs:
                        # 超时即视为死锁（socket 也有 timeout 兜底）
                        results.append(f.result(timeout=120))
        finally:
            kb.restore_backup = original_restore
        codes = [st for st, _b in results]
        bad = [(st, b[:200]) for st, b in results if st != 200]
        self.assertEqual(len(codes), 400, "实际请求数: %d" % len(codes))
        self.assertEqual(codes.count(200), 400, "非 200: %s" % bad[:5])
        self.assertFalse([c for c in codes if c >= 500], "出现 5xx: %s" % bad[:5])


class StaticNulPathTests(unittest.TestCase):
    """NUL 字节路径不得 500（Path.resolve 的 ValueError → 400）。"""

    def test_nul_paths_are_400(self):
        for path in ("/web/%00", "/web/app.js%00.png", "/web/a%00/b.css"):
            st, _h, body = call("GET", path)
            self.assertEqual(st, 400, f"{path} → {st} {body[:200]}")
            self.assertEqual(json.loads(body), {"error": "bad path"})


if __name__ == "__main__":
    unittest.main()