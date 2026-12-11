"""MCP Server 协议与工具测试：JSON-RPC 分发、四个工具、只读门禁、stdio 往返。"""
from __future__ import annotations

import importlib.util
import json
import shutil
import subprocess
import sys
import tempfile
import threading
import unittest
import uuid
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "app"))
spec = importlib.util.spec_from_file_location("mcp_server", ROOT / "app" / "mcp_server.py")
mcp_server = importlib.util.module_from_spec(spec)
spec.loader.exec_module(mcp_server)
sys.modules["mcp_server"] = mcp_server

CARD = {
    "id": "unit-card", "title": "单测候选", "category": "测试", "aliases": ["单测"],
    "tags": ["unit"], "summary": "单测用候选卡", "steps": ["步骤一"],
    "verification": "跑单测", "limitations": "仅单测", "source": "tests/test_mcp_server.py",
}


def call(handler, method, params=None, mid=1):
    req = {"jsonrpc": "2.0", "id": mid, "method": method}
    if params is not None:
        req["params"] = params
    return mcp_server.dispatch(handler, req)


def payload_of(resp):
    return json.loads(resp["result"]["content"][0]["text"])


class DispatchTests(unittest.TestCase):
    def setUp(self):
        self.ro = mcp_server.MCPHandler(ROOT, readonly=True, use_vector=False)

    def test_initialize(self):
        resp = call(self.ro, "initialize", {"protocolVersion": "2024-11-05", "capabilities": {}})
        self.assertEqual(resp["jsonrpc"], "2.0")
        self.assertEqual(resp["result"]["serverInfo"]["name"], mcp_server.SERVER_NAME)
        self.assertEqual(resp["result"]["protocolVersion"], "2024-11-05")
        self.assertIn("tools", resp["result"]["capabilities"])
        self.assertTrue(resp["result"]["instructions"])

    def test_notification_no_response(self):
        req = {"jsonrpc": "2.0", "method": "notifications/initialized"}
        self.assertIsNone(mcp_server.dispatch(self.ro, req))

    def test_ping(self):
        self.assertEqual(call(self.ro, "ping")["result"], {})

    def test_unknown_method(self):
        resp = call(self.ro, "does/not/exist")
        self.assertEqual(resp["error"]["code"], -32601)

    def test_invalid_request_without_method(self):
        resp = mcp_server.dispatch(self.ro, {"jsonrpc": "2.0", "id": 1})
        self.assertEqual(resp["error"]["code"], -32600)


class ToolsListTests(unittest.TestCase):
    def setUp(self):
        self.h = mcp_server.MCPHandler(ROOT, readonly=True, use_vector=False)

    def test_four_tools(self):
        tools = call(self.h, "tools/list")["result"]["tools"]
        names = sorted(t["name"] for t in tools)
        self.assertEqual(names, ["capture_experience", "get_card", "search_experience", "stats"])

    def test_schema_required_fields(self):
        tools = {t["name"]: t for t in call(self.h, "tools/list")["result"]["tools"]}
        self.assertEqual(tools["search_experience"]["inputSchema"]["required"], ["query"])
        self.assertEqual(tools["get_card"]["inputSchema"]["required"], ["id"])

    def test_unknown_tool_errors(self):
        resp = call(self.h, "tools/call", {"name": "nope", "arguments": {}})
        self.assertEqual(resp["error"]["code"], -32602)


