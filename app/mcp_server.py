#!/usr/bin/env python
"""通感 Syna · 本地 MCP Server（零依赖，stdio 传输）

把本地经验库 (app/knowledge.py) 暴露为 MCP 工具，供 Claude Code / DSH / Cursor /
Codex / 任意 MCP 客户端「查经验、沉淀经验」。不引入任何第三方依赖：JSON-RPC 2.0
逐行 (newline-delimited) 读写 stdin/stdout，日志只走 stderr，绝不污染协议流。

工具：
  search_experience(query, limit)  检索经验卡（复用 KnowledgeBase.search）
  capture_experience(card|json)    沉淀候选卡到 imports/inbox（status=draft，不建索引）
  get_card(id)                     读取单张卡的原文
  stats()                          库统计（只读，不触发重建）

权限：默认只读（search/get/stats 可用，capture 拒绝）。写入需显式 --allow-write
或环境变量 MB_MCP_ALLOW_WRITE=1，符合产品「默认只读，写入需显式」的边界。

启动（stdio）：
  python app/mcp_server.py                 # 只读
  python app/mcp_server.py --allow-write   # 允许沉淀候选卡
自检：
  python app/mcp_server.py --selftest
"""
from __future__ import annotations

import argparse
import io
import json
import os
import sys
from pathlib import Path

APP_DIR = Path(__file__).resolve().parent
if str(APP_DIR) not in sys.path:
    sys.path.insert(0, str(APP_DIR))

from knowledge import KnowledgeBase, KnowledgeError  # noqa: E402

SERVER_NAME = "memory-base"
SERVER_VERSION = "1.0.0"
PROTOCOL_VERSION = "2024-11-05"           # 客户端请求更新版本时也回退到这个稳定版
READABLE_LIMIT_MAX = 20

INSTRUCTIONS = (
    "本机「通感 Syna」本地经验库：离线、私有、带证据分级。开始非平凡任务前先调用 "
    "search_experience 检索旧经验；任务收尾若得到跨项目可复用、带证据与坐标的结论，"
    "用 capture_experience 沉淀为候选卡（只进候选池，不直接入库）。只读模式默认开启，"
    "写入需要客户端显式授权。"
)


class MCPError(Exception):
    """协议级错误（映射为 JSON-RPC error）。"""

    def __init__(self, code: int, message: str, data=None):
        super().__init__(message)
        self.code = code
        self.message = message
        self.data = data


class ToolError(Exception):
    """工具执行错误（映射为 tools/call 的 isError:true 文本，而非协议错误）。"""


