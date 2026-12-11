"""回归 QA 第二轮（adversary）暴露的健壮性缺口。

覆盖 D1–D4 与一个 fuzz 精简版（随机/畸形请求体一律 4xx，不得 5xx）：
  D1 JSON 深度 / 孤立代理项 / 坏 JSON / 非对象 → 400，绝不 RecursionError 500
  D2 加密 zip / 损坏中央目录 → 400，人话「压缩包损坏或已加密」
  D3 错误体不得泄露绝对路径（只给包内相对路径或通用描述）
  D4 manifest 类型混淆（[] / 字符串 / 条目缺 sha）→ 400，绝不跳过 sha 校验

全部复用 tests/test_api_security.py 的临时实例（同一 127.0.0.1 随机端口、同一 temp 根），
不读写生产数据、不碰注册表、不污染 8799。导入用的坏包都在校验阶段失败，
不会进入 rebuild / 切换活库，因此不会改动共享的临时库内容。
"""
from __future__ import annotations

import hashlib
import io
import json
import random
import unittest
import zipfile

try:                                   # discover 模式：模块名是 test_api_security
    import test_api_security as api
except ImportError:                    # 作为 tests.xxx 包导入时
    from tests import test_api_security as api  # type: ignore

_ABS_PATH = __import__("re").compile(r"[A-Za-z]:[\\/]")


def setUpModule():
    if api.HTTPD is None:              # 单独跑本文件时，复用/启 security 的实例
        api.setUpModule()


def _upload(data: bytes):
    """POST /api/import 原始 zip 字节流（上传端点走 Content-Type + token 守卫）。"""
    return api.call("POST", "/api/import", body=data,
                    headers={"X-MB-Token": api.TOKEN, "Content-Type": "application/zip"})


def _mkzip(files: dict) -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as z:
        for name, data in files.items():
            z.writestr(name, data if isinstance(data, bytes) else str(data))
    return buf.getvalue()