class ToolTests(unittest.TestCase):
    def setUp(self):
        self.ro = mcp_server.MCPHandler(ROOT, readonly=True, use_vector=False)
        self.tmp = Path(tempfile.mkdtemp(prefix="mcp-unit-"))
        self.rw = mcp_server.MCPHandler(self.tmp, readonly=False, use_vector=False)

    def test_stats(self):
        p = payload_of(call(self.ro, "tools/call", {"name": "stats", "arguments": {}}))
        self.assertIsInstance(p["notes"], int)
        self.assertGreater(p["notes"], 0)

    def test_search_returns_results(self):
        p = payload_of(call(self.ro, "tools/call",
                            {"name": "search_experience",
                             "arguments": {"query": "经验库 检索 沉淀", "limit": 3}}))
        self.assertGreaterEqual(p["count"], 1)
        self.assertIn("id", p["results"][0])

    def test_search_empty_query_error(self):
        resp = call(self.ro, "tools/call", {"name": "search_experience", "arguments": {"query": "  "}})
        self.assertTrue(resp["result"]["isError"])

    def test_search_bad_limit_error(self):
        resp = call(self.ro, "tools/call",
                    {"name": "search_experience", "arguments": {"query": "x", "limit": "3"}})
        self.assertTrue(resp["result"]["isError"])

    def test_get_card_and_missing(self):
        p = payload_of(call(self.ro, "tools/call",
                            {"name": "get_card", "arguments": {"id": "knowledge-ingestion-review-gate"}}))
        self.assertTrue(p["raw"])
        missing = call(self.ro, "tools/call", {"name": "get_card", "arguments": {"id": "no-such-card"}})
        self.assertTrue(missing["result"]["isError"])

    def test_capture_readonly_rejected(self):
        resp = call(self.ro, "tools/call",
                    {"name": "capture_experience", "arguments": {"card": CARD}})
        self.assertTrue(resp["result"]["isError"])

    def test_capture_writable_stages(self):
        resp = call(self.rw, "tools/call",
                    {"name": "capture_experience", "arguments": {"card": CARD}})
        self.assertFalse(resp["result"]["isError"])
        p = payload_of(resp)
        self.assertEqual(p["status"], "draft")
        self.assertTrue((self.tmp / p["staged"]).exists())

    def test_capture_via_json_string(self):
        resp = call(self.rw, "tools/call",
                    {"name": "capture_experience", "arguments": {"json": json.dumps(CARD)}})
        self.assertFalse(resp["result"]["isError"])

    def test_capture_missing_fields_rejected(self):
        resp = call(self.rw, "tools/call",
                    {"name": "capture_experience", "arguments": {"card": {"id": "x"}}})
        self.assertTrue(resp["result"]["isError"])

    def test_capture_project_memory_outside_rejected(self):
        resp = call(self.rw, "tools/call",
                    {"name": "capture_experience",
                     "arguments": {"card": CARD, "project_memory": "../../escape.md"}})
        self.assertTrue(resp["result"]["isError"])


class ServeTests(unittest.TestCase):
    def test_serve_dispatch_and_skip_notifications(self):
        h = mcp_server.MCPHandler(ROOT, readonly=True, use_vector=False)
        inp = (
            json.dumps({"jsonrpc": "2.0", "id": 1, "method": "initialize",
                        "params": {"protocolVersion": "2024-11-05"}}) + "\n"
            + json.dumps({"jsonrpc": "2.0", "method": "notifications/initialized"}) + "\n"
            + "not json\n"
            + json.dumps({"jsonrpc": "2.0", "id": 2, "method": "tools/list"}) + "\n"
        ).encode("utf-8")
        import io

        out = io.BytesIO()
        mcp_server.serve(h, io.BytesIO(inp), out)
        lines = [l for l in out.getvalue().decode("utf-8").splitlines() if l.strip()]
        parsed = [json.loads(l) for l in lines]
        # initialize + parse-error + tools/list = 3 行（通知不回包）
        self.assertEqual(len(parsed), 3)
        self.assertEqual(parsed[0]["result"]["serverInfo"]["name"], mcp_server.SERVER_NAME)
        self.assertEqual(parsed[1]["error"]["code"], -32700)
        self.assertEqual(len(parsed[2]["result"]["tools"]), 4)