# --------------------------------------------------------------------------- #
# 工具处理器
# --------------------------------------------------------------------------- #
class MCPHandler:
    def __init__(self, root: Path, readonly: bool = True, use_vector: bool = True,
                 auto_index: bool = True):
        self.root = Path(root).resolve()
        self.readonly = readonly
        self.use_vector = use_vector
        self.auto_index = auto_index
        self._kb = None

    @property
    def kb(self) -> KnowledgeBase:
        # 延迟构造：tools/list 等握手不受配置/索引状态影响
        if self._kb is None:
            self._kb = KnowledgeBase(self.root)
        return self._kb

    # -- MCP 生命周期 -------------------------------------------------------- #
    def initialize(self, params: dict) -> dict:
        requested = params.get("protocolVersion") if isinstance(params, dict) else None
        return {
            "protocolVersion": requested if isinstance(requested, str) else PROTOCOL_VERSION,
            "capabilities": {"tools": {"listChanged": False}},
            "serverInfo": {"name": SERVER_NAME, "version": SERVER_VERSION},
            "instructions": INSTRUCTIONS,
        }

    def tools_list(self) -> dict:
        return {"tools": [
            {
                "name": "search_experience",
                "description": "检索本地经验库。返回按可信度排序的经验卡：id/标题/分类/"
                               "匹配方式(关键词覆盖+语义)/分数/摘要/路径。库里没有就说没有，不硬凑。",
                "inputSchema": {
                    "type": "object",
                    "properties": {
                        "query": {"type": "string",
                                  "description": "用户原话 + 技术关键词 + 关键报错"},
                        "limit": {"type": "integer", "minimum": 1,
                                  "maximum": READABLE_LIMIT_MAX, "default": 3},
                    },
                    "required": ["query"],
                    "additionalProperties": False,
                },
            },
            {
                "name": "capture_experience",
                "description": "把一条可复用的经验沉淀为候选卡，写入 imports/inbox（强制 "
                               "status=draft，不建索引、不进全局库，等待人工复核）。只读模式下拒绝。",
                "inputSchema": {
                    "type": "object",
                    "properties": {
                        "card": {
                            "type": "object",
                            "description": "经验卡对象，必填字段：id,title,category,aliases,"
                                           "tags,summary,steps,verification,limitations,source",
                            "additionalProperties": True,
                        },
                        "json": {"type": "string",
                                 "description": "可选：card 的 JSON 字符串（与 card 二选一）"},
                        "project_memory": {"type": "string",
                                           "description": "可选：候选来源项目的 PROJECT-MEMORY.md 路径（须在库内）"},
                    },
                    "anyOf": [{"required": ["card"]}, {"required": ["json"]}],
                    "additionalProperties": False,
                },
            },
            {
                "name": "get_card",
                "description": "按 id 读取单张经验卡的完整 Markdown 原文。",
                "inputSchema": {
                    "type": "object",
                    "properties": {"id": {"type": "string", "description": "经验卡 id"}},
                    "required": ["id"],
                    "additionalProperties": False,
                },
            },
            {
                "name": "stats",
                "description": "读取经验库统计（卡片数/向量数/索引是否过期/分类分布）。只读，不触发重建。",
                "inputSchema": {"type": "object", "properties": {}, "additionalProperties": False},
            },
        ]}

    def tools_call(self, params: dict) -> dict:
        name = params.get("name")
        args = params.get("arguments")
        if args is None:
            args = {}
        if not isinstance(args, dict):
            raise MCPError(-32602, "arguments 必须是对象")
        dispatch = {
            "search_experience": self._tool_search,
            "capture_experience": self._tool_capture,
            "get_card": self._tool_get_card,
            "stats": self._tool_stats,
        }
        fn = dispatch.get(name)
        if fn is None:
            raise MCPError(-32602, "未知工具: %s" % name)
        try:
            payload = fn(args)
        except ToolError as exc:
            return _tool_result(str(exc), is_error=True)
        except KnowledgeError as exc:
            return _tool_result("经验库错误: %s" % exc, is_error=True)
        except ValueError as exc:
            return _tool_result("参数错误: %s" % exc, is_error=True)
        return _tool_result(payload, is_error=False)

    # -- 各工具实现 ---------------------------------------------------------- #
    def _tool_search(self, args: dict) -> dict:
        query = args.get("query")
        if not isinstance(query, str) or not query.strip():
            raise ToolError("query 必须是非空字符串")
        limit = args.get("limit", 3)
        if isinstance(limit, bool) or not isinstance(limit, int):
            raise ToolError("limit 必须是整数")
        limit = max(1, min(limit, READABLE_LIMIT_MAX))
        results, warnings = self.kb.search(query, limit=limit,
                                           use_vector=self.use_vector,
                                           auto_index=self.auto_index)
        return {"query": query, "count": len(results), "results": results,
                "warnings": warnings, "readonly": self.readonly}

    def _tool_get_card(self, args: dict) -> dict:
        cid = args.get("id")
        if not isinstance(cid, str) or not cid.strip():
            raise ToolError("id 必须是非空字符串")
        path, raw = self.kb.show(cid.strip())
        return {"id": cid.strip(), "path": str(path), "raw": raw}

    def _tool_stats(self, args: dict) -> dict:
        return self.kb.stats()

    def _tool_capture(self, args: dict) -> dict:
        if self.readonly:
            raise ToolError(
                "只读模式：写入未开启。请用 `python app/mcp_server.py --allow-write` 启动，"
                "或设置环境变量 MB_MCP_ALLOW_WRITE=1。")
        card = args.get("card")
        if card is None and "json" in args:
            raw = args.get("json")
            if isinstance(raw, str):
                try:
                    card = json.loads(raw)
                except json.JSONDecodeError as exc:
                    raise ToolError("json 不是合法 JSON: %s" % exc)
            elif isinstance(raw, dict):
                card = raw
        if not isinstance(card, dict):
            raise ToolError("需要 card 对象（或等价的 json 字符串）")

        pm_path = None
        pm = args.get("project_memory")
        if pm is not None:
            if not isinstance(pm, str):
                raise ToolError("project_memory 必须是字符串")
            candidate = (self.root / pm).resolve()
            if candidate != self.root and self.root not in candidate.parents:
                raise ToolError("project_memory 必须位于经验库目录内")
            pm_path = candidate

        from capture_lessons import stage_candidate  # 复用同一候选契约（draft/去敏/inbox）
        try:
            path = stage_candidate(card, self.root, project_memory=pm_path)
        except ValueError as exc:
            raise ToolError(str(exc))
        rel = path.relative_to(self.root).as_posix()
        return {"staged": rel, "status": "draft", "indexed": False,
                "note": "已进候选池 imports/inbox，未入库；需人工复核后 import-reviewed"}


