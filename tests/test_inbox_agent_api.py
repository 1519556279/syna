"""候选删除 / Agent Skill 状态与安装 / MCP exists 字段的接口测试。

临时 MB_ROOT + 临时 USERPROFILE，不碰真实数据与用户目录。
"""
from __future__ import annotations

import http.client
import json
import os
import shutil
import sys
import tempfile
import threading
import unittest
from unittest import mock
from pathlib import Path

CODE = Path(__file__).resolve().parent.parent
TMP = Path(tempfile.mkdtemp(prefix="mb-inbox-"))
HOME = TMP / "home"
for sub in ("notes", "imports/inbox", "index", "backups", "downloads",
            "home/.agents/skills", "home/.claude", "home/.dsh/profiles", "home/.codex", "home/.cursor"):
    (TMP / sub).mkdir(parents=True, exist_ok=True)
(HOME / ".claude.json").write_text("{}", encoding="utf-8")
if (CODE / "config.json").exists():
    shutil.copy(CODE / "config.json", TMP / "config.json")

_ENV_KEYS = ("MB_ROOT", "MB_DOWNLOADS", "MB_VERSION_FILE", "USERPROFILE")
_OLD_ENV = {k: os.environ.get(k) for k in _ENV_KEYS}
os.environ["MB_ROOT"] = str(TMP)
os.environ["MB_DOWNLOADS"] = str(TMP / "downloads")
os.environ["MB_VERSION_FILE"] = str(TMP / "version.json")
os.environ["USERPROFILE"] = str(HOME)

sys.path.insert(0, str(CODE / "desktop"))
import server  # noqa: E402
import agent_setup  # noqa: E402

# 只让本模块的 server/agent_setup 看到临时家目录，避免污染后续测试。
for _k, _v in _OLD_ENV.items():
    if _v is None:
        os.environ.pop(_k, None)
    else:
        os.environ[_k] = _v

HTTPD = None
PORT = 0
TOKEN = ""
THREAD = None


def setUpModule():
    global HTTPD, PORT, TOKEN, THREAD
    server.ROOT = TMP
    server.INBOX = TMP / "imports" / "inbox"
    HTTPD = server.ThreadingHTTPServer(("127.0.0.1", 0), server.Handler)
    PORT = HTTPD.server_address[1]
    TOKEN = server.current_token()
    THREAD = threading.Thread(target=HTTPD.serve_forever, daemon=True)
    THREAD.start()


def tearDownModule():
    if HTTPD:
        HTTPD.shutdown()
        HTTPD.server_close()
    shutil.rmtree(TMP, ignore_errors=True)


def req(method, path, body=None, token=True):
    conn = http.client.HTTPConnection("127.0.0.1", PORT, timeout=5)
    headers = {"Host": "localhost:%d" % PORT}
    data = None
    if body is not None:
        data = json.dumps(body).encode()
        headers["Content-Type"] = "application/json"
    if token:
        headers["X-MB-Token"] = TOKEN
    conn.request(method, path, body=data, headers=headers)
    r = conn.getresponse()
    raw = r.read()
    conn.close()
    try:
        return r.status, json.loads(raw.decode("utf-8"))
    except Exception:
        return r.status, raw


class InboxDeleteTests(unittest.TestCase):
    def setUp(self):
        self.inbox = TMP / "imports" / "inbox"
        for f in self.inbox.rglob("*.json"):
            f.unlink()
        self.f = self.inbox / "draft-one.json"
        self.f.write_text(json.dumps({"id": "draft-one", "title": "t"}), encoding="utf-8")

    def test_delete_removes_file(self):
        st, d = req("POST", "/api/inbox/delete", {"file": "imports/inbox/draft-one.json"})
        self.assertEqual(st, 200)
        self.assertTrue(d["ok"])
        self.assertFalse(self.f.exists())

    def test_traversal_rejected(self):
        st, d = req("POST", "/api/inbox/delete", {"file": "../config.json"})
        self.assertEqual(st, 400)
        self.assertIn("inside imports/inbox", d["error"])

    def test_non_json_rejected(self):
        p = self.inbox / "x.txt"
        p.write_text("x", encoding="utf-8")
        st, _ = req("POST", "/api/inbox/delete", {"file": "imports/inbox/x.txt"})
        self.assertEqual(st, 400)

    def test_missing_file_404(self):
        st, _ = req("POST", "/api/inbox/delete", {"file": "imports/inbox/nope.json"})
        self.assertEqual(st, 404)


class AgentSkillTests(unittest.TestCase):
    def test_status_shape(self):
        st, d = req("GET", "/api/agent/status")
        self.assertEqual(st, 200)
        self.assertIsInstance(d["targets"], list)
        names = {t["agent"] for t in d["targets"]}
        self.assertIn("dsh", names)
        self.assertTrue(all("installed" in t for t in d["targets"]))

    def test_install_writes_skill_and_rule(self):
        with mock.patch.dict(os.environ, {"USERPROFILE": str(HOME)}):
            st, d = req("POST", "/api/agent/install", {})
            self.assertEqual(st, 200)
            self.assertTrue(d["ok"])
            skill = HOME / ".agents" / "skills" / "memory-base" / "SKILL.md"
            rule = HOME / ".dsh" / "AGENTS.md"
            self.assertTrue(skill.exists())
            self.assertTrue(rule.exists())
            self.assertIn("MEMORY-BASE:BEGIN", rule.read_text(encoding="utf-8"))
            st, d = req("GET", "/api/agent/status")
        rows = {t["agent"]: t for t in d["targets"]}
        self.assertTrue(rows["dsh"]["installed"])

    def test_install_requires_token(self):
        st, _ = req("POST", "/api/agent/install", {}, token=False)
        self.assertEqual(st, 403)


class McpExistsTests(unittest.TestCase):
    def test_status_has_exists_flag(self):
        st, d = req("GET", "/api/mcp/status")
        self.assertEqual(st, 200)
        self.assertTrue(d["targets"])
        self.assertTrue(all("exists" in t for t in d["targets"]))


if __name__ == "__main__":
    unittest.main(verbosity=2)