class BranchCoverageTests(unittest.TestCase):
    """协议/工具的错误分支、批量与空行、自检与入口：把 mcp_server 的剩余分支钉住。"""

    def setUp(self):
        self.h = mcp_server.MCPHandler(ROOT, readonly=True, use_vector=False)
        self.tmp = Path(tempfile.mkdtemp(prefix="mcp-branch-"))
        self.rw = mcp_server.MCPHandler(self.tmp, readonly=False, use_vector=False)

    def test_args_default_and_non_dict(self):
        self.assertGreater(payload_of(call(self.h, "tools/call", {"name": "stats"}))["notes"], 0)
        resp = call(self.h, "tools/call", {"name": "stats", "arguments": ["x"]})
        self.assertEqual(resp["error"]["code"], -32602)

    def test_tool_value_error_maps_to_is_error(self):
        def boom(args):
            raise ValueError("bad value")
        self.h._tool_stats = boom
        resp = call(self.h, "tools/call", {"name": "stats", "arguments": {}})
        self.assertIn("参数错误", resp["result"]["content"][0]["text"])

    def test_get_card_empty_id(self):
        resp = call(self.h, "tools/call", {"name": "get_card", "arguments": {"id": "  "}})
        self.assertIn("id 必须是非空字符串", resp["result"]["content"][0]["text"])

    def test_capture_bad_json_and_project_memory(self):
        bad_json = call(self.rw, "tools/call", {"name": "capture_experience", "arguments": {"json": "{"}})
        self.assertIn("json 不是合法 JSON", bad_json["result"]["content"][0]["text"])
        bad_pm = call(self.rw, "tools/call", {"name": "capture_experience",
                                             "arguments": {"card": CARD, "project_memory": 7}})
        self.assertIn("project_memory 必须是字符串", bad_pm["result"]["content"][0]["text"])
        ok_pm = call(self.rw, "tools/call", {"name": "capture_experience",
                                            "arguments": {"card": CARD, "project_memory": "PROJECT-MEMORY.md"}})
        self.assertFalse(ok_pm["result"]["isError"])
        dict_json = call(self.rw, "tools/call", {"name": "capture_experience",
                                                "arguments": {"json": CARD}})
        self.assertFalse(dict_json["result"]["isError"])
        no_card = call(self.rw, "tools/call", {"name": "capture_experience",
                                              "arguments": {"card": "不是对象"}})
        self.assertIn("需要 card 对象", no_card["result"]["content"][0]["text"])

    def test_dispatch_non_dict_params_and_resources(self):
        self.assertEqual(mcp_server.dispatch(self.h, "x")["error"]["code"], -32600)
        self.assertEqual(call(self.h, "tools/call")["error"]["code"], -32602)
        self.assertEqual(call(self.h, "resources/list")["result"], {"resources": []})
        self.assertEqual(call(self.h, "prompts/list")["result"], {"prompts": []})

    def test_dispatch_internal_error_and_error_data(self):
        def boom():
            raise RuntimeError("kaboom")
        self.h.tools_list = boom
        self.assertEqual(call(self.h, "tools/list")["error"]["code"], -32603)

        def proto():
            raise mcp_server.MCPError(-32602, "bad", {"hint": 1})
        self.h.tools_list = proto
        self.assertEqual(call(self.h, "tools/list")["error"]["data"], {"hint": 1})

    def test_serve_skips_blank_and_handles_batch(self):
        import io
        payload = ("\n"
                   + json.dumps({"jsonrpc": "2.0", "id": 1, "method": "ping"}) + "\n"
                   + json.dumps([{"jsonrpc": "2.0", "id": 2, "method": "ping"},
                                 {"jsonrpc": "2.0", "method": "notifications/initialized"}]) + "\n")
        out = io.BytesIO()
        mcp_server.serve(self.h, io.BytesIO(payload.encode("utf-8")), out)
        parsed = [json.loads(l) for l in out.getvalue().decode("utf-8").splitlines() if l.strip()]
        self.assertEqual(parsed[0]["id"], 1)
        self.assertEqual([r["id"] for r in parsed[1]], [2])

    def test_selftest_runs_in_process(self):
        import contextlib
        import io
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            code = mcp_server._selftest()
        self.assertEqual(code, 0)
        self.assertIn("SELFTEST PASS", buf.getvalue())

    def test_selftest_on_empty_library_and_main_entry(self):
        """空库（全新安装）也必须 12/12、exit 0：自检用临时种子卡，不依赖用户数据。"""
        import contextlib
        import io
        saved_root = mcp_server.ROOT
        mcp_server.ROOT = self.tmp
        buf = io.StringIO()
        try:
            with contextlib.redirect_stdout(buf):
                self.assertEqual(mcp_server._selftest(), 0)
                self.assertEqual(mcp_server.main(["--selftest"]), 0)
        finally:
            mcp_server.ROOT = saved_root
        out = buf.getvalue()
        self.assertIn("SELFTEST PASS (12/12)", out)
        self.assertNotIn("[FAIL]", out)

    def test_selftest_fail_branch(self):
        """任一项不通过 → SELFTEST FAIL + exit 1（用假检查钉住汇总分支）。"""
        import contextlib
        import io
        saved = mcp_server._selftest_checks
        mcp_server._selftest_checks = lambda root, ok: ok("故意失败", False, "cover")
        buf = io.StringIO()
        try:
            with contextlib.redirect_stdout(buf):
                self.assertEqual(mcp_server._selftest(), 1)
        finally:
            mcp_server._selftest_checks = saved
        self.assertIn("SELFTEST FAIL (0/1)", buf.getvalue())
        self.assertIn("[FAIL] 故意失败", buf.getvalue())

    def test_selftest_uses_temp_root_and_cleans_up(self):
        """自检在临时根跑：真实根不落卡片，结束后不留 syna-selftest-* 临时目录。"""
        import contextlib
        import io
        prefix = "syna-selftest-"
        tmpdir = Path(tempfile.gettempdir())
        before = {p.name for p in tmpdir.glob(prefix + "*")}
        saved_root = mcp_server.ROOT
        mcp_server.ROOT = self.tmp
        try:
            with contextlib.redirect_stdout(io.StringIO()):
                self.assertEqual(mcp_server._selftest(), 0)
        finally:
            mcp_server.ROOT = saved_root
        after = {p.name for p in tmpdir.glob(prefix + "*")}
        self.assertEqual(after - before, set(), "自检临时目录未清理：%s" % (after - before))
        self.assertFalse((self.tmp / "notes").exists(), "自检不应在真实根写 notes")
        self.assertEqual(list(self.tmp.rglob("*.md")), [])

    def test_env_flag_and_version_entry(self):
        import contextlib
        import io
        import os
        os.environ["MB_TEST_FLAG"] = "on"
        try:
            self.assertTrue(mcp_server._env_flag("MB_TEST_FLAG"))
            self.assertFalse(mcp_server._env_flag("MB_TEST_FLAG_MISSING", False))
        finally:
            os.environ.pop("MB_TEST_FLAG", None)
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            self.assertEqual(mcp_server.main(["--version"]), 0)
        self.assertIn(mcp_server.SERVER_VERSION, buf.getvalue())

    def test_main_serves_empty_stdin(self):
        import io
        saved_root = mcp_server.ROOT
        old_in, old_out, old_err = sys.stdin, sys.stdout, sys.stderr

        class Fake:
            def __init__(self):
                self.buffer = io.BytesIO(b"")

        sys.stdin, sys.stdout, sys.stderr = Fake(), Fake(), io.StringIO()
        try:
            self.assertEqual(mcp_server.main(["--root", str(self.tmp), "--no-vector"]), 0)
        finally:
            sys.stdin, sys.stdout, sys.stderr = old_in, old_out, old_err
            mcp_server.ROOT = saved_root

    def test_main_exits_cleanly_on_broken_pipe(self):
        import io
        saved_root = mcp_server.ROOT
        old_in, old_out, old_err = sys.stdin, sys.stdout, sys.stderr

        class Broken:
            def __iter__(self):
                raise BrokenPipeError("管道已关闭")

        class Fake:
            def __init__(self, buf=None):
                self.buffer = buf if buf is not None else io.BytesIO(b"")

        sys.stdin, sys.stdout, sys.stderr = Fake(Broken()), Fake(), io.StringIO()
        try:
            self.assertEqual(mcp_server.main(["--root", str(self.tmp), "--no-vector"]), 0)
        finally:
            sys.stdin, sys.stdout, sys.stderr = old_in, old_out, old_err
            mcp_server.ROOT = saved_root

    def test_module_inserts_app_dir_when_missing(self):
        app_dir = (ROOT / "app").resolve()
        saved = list(sys.path)
        sys.path[:] = [p for p in sys.path if not p or Path(p).resolve() != app_dir]
        try:
            spec = importlib.util.spec_from_file_location(
                "mcp_server_pathprobe", ROOT / "app" / "mcp_server.py")
            mod = importlib.util.module_from_spec(spec)
            spec.loader.exec_module(mod)
            self.assertTrue(any(Path(p).resolve() == app_dir for p in sys.path if p))
        finally:
            sys.path[:] = saved