def _tool_result(payload, is_error: bool) -> dict:
    if isinstance(payload, str):
        text = payload
    else:
        text = json.dumps(payload, ensure_ascii=False, indent=2, default=str)
    return {"content": [{"type": "text", "text": text}], "isError": bool(is_error)}


# --------------------------------------------------------------------------- #
# JSON-RPC 分发
# --------------------------------------------------------------------------- #
def dispatch(handler: MCPHandler, req):
    """处理单条 JSON-RPC 请求；通知返回 None（不回复）。"""
    if not isinstance(req, dict):
        return _rpc_error(None, -32600, "Invalid Request")
    mid = req.get("id")
    method = req.get("method")
    if not isinstance(method, str):
        return _rpc_error(mid, -32600, "Invalid Request: method 缺失")
    # 通知（无 id）或 notifications/* 一律不回包
    if "id" not in req or method.startswith("notifications/"):
        return None
    try:
        if method == "initialize":
            result = handler.initialize(req.get("params") or {})
        elif method == "ping":
            result = {}
        elif method == "tools/list":
            result = handler.tools_list()
        elif method == "tools/call":
            params = req.get("params")
            if not isinstance(params, dict):
                raise MCPError(-32602, "tools/call 需要 params 对象")
            result = handler.tools_call(params)
        elif method == "resources/list":
            result = {"resources": []}
        elif method == "prompts/list":
            result = {"prompts": []}
        else:
            return _rpc_error(mid, -32601, "Method not found: %s" % method)
        return {"jsonrpc": "2.0", "id": mid, "result": result}
    except MCPError as exc:
        return _rpc_error(mid, exc.code, exc.message, exc.data)
    except Exception as exc:  # noqa: BLE001 - 任何未捕获异常都不能带崩服务
        return _rpc_error(mid, -32603, "Internal error: %s" % exc)


def _rpc_error(mid, code: int, message: str, data=None) -> dict:
    err = {"code": code, "message": message}
    if data is not None:
        err["data"] = data
    return {"jsonrpc": "2.0", "id": mid, "error": err}


def _write(out, obj) -> None:
    data = (json.dumps(obj, ensure_ascii=False) + "\n").encode("utf-8")
    out.write(data)
    out.flush()


def serve(handler: MCPHandler, stdin, stdout) -> None:
    """stdio 主循环：逐行读 JSON-RPC，写回响应。stdin/stdout 为二进制流。"""
    for raw in stdin:
        line = raw.decode("utf-8", "replace").strip() if isinstance(raw, bytes) else str(raw).strip()
        if not line:
            continue
        try:
            req = json.loads(line)
        except json.JSONDecodeError:
            _write(stdout, _rpc_error(None, -32700, "Parse error"))
            continue
        if isinstance(req, list):  # JSON-RPC 批量
            responses = [dispatch(handler, item) for item in req]
            responses = [r for r in responses if r is not None]
            if responses:
                _write(stdout, responses)
            continue
        resp = dispatch(handler, req)
        if resp is not None:
            _write(stdout, resp)


# --------------------------------------------------------------------------- #
# 自检
# --------------------------------------------------------------------------- #
SELFTEST_SEED = """---
id: selftest-seed
title: "自检种子卡：经验库检索与沉淀"
category: "自检"
aliases: ["自检", "selftest"]
tags: ["selftest", "经验库", "检索", "沉淀"]
summary: "自检内置的最小经验卡，用于验证统计、检索与取卡链路，不依赖用户数据。"
status: documented
created: 2026-01-01
updated: 2026-01-01
source: "app/mcp_server.py --selftest"
---

# 现象
自检必须在空库 / 全新安装上也能全绿，不能依赖用户已有卡片。

# 可复用步骤
1. 在临时数据根的 notes/ 下写入本卡。
2. 跑统计、检索、取卡三项，确认链路可用。

# 验证
stats.notes == 1，检索命中本卡，get_card 返回原文。

# 限制与回滚
仅用于自检，进程结束即随临时目录删除。
"""


def _seed_selftest_root(root: Path) -> Path:
    """在临时数据根写 1 张最小卡（自检不读用户数据）。"""
    notes = root / "notes" / "自检"
    notes.mkdir(parents=True, exist_ok=True)
    path = notes / "selftest-seed.md"
    path.write_text(SELFTEST_SEED, encoding="utf-8")
    return path