def _sha(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _encrypt_flag(zip_bytes: bytes) -> bytes:
    """把 zip 的通用位标记位 0（加密位）置 1，模拟加密包：读取时 zipfile 抛 RuntimeError。"""
    import struct
    b = bytearray(zip_bytes)
    for sig, off in ((b"PK\x03\x04", 6), (b"PK\x01\x02", 8)):
        i = 0
        while True:
            i = b.find(sig, i)
            if i < 0:
                break
            fl = struct.unpack_from("<H", b, i + off)[0] | 1
            struct.pack_into("<H", b, i + off, fl)
            i += 4
    return bytes(b)


def _text(payload: bytes) -> str:
    return payload.decode("utf-8", "replace")


class JsonBodyRobustness(unittest.TestCase):
    """D1：请求体读取后统一校验，深度/代理项/坏 JSON 一律 400。"""

    def _post_search(self, payload):
        return api.post_json("/api/search", payload)

    def _assert_400(self, payload):
        status, _, data = self._post_search(payload)
        self.assertEqual(status, 400, f"payload={payload!r} -> {status} {_text(data)[:200]}")
        body = _text(data)
        self.assertIn("error", data.decode("utf-8", "replace").lower())
        self.assertNotIn("Traceback", body)
        return body

    def test_lone_surrogate_is_400(self):
        # json.dumps 会把孤立代理项转义成 "\\ud800"；服务端 loads 后是裸代理项，utf-8 编码会炸 → 必须 400
        self._assert_400({"q": "\ud800"})

    def test_deep_nesting_is_400(self):
        deep = '{"a":' + "[" * 300 + "]" * 300 + "}"
        status, _, data = api.call("POST", "/api/search", body=deep,
                                   headers={"X-MB-Token": api.TOKEN, "Content-Type": "application/json"})
        self.assertEqual(status, 400, _text(data)[:200])
        self.assertIn("deep", _text(data).lower())

    def test_malformed_json_is_400(self):
        status, _, data = api.call("POST", "/api/search", body=b"{not json",
                                   headers={"X-MB-Token": api.TOKEN, "Content-Type": "application/json"})
        self.assertEqual(status, 400)

    def test_non_object_json_is_400(self):
        status, _, data = self._post_search([1, 2, 3])
        self.assertEqual(status, 400)

    def test_oversized_body_is_400(self):
        import server  # noqa: F401  (确认常量存在)
        big = b'{"q":"' + b"a" * (260 * 1024) + b'"}'
        status, _, data = api.call("POST", "/api/search", body=big,
                                   headers={"X-MB-Token": api.TOKEN, "Content-Type": "application/json"})
        self.assertEqual(status, 400, _text(data)[:200])


class ImportZipRobustness(unittest.TestCase):
    """D2/D4：加密、损坏、manifest 类型混淆都收敛为 400 人话。"""

    def _import(self, data):
        status, _, body = _upload(data)
        text = _text(body)
        self.assertLess(status, 500, f"zip 导入出现 5xx: {status} {text[:200]}")
        self.assertNotIn("Traceback", text)
        return status, text

    def _bad_zip_400(self, data, needles):
        status, text = self._import(data)
        self.assertEqual(status, 400, text[:200])
        self.assertTrue(any(n in text for n in needles), f"未命中期望文案 {needles}: {text[:200]}")
        return text

    def test_corrupt_zip_is_400(self):
        self._bad_zip_400(b"definitely not a zip file", ["压缩包", "损坏", "加密"])

    def test_encrypted_zip_is_400(self):
        content = b"hello"
        good = _mkzip({
            "manifest.json": json.dumps({"files": {"notes/e.md": {"sha256": _sha(content)}}}),
            "notes/e.md": content,
        })
        self._bad_zip_400(_encrypt_flag(good), ["压缩包", "加密"])

    def test_manifest_empty_array_is_400(self):
        # D4：[] 曾会兜底成 {} 跳过 sha；现在必须 400
        self._bad_zip_400(_mkzip({"manifest.json": "[]", "notes/a.md": "x"}),
                          ["空数组", "manifest"])

    def test_manifest_not_object_is_400(self):
        self._bad_zip_400(_mkzip({"manifest.json": '"a string"', "notes/a.md": "x"}),
                          ["对象", "manifest"])

    def test_manifest_files_must_be_object(self):
        self._bad_zip_400(_mkzip({"manifest.json": json.dumps({"files": "nope"}), "notes/a.md": "x"}),
                          ["对象", "files"])

    def test_entry_missing_sha256_is_rejected(self):
        # D4：任何条目缺 sha256 都必须拒绝，绝不静默放行
        self._bad_zip_400(_mkzip({
            "manifest.json": json.dumps({"files": {"notes/a.md": {}}}),
            "notes/a.md": "content without sha",
        }), ["sha256", "校验"])

    def test_entry_bad_sha256_is_rejected(self):
        self._bad_zip_400(_mkzip({
            "manifest.json": json.dumps({"files": {"notes/a.md": {"sha256": "deadbeef"}}}),
            "notes/a.md": "tampered content",
        }), ["校验失败", "sha256"])

    def test_manifest_missing_entry_is_rejected(self):
        self._bad_zip_400(_mkzip({
            "manifest.json": json.dumps({"files": {}}),
            "notes/a.md": "unlisted file",
        }), ["缺少条目", "校验"])

    def test_manifest_object_notes_key(self):
        # 走 _manifest_files 的 dict + "notes" 分支：缺 sha → 仍拒绝
        self._bad_zip_400(_mkzip({
            "manifest.json": json.dumps({"notes": {"notes/a.md": {}}}),
            "notes/a.md": "x",
        }), ["sha256", "校验"])

    def test_manifest_object_no_files_no_notes(self):
        # dict 既无 files 也无 notes → 归一化成 {} → 条目查不到 → 拒绝
        self._bad_zip_400(_mkzip({
            "manifest.json": json.dumps({"version": 1}),
            "notes/a.md": "x",
        }), ["缺少条目", "校验"])

    def test_manifest_array_path_form(self):
        # 对象数组 + path 字段：缺 sha → 拒绝（覆盖数组 path 分支）
        self._bad_zip_400(_mkzip({
            "manifest.json": json.dumps([{"path": "notes/a.md"}]),
            "notes/a.md": "x",
        }), ["sha256", "校验"])

    def test_manifest_array_entry_missing_path(self):
        self._bad_zip_400(_mkzip({
            "manifest.json": json.dumps([{"sha256": "x"}]),
            "notes/a.md": "x",
        }), ["path", "name", "manifest"])


class ErrorPathLeak(unittest.TestCase):
    """D3：错误体只给相对包内路径或通用描述，绝不回显本机绝对路径。"""

    def test_no_frontmatter_note_hides_abs_path(self):
        content = b"just some text, no yaml frontmatter\n"
        data = _mkzip({
            "manifest.json": json.dumps({"files": {"notes/link.md": {"sha256": _sha(content)}}}),
            "notes/link.md": content,
        })
        status, _, body = _upload(data)
        text = _text(body)
        self.assertEqual(status, 400, text[:200])
        self.assertNotIn("Traceback", text)
        # 关键：不得泄露绝对路径
        self.assertIsNone(_ABS_PATH.search(text), f"错误体泄露盘符路径: {text[:300]}")
        self.assertNotIn(str(api.TMP), text, "错误体泄露临时根目录")
        # 但应保留可定位的相对包内路径
        self.assertIn("notes/link.md", text)


class FuzzNo5xx(unittest.TestCase):
    """fuzz 精简版：随机 / 畸形请求体在 JSON 与上传端点上都必须 4xx，零 5xx。"""

    def test_random_bodies_never_5xx(self):
        rnd = random.Random(20251209)
        seeds = [b"", b"null", b"42", b'"s"', b"[1,2,3]", b"{bad json",
                 b"\xff\xfe\x00\x01", b"[" * 80 + b"]" * 80, b"\x00" * 32,
                 b'{"q":"\\ud800"}']
        for _ in range(20):
            seeds.append(bytes(rnd.randrange(0, 256) for _ in range(rnd.randint(0, 64))))
        for b in seeds:
            st, _, data = api.call("POST", "/api/search", body=b,
                                   headers={"X-MB-Token": api.TOKEN, "Content-Type": "application/json"})
            self.assertLess(st, 500, f"search 出现 5xx({st}) 对 {b!r}: {_text(data)[:150]}")
            st, _, data = api.call("POST", "/api/import", body=b,
                                   headers={"X-MB-Token": api.TOKEN, "Content-Type": "application/zip"})
            self.assertLess(st, 500, f"import 出现 5xx({st}) 对 {b!r}: {_text(data)[:150]}")


if __name__ == "__main__":
    unittest.main()