# ── QA round9 §2/§3：mcp_setup 的 project_root 白名单 + 并发原子写 ────────────
_spec_setup = importlib.util.spec_from_file_location(
    "mcp_setup_under_test", ROOT / "desktop" / "mcp_setup.py")
mcp_setup = importlib.util.module_from_spec(_spec_setup)
_spec_setup.loader.exec_module(mcp_setup)


def make_junction(link: Path, target: Path) -> bool:
    """Windows junction（不需要管理员）；失败则返回 False 让用例跳过。"""
    try:
        subprocess.run(["cmd", "/c", "mklink", "/J", str(link), str(target)],
                       capture_output=True, check=False, timeout=20)
    except (OSError, subprocess.SubprocessError):
        return False
    return link.exists()


class McpSetupPathGuardTests(unittest.TestCase):
    """6 类逃逸（相对穿越 / 绝对系统目录 / UNC / %VAR% 字面 / junction / 不存在目录）全拒。"""

    def setUp(self):
        self.root = Path(tempfile.mkdtemp(prefix="mb-mcp-guard-"))   # 在 home 内，合法
        self.outside = ROOT.parent / ("_qa9_escape_" + uuid.uuid4().hex)  # 项目根之外
        self.outside.mkdir(parents=True, exist_ok=True)

    def tearDown(self):
        shutil.rmtree(self.root, ignore_errors=True)
        shutil.rmtree(self.outside, ignore_errors=True)

    def assertDenied(self, raw):
        with self.assertRaises(mcp_setup.PathNotAllowed):
            mcp_setup.resolve_project_root(raw)
        self.assertEqual(mcp_setup.ALLOWED_ERROR, "project_root outside allowed roots")

    def test_relative_traversal_denied(self):
        self.assertDenied(r"..\..\Windows\System32")
        self.assertDenied("../../Windows/System32")

    def test_absolute_system_dir_denied(self):
        self.assertDenied(r"C:\Windows\System32")
        self.assertDenied(r"C:\Windows\Temp\mb-qa9-" + uuid.uuid4().hex)

    def test_unc_denied(self):
        self.assertDenied(r"\\127.0.0.1\share\mb")

    def test_env_var_literal_denied(self):
        self.assertDenied(r"%APPDATA%\MemoryBase\..\..\..\Windows")

    def test_junction_escape_denied_and_empty(self):
        link = self.root / "link"
        if not make_junction(link, self.outside):
            self.skipTest("本机无法创建 junction")
        self.assertDenied(str(link))
        self.assertEqual(list(self.outside.rglob(".mcp.json")), [])

    def test_missing_dir_denied_and_not_created(self):
        missing = self.root / "does-not-exist"
        self.assertDenied(str(missing))
        self.assertFalse(missing.exists())

    def test_legit_roots_allowed(self):
        self.assertEqual(mcp_setup.resolve_project_root(ROOT), ROOT.resolve())
        self.assertEqual(mcp_setup.resolve_project_root(self.root), self.root.resolve())

    def test_target_file_realpath_checked(self):
        proj = self.root / "proj"
        proj.mkdir()
        link = proj / ".cursor"
        if not make_junction(link, self.outside):
            self.skipTest("本机无法创建 junction")
        with self.assertRaises(mcp_setup.PathNotAllowed):
            mcp_setup.safe_target_path(link / "mcp.json")
        self.assertEqual(list(self.outside.rglob("mcp.json")), [])