def _selftest() -> int:
    """12 项自检：临时数据根（1 张种子卡）跑完整链路，结束清理临时目录。

    不依赖用户数据 —— 空库、全新安装、不存在的根都应 PASS 12/12、exit 0。
    """
    import shutil
    import tempfile

    checks: list[tuple[str, bool, str]] = []

    def ok(label: str, cond: bool, detail: str = "") -> None:
        checks.append((label, bool(cond), detail))

    sandbox = Path(tempfile.mkdtemp(prefix="syna-selftest-"))
    try:
        _seed_selftest_root(sandbox)
        _selftest_checks(sandbox, ok)
    finally:
        shutil.rmtree(sandbox, ignore_errors=True)

    # 汇总
    passed = sum(1 for _, c, _ in checks if c)
    width = max(len(label) for label, _, _ in checks)
    for label, cond, detail in checks:
        mark = "PASS" if cond else "FAIL"
        extra = ("  (%s)" % detail) if detail else ""
        print("[%s] %s%s" % (mark, label.ljust(width), extra))
    print("-" * 48)
    if passed == len(checks):
        print("SELFTEST PASS (%d/%d)" % (passed, len(checks)))
        return 0
    print("SELFTEST FAIL (%d/%d)" % (passed, len(checks)))
    return 1


def _selftest_checks(root: Path, ok) -> None:
    """在给定数据根上跑 11 项协议/工具检查（第 12 项是 stdio 子进程往返）。"""
    import subprocess

    readonly = MCPHandler(root, readonly=True, use_vector=False)
    writable = MCPHandler(root, readonly=False, use_vector=False)

    # 1) initialize 握手
    init = dispatch(readonly, {"jsonrpc": "2.0", "id": 1, "method": "initialize",
                               "params": {"protocolVersion": "2024-11-05", "capabilities": {}}})
    ok("initialize 返回 serverInfo", init["result"]["serverInfo"]["name"] == SERVER_NAME,
       init["result"]["serverInfo"].get("name"))
    ok("initialize 声明 tools 能力", "tools" in init["result"]["capabilities"])

    # 2) notifications 不回包
    ok("notifications/initialized 不回包",
       dispatch(readonly, {"jsonrpc": "2.0", "method": "notifications/initialized"}) is None)

    # 3) tools/list
    tl = dispatch(readonly, {"jsonrpc": "2.0", "id": 2, "method": "tools/list"})
    names = sorted(t["name"] for t in tl["result"]["tools"])
    expected = ["capture_experience", "get_card", "search_experience", "stats"]
    ok("tools/list 暴露 4 个工具", names == expected, ",".join(names))

    # 4) stats（临时数据根；只读）
    st = dispatch(readonly, {"jsonrpc": "2.0", "id": 3, "method": "tools/call",
                             "params": {"name": "stats", "arguments": {}}})
    stats_payload = json.loads(st["result"]["content"][0]["text"])
    ok("stats 返回卡片数", isinstance(stats_payload.get("notes"), int) and stats_payload["notes"] > 0,
       "notes=%s" % stats_payload.get("notes"))

    # 5) search（关闭向量，纯关键词通道也应有结果）
    se = dispatch(readonly, {"jsonrpc": "2.0", "id": 4, "method": "tools/call",
                             "params": {"name": "search_experience",
                                        "arguments": {"query": "经验库 检索 沉淀", "limit": 3}}})
    search_payload = json.loads(se["result"]["content"][0]["text"])
    ok("search_experience 返回结果", search_payload["count"] >= 1, "count=%s" % search_payload["count"])

    # 6) get_card（取第一条结果的 id；搜索没结果时退回种子卡 id，不跳过检查）
    cid = search_payload["results"][0]["id"] if search_payload["count"] >= 1 else "selftest-seed"
    gc = dispatch(readonly, {"jsonrpc": "2.0", "id": 5, "method": "tools/call",
                             "params": {"name": "get_card", "arguments": {"id": cid}}})
    gc_payload = json.loads(gc["result"]["content"][0]["text"])
    ok("get_card 返回原文", bool(gc_payload.get("raw")), "id=%s" % cid)

    # 7) 只读模式拒绝写入
    ro_capture = dispatch(readonly, {"jsonrpc": "2.0", "id": 6, "method": "tools/call",
                                     "params": {"name": "capture_experience",
                                                "arguments": {"card": {"id": "x"}}}})
    ok("只读模式拒绝 capture", ro_capture["result"]["isError"] is True)

    # 8) 可写模式落候选卡（同一临时根）
    card = {"id": "selftest-card", "title": "自检候选", "category": "测试",
            "aliases": ["自检"], "tags": ["selftest"], "summary": "自检用候选卡",
            "steps": ["第一步"], "verification": "运行 selftest", "limitations": "仅自检",
            "source": "mcp_server --selftest"}
    wr = dispatch(writable, {"jsonrpc": "2.0", "id": 7, "method": "tools/call",
                             "params": {"name": "capture_experience", "arguments": {"card": card}}})
    wr_payload = json.loads(wr["result"]["content"][0]["text"])
    staged_ok = wr["result"]["isError"] is False and (root / wr_payload["staged"]).exists()
    ok("可写模式落候选卡", staged_ok, wr_payload.get("staged", ""))

    # 9) 缺字段的候选卡应报工具错误
    bad = dispatch(writable, {"jsonrpc": "2.0", "id": 8, "method": "tools/call",
                              "params": {"name": "capture_experience",
                                         "arguments": {"card": {"id": "abc"}}}})
    ok("缺字段候选被拒", bad["result"]["isError"] is True)

    # 10) 未知方法 -> -32601
    um = dispatch(readonly, {"jsonrpc": "2.0", "id": 9, "method": "no/such"})
    ok("未知方法返回 -32601", um["error"]["code"] == -32601)

    # 11) 真实 stdio 往返（子进程）：initialize + tools/list
    try:
        proc = subprocess.run(
            [sys.executable, str(Path(__file__).resolve()), "--root", str(root),
             "--no-vector", "--allow-write"],
            input=('\n'.join([
                json.dumps({"jsonrpc": "2.0", "id": 1, "method": "initialize",
                            "params": {"protocolVersion": "2024-11-05", "capabilities": {}}}),
                json.dumps({"jsonrpc": "2.0", "method": "notifications/initialized"}),
                json.dumps({"jsonrpc": "2.0", "id": 2, "method": "tools/list"}),
            ]) + "\n").encode("utf-8"),
            stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=60)
        lines = [l for l in proc.stdout.decode("utf-8", "replace").splitlines() if l.strip()]
        parsed = [json.loads(l) for l in lines]
        ok("stdio 子进程往返", len(parsed) == 2 and parsed[0]["result"]["serverInfo"]["name"] == SERVER_NAME
           and len(parsed[1]["result"]["tools"]) == 4, "%d 行响应" % len(parsed))
    except Exception as exc:  # noqa: BLE001
        ok("stdio 子进程往返", False, str(exc))