class McpSetupStatusTests(unittest.TestCase):
    """r11: mcp_setup.status 逐来源 try/except；单来源不可读只标记 unreadable。"""

    def setUp(self):
        self.root = Path(tempfile.mkdtemp(prefix="mb-mcp-status-"))
        self.saved_patch = mcp_setup.DSH_PATCH

    def tearDown(self):
        mcp_setup.DSH_PATCH = self.saved_patch
        shutil.rmtree(str(self.root), ignore_errors=True)

    def _status(self, patch):
        mcp_setup.DSH_PATCH = Path(patch)
        return mcp_setup.status(["dsh"], self.root)

    def _one(self, result):
        self.assertTrue(result["server"]["command"])
        self.assertEqual(len(result["targets"]), 1)
        return result["targets"][0]

    def test_status_absolute_outside_root_unreadable(self):
        entry = self._one(self._status(r"C:\Windows"))
        self.assertFalse(entry["ok"])
        self.assertFalse(entry["configured"])
        self.assertEqual(entry["error"], "unreadable")

    def test_status_missing_path_missing(self):
        entry = self._one(self._status(str(self.root / "temp" / "cordis.patch.yml")))
        self.assertFalse(entry["ok"])
        self.assertEqual(entry["error"], "missing")

    def test_status_custom_yaml_tag_still_configured(self):
        # DSH 配置允许 !!js 等自定义标签；safe_load 会误报，状态只认托管标记。
        path = self.root / "cordis.patch.yml"
        path.write_text(mcp_setup.BEGIN + "\ndisabled: !!js process.platform === 'win32'\n",
                        encoding="utf-8")
        entry = self._one(self._status(str(path)))
        self.assertTrue(entry["ok"])
        self.assertTrue(entry["configured"])
        self.assertEqual(entry["error"], "")

    def test_status_normal_configured(self):
        path = self.root / "cordis.patch.yml"
        path.write_text(mcp_setup.BEGIN + "\n- id: test\n  config: {}\n", encoding="utf-8")
        entry = self._one(self._status(str(path)))
        self.assertTrue(entry["ok"])
        self.assertTrue(entry["configured"])
        self.assertEqual(entry["error"], "")

    def test_status_all_sources_four(self):
        self.assertEqual(len(mcp_setup.status([], self.root)["targets"]),
                         len(mcp_setup.ALL_TARGETS))