# --------------------------------------------------------------------------- #
# 入口
# --------------------------------------------------------------------------- #
ROOT = Path(__file__).resolve().parents[1]


def _env_flag(name: str, default: bool = False) -> bool:
    val = os.environ.get(name)
    if val is None:
        return default
    return val.strip().lower() in {"1", "true", "yes", "on"}


def main(argv=None) -> int:
    global ROOT
    parser = argparse.ArgumentParser(description="通感 Syna 本地 MCP Server（stdio，零依赖）")
    parser.add_argument("--root", type=Path, default=ROOT, help="经验库根目录")
    parser.add_argument("--allow-write", action="store_true",
                        help="允许 capture_experience 沉淀候选卡（默认只读）")
    parser.add_argument("--no-vector", action="store_true", help="只用关键词检索，不加载向量模型")
    parser.add_argument("--no-auto-index", action="store_true", help="检索时不自动补建索引")
    parser.add_argument("--selftest", action="store_true", help="运行内置自检并退出")
    parser.add_argument("--version", action="store_true", help="打印版本并退出")
    args = parser.parse_args(argv)

    if args.version:
        print("%s %s (protocol %s)" % (SERVER_NAME, SERVER_VERSION, PROTOCOL_VERSION))
        return 0

    ROOT = args.root.resolve()

    if args.selftest:
        return _selftest()

    readonly = not (args.allow_write or _env_flag("MB_MCP_ALLOW_WRITE"))
    use_vector = not (args.no_vector or _env_flag("MB_MCP_NO_VECTOR"))
    handler = MCPHandler(ROOT, readonly=readonly, use_vector=use_vector,
                         auto_index=not args.no_auto_index)

    stdin = sys.stdin.buffer if hasattr(sys.stdin, "buffer") else sys.stdin
    stdout = sys.stdout.buffer if hasattr(sys.stdout, "buffer") else sys.stdout
    sys.stderr.write("[memory-base MCP] 启动 root=%s readonly=%s use_vector=%s\n"
                     % (ROOT, readonly, use_vector))
    sys.stderr.flush()
    try:
        serve(handler, stdin, stdout)
    except (BrokenPipeError, KeyboardInterrupt, ConnectionResetError):
        return 0
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