class McpStatusHttpTests(unittest.TestCase):
    """r11: /api/mcp/status 单来源读失败也不 500，整体始终 200。"""

    @classmethod
    def setUpClass(cls):
        spec = importlib.util.spec_from_file_location(
            "mb_server_status_under_test", ROOT / "desktop" / "server.py")
        cls.server = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(cls.server)

    def setUp(self):
        self.saved_patch = mcp_setup.DSH_PATCH
        self.saved_status = mcp_setup.status
        self.root = Path(tempfile.mkdtemp(prefix="mb-status-http-"))

        class Fake:
            code = None

            def __init__(self, mod):
                self.mod = mod
                self.body = None

            def _mcp_setup_module(self):
                return self.mod

            def _json(self, obj, code=200, close=False):
                self.code = code
                self.body = obj

        self.fake = Fake(mcp_setup)

    def tearDown(self):
        mcp_setup.DSH_PATCH = self.saved_patch
        mcp_setup.status = self.saved_status
        shutil.rmtree(str(self.root), ignore_errors=True)

    def _call(self):
        self.server.Handler._handle_mcp_status(self.fake)
        self.assertEqual(self.fake.code, 200)
        return {t["target"]: t for t in self.fake.body["targets"]}

    def test_absolute_outside_root_returns_200(self):
        mcp_setup.DSH_PATCH = Path(r"C:\Windows")
        targets = self._call()
        self.assertFalse(targets["dsh"]["ok"])
        self.assertFalse(targets["dsh"]["configured"])
        self.assertEqual(targets["dsh"]["error"], "unreadable")

    def test_missing_path_returns_200(self):
        mcp_setup.DSH_PATCH = self.root / "nope" / "cordis.patch.yml"
        targets = self._call()
        self.assertFalse(targets["dsh"]["ok"])
        self.assertEqual(targets["dsh"]["error"], "missing")

    def test_custom_yaml_tag_returns_200(self):
        path = self.root / "cordis.patch.yml"
        path.write_text(mcp_setup.BEGIN + "\ndisabled: !!js process.platform === 'win32'\n",
                        encoding="utf-8")
        mcp_setup.DSH_PATCH = path
        targets = self._call()
        self.assertTrue(targets["dsh"]["ok"])
        self.assertTrue(targets["dsh"]["configured"])

    def test_normal_returns_200_configured(self):
        path = self.root / "cordis.patch.yml"
        path.write_text(mcp_setup.BEGIN + "\n- id: test\n  config: {}\n", encoding="utf-8")
        mcp_setup.DSH_PATCH = path
        targets = self._call()
        self.assertTrue(targets["dsh"]["ok"])
        self.assertTrue(targets["dsh"]["configured"])

    def test_status_exception_returns_200_and_four_false(self):
        def boom(*a, **k):
            raise RuntimeError("boom in status")
        mcp_setup.status = boom
        targets = self._call()
        self.assertEqual(len(targets), len(mcp_setup.ALL_TARGETS))
        self.assertTrue(all(t["ok"] is False and t["configured"] is False
                            and t["error"] == "unreadable" for t in targets.values()))


class McpSetupAtomicWriteTests(unittest.TestCase):
    """10 并发写同一配置文件：全成功、只有 1 个受管段、用户段保留；备份只留 20 个。"""

    def setUp(self):
        self.root = Path(tempfile.mkdtemp(prefix="mb-mcp-conc-"))
        (self.root / ".mcp.json").write_text(
            json.dumps({"other": {"keep": True}}, ensure_ascii=False), encoding="utf-8")

    def tearDown(self):
        shutil.rmtree(self.root, ignore_errors=True)

    def _write_once(self, results, errors):
        try:
            items = mcp_setup.plan(["claude"], self.root, True)["items"]
            results.append(mcp_setup.apply(items)[0])
        except Exception as exc:  # noqa: BLE001
            errors.append(exc)

    def test_10_concurrent_writes_all_ok_single_block(self):
        results, errors = [], []
        threads = [threading.Thread(target=self._write_once, args=(results, errors))
                   for _ in range(10)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        self.assertEqual(errors, [])
        self.assertEqual(len(results), 10)
        self.assertTrue(all(r["ok"] for r in results),
                        [r for r in results if not r["ok"]])
        data = json.loads((self.root / ".mcp.json").read_text(encoding="utf-8"))
        self.assertEqual(list(data["mcpServers"]), ["memory-base"])
        self.assertEqual(data["other"], {"keep": True})

    def test_bak_files_keep_latest_20(self):
        for i in range(25):
            (self.root / (".mcp.json.bak-20260101-%06d" % i)).write_text("x", encoding="utf-8")
        mcp_setup.apply(mcp_setup.plan(["claude"], self.root, False)["items"])
        baks = sorted(p.name for p in self.root.glob(".mcp.json.bak-*"))
        self.assertLessEqual(len(baks), 20, baks)
        self.assertIn(".mcp.json.bak-20260101-000024", baks)   # 最新的保留
        self.assertNotIn(".mcp.json.bak-20260101-000000", baks)  # 最旧的清理


if __name__ == "__main__":
    unittest.main()
