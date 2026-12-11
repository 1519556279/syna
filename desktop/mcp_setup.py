#!/usr/bin/env python
"""通感 Syna · 一键接入 MCP 客户端（Claude Code / DSH / Cursor / 通用 JSON）

为 4 类客户端写入 MCP 服务配置，指向本项目的 app/mcp_server.py（stdio）。
- 幂等：重复运行只更新「memory-base」这一条，保留客户端已有其它 MCP 服务。
- 安全：写前自动备份（<file>.bak-<时间戳>）；--dry-run 只预览不落盘。
- 只读默认：默认生成只读配置；--write 才会给服务加 --allow-write。

用法：
  python desktop/mcp_setup.py --dry-run                 # 预览全部目标
  python desktop/mcp_setup.py --install                 # 写入全部目标（只读）
  python desktop/mcp_setup.py --install --write         # 写入并允许沉淀经验
  python desktop/mcp_setup.py --install --targets claude,cursor --project-root D:\\myproj
  python desktop/mcp_setup.py --status --json           # 机器可读状态

也可作为库被桌面「设置」页后端调用：plan()/apply() 均返回 JSON-able dict。
"""
from __future__ import annotations

import argparse
import json
import os
import shutil
import stat
import sys
import tempfile
import threading
import time
from datetime import datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent          # 项目 knowledge 根
HOME = Path(os.environ.get("USERPROFILE", str(Path.home())))
APPDATA = Path(os.environ.get("APPDATA", str(HOME / "AppData" / "Roaming")))
SERVER_NAME = "memory-base"
DSH_PATCH = Path(os.environ.get("DSH_PATCH", str(HOME / ".dsh" / "profiles" / "desktop" / "cordis.patch.yml")))
GENERIC_OUT = APPDATA / "MemoryBase" / "mcp.generic.json"
BEGIN = "# >>> memory-base-mcp (managed by 记忆基 mcp_setup.py; 勿手改段内) >>>"
END = "# <<< memory-base-mcp <<<"


def _yaml_module():
    """按需加载 PyYAML；无依赖时返回 None，不阻塞主流程。"""
    try:
        import yaml
        return yaml
    except ImportError:
        pass
    bundle = ROOT / "runtime" / "packages"
    if bundle.is_dir():
        sys.path.insert(0, str(bundle))
    try:
        import yaml
        return yaml
    except ImportError:
        return None


def python_exe() -> str:
    """优先用随包的便携 Python（带 filelock 等依赖），否则回退当前解释器。"""
    for cand in sorted((ROOT / "runtime" / "python").glob("*/python.exe")):
        return str(cand)
    return sys.executable


def server_spec(allow_write: bool = False) -> dict:
    script = str((ROOT / "app" / "mcp_server.py").resolve())
    args = [script]
    if allow_write:
        args.append("--allow-write")
    return {
        "command": python_exe(),
        "args": args,
        "env": {"PYTHONUTF8": "1", "PYTHONIOENCODING": "utf-8"},
    }


def _ts() -> str:
    return datetime.now().strftime("%Y%m%d-%H%M%S")


# ── 路径白名单：project_root 与目标配置文件都必须落在允许根内 ───────────────
ALLOWED_ERROR = "project_root outside allowed roots"
_REPARSE_POINT = getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0x400)
_WRITE_LOCKS: dict[str, threading.Lock] = {}
_WRITE_LOCKS_GUARD = threading.Lock()


class PathNotAllowed(ValueError):
    """路径越出允许根（用户主目录 / 项目根 / MB_PROJECT_ROOTS）。"""


def _allowed_roots() -> list[Path]:
    roots = [Path(os.path.realpath(HOME)), Path(os.path.realpath(ROOT))]
    for part in os.environ.get("MB_PROJECT_ROOTS", "").split(os.pathsep):
        part = part.strip()
        if part:
            roots.append(Path(os.path.realpath(part)))
    return roots


def _within(path: Path, roots: list[Path]) -> bool:
    return any(path == r or r in path.parents for r in roots)


def _is_reparse(path: Path) -> bool:
    """符号链接或 Windows junction / 其它 reparse point。"""
    try:
        st = os.lstat(str(path))
    except OSError:
        return False
    return stat.S_ISLNK(st.st_mode) or bool(
        getattr(st, "st_file_attributes", 0) & _REPARSE_POINT)


def _reject_reparse_chain(path: Path) -> None:
    """允许根以下的任何一级都不许是链接/junction；到允许根即停（家目录重定向不算逃逸）。"""
    roots = _allowed_roots()
    cur = path
    while True:
        if cur in roots or Path(os.path.realpath(cur)) in roots:
            return
        if _is_reparse(cur):
            raise PathNotAllowed(ALLOWED_ERROR)
        parent = cur.parent
        if parent == cur:
            return
        cur = parent


def _raw_unsafe(text: str) -> bool:
    if text.startswith(("\\\\", "//")):      # UNC / \\?\ 扩展路径
        return True
    if "%" in text:                          # 未展开的环境变量字面量
        return True
    return any(part == ".." for part in text.replace("\\", "/").split("/"))


def resolve_project_root(raw) -> Path:
    """project_root 只允许「已存在目录」，且 realpath 后位于允许根内。"""
    text = str(raw).strip()
    if not text or _raw_unsafe(text):
        raise PathNotAllowed(ALLOWED_ERROR)
    raw_path = Path(text)
    if not raw_path.is_absolute():
        raw_path = Path.cwd() / raw_path
    try:
        real = Path(os.path.realpath(raw_path))
    except (OSError, ValueError):
        raise PathNotAllowed(ALLOWED_ERROR)
    if not real.is_dir() or not _within(real, _allowed_roots()):
        raise PathNotAllowed(ALLOWED_ERROR)
    _reject_reparse_chain(raw_path)          # junction / 符号链接穿透一律拒绝
    return real


def safe_target_path(path: Path) -> Path:
    """目标配置文件本身也校验：父目录在允许根内，文件不是链接/junction。"""
    try:
        parent = Path(os.path.realpath(path.parent))
    except (OSError, ValueError):
        raise PathNotAllowed(ALLOWED_ERROR)
    if not _within(parent, _allowed_roots()) or _is_reparse(path):
        raise PathNotAllowed(ALLOWED_ERROR)
    _reject_reparse_chain(path.parent)
    return parent / path.name


def _write_lock(path: Path) -> threading.Lock:
    key = os.path.normcase(str(path))
    with _WRITE_LOCKS_GUARD:
        return _WRITE_LOCKS.setdefault(key, threading.Lock())


def _prune_baks(path: Path, keep: int = 20) -> None:
    """同一目标文件的 .bak-* 只留最近 keep 个（文件名带时间戳，字典序即时间序）。"""
    try:
        baks = sorted(path.parent.glob(path.name + ".bak-*"), key=lambda p: p.name)
    except OSError:
        return
    for old in (baks[:-keep] if len(baks) > keep else []):
        try:
            old.unlink()
        except OSError:
            pass


def _atomic_write(path: Path, text: str, retries: int = 6) -> str | None:
    """进程内按文件互斥 + 临时文件 + os.replace 原子替换 + 冲突重试。"""
    path.parent.mkdir(parents=True, exist_ok=True)
    with _write_lock(path):
        backup = _backup(path)
        fd, tmpname = tempfile.mkstemp(prefix="." + path.name + ".", suffix=".tmp",
                                       dir=str(path.parent))
        tmp: Path | None = Path(tmpname)
        try:
            with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as f:
                f.write(text)
                f.flush()
                os.fsync(f.fileno())
            for attempt in range(retries):
                try:
                    os.replace(tmp, path)
                    tmp = None
                    break
                except PermissionError:
                    if attempt == retries - 1:
                        raise
                    time.sleep(0.05 * (attempt + 1))
        finally:
            if tmp is not None:
                try:
                    tmp.unlink()
                except OSError:
                    pass
        _prune_baks(path)
        return backup


def _backup(path: Path) -> str | None:
    if path.exists():
        bak = path.with_name(path.name + ".bak-" + _ts())
        shutil.copy2(path, bak)
        return str(bak)
    return None


def _merge_mcp_json(path: Path, spec: dict) -> str:
    """读取已有 mcpServers，覆盖 memory-base 一条，返回新 JSON 文本。"""
    data = {}
    if path.exists():
        text = path.read_text(encoding="utf-8").strip()
        if text:
            try:
                data = json.loads(text)
            except json.JSONDecodeError as exc:
                raise ValueError(f"现有文件不是合法 JSON，已中止以免覆盖: {path}: {exc}")
        if not isinstance(data, dict):
            raise ValueError(f"现有文件顶层不是对象，已中止: {path}")
    servers = data.get("mcpServers")
    if not isinstance(servers, dict):
        servers = {}
        data = dict(data)
        data["mcpServers"] = servers
    entry = {"type": "stdio", **spec}
    servers[SERVER_NAME] = entry
    return json.dumps(data, ensure_ascii=False, indent=2) + "\n"


def _dsh_block(spec: dict) -> str:
    def q(p: str) -> str:
        return "'" + p.replace("'", "''") + "'"

    env = ", ".join('%s: "%s"' % (k, v) for k, v in spec["env"].items())
    args = ", ".join(q(a) for a in spec["args"])
    lines = [
        BEGIN,
        "# 由 mcp_setup.py 生成；如需删除请用 --uninstall 或删除本标记段。",
        "- insert:",
        "    - id: memory-base-mcp",
        "      name: '@deepseek-ai/dsh-mcp-client'",
        "      config:",
        "        serverName: memory_base",
        "        transport: stdio",
        "        command: %s" % q(spec["command"]),
        "        args: [%s]" % args,
        "        failOnStartupError: false",
        "        env: { %s }" % env,
        END,
    ]
    return "\n".join(lines) + "\n"


def _merge_dsh_text(existing: str, spec: dict) -> str:
    block = _dsh_block(spec)
    if BEGIN in existing and END in existing:
        pre = existing.split(BEGIN)[0]
        post = existing.split(END, 1)[1]
        return pre + block + post.lstrip("\n")
    base = existing.rstrip("\n")
    sep = "\n\n" if base else ""
    return base + sep + block


def target_paths(project_root: Path) -> dict[str, Path]:
    root = resolve_project_root(project_root)
    paths = {
        "claude": root / ".mcp.json",
        "cursor": root / ".cursor" / "mcp.json",
        "dsh": DSH_PATCH,
        "generic": GENERIC_OUT,
    }
    return {name: safe_target_path(p) for name, p in paths.items()}


def _target_path(name: str, project_root: Path) -> Path:
    """逐目标解析路径：单个越界不影响其它目标。"""
    if name == "dsh":
        return safe_target_path(DSH_PATCH)
    root = resolve_project_root(project_root)
    if name == "claude":
        raw = root / ".mcp.json"
    elif name == "cursor":
        raw = root / ".cursor" / "mcp.json"
    elif name == "generic":
        raw = GENERIC_OUT
    else:
        raise ValueError("unknown target: %s" % name)
    return safe_target_path(raw)


def _app_present(name: str) -> bool:
    """客户端应用本身是否存在；避免把「我们写过的配置文件」当成已安装。"""
    home = Path(os.environ.get("USERPROFILE", str(Path.home())))
    appdata = Path(os.environ.get("APPDATA", str(home / "AppData" / "Roaming")))
    local = Path(os.environ.get("LOCALAPPDATA", str(home / "AppData" / "Local")))
    if name == "claude":
        return (shutil.which("claude") is not None or (home / ".claude.json").exists()
                or (appdata / "Claude").exists())
    if name == "cursor":
        return (shutil.which("cursor") is not None
                or (local / "Programs" / "cursor" / "Cursor.exe").exists()
                or (home / ".cursor" / "cli-config.json").exists())
    if name == "dsh":
        return (home / ".dsh" / "profiles").exists() or shutil.which("dsh") is not None
    if name == "generic":
        return True
    return False


def _status_one(name: str, project_root: Path) -> dict:
    """探测单个来源；任何异常只落到该来源，绝不外抛。错误体不带路径/堆栈。"""
    entry = {"target": name, "ok": False, "exists": False, "configured": False,
             "app_present": _app_present(name), "error": "unreadable"}
    try:
        path = _target_path(name, project_root)
        entry["path"] = str(path)
        entry["exists"] = path.exists()
        entry["app_present"] = _app_present(name)
        if not path.exists():
            entry["error"] = "missing"
            return entry
        text = path.read_text(encoding="utf-8", errors="replace")
        if name == "dsh":
            # DSH 配置允许 !!js 等自定义标签，safe_load 会误报；只认托管标记。
            configured = BEGIN in text
        else:
            configured = SERVER_NAME in text
        entry["ok"] = True
        entry["configured"] = bool(configured)
        entry["error"] = ""
    except Exception:  # noqa: BLE001
        entry["ok"] = False
        entry["configured"] = False
        entry["error"] = "unreadable"
    return entry


def status(targets: list[str] | None = None, project_root: Path | None = None) -> dict:
    """四端状态总览（读失败只标记单端，整体不抛）。"""
    project_root = project_root or ROOT
    chosen = [t for t in (targets or []) if t in ALL_TARGETS] or list(ALL_TARGETS)
    return {"server": server_spec(False), "readonly_default": True,
            "targets": [_status_one(name, project_root) for name in chosen]}


def plan(targets: list[str], project_root: Path, allow_write: bool) -> dict:
    spec = server_spec(allow_write)
    paths = target_paths(project_root)
    items = []
    for name in targets:
        path = paths[name]
        try:
            if name == "dsh":
                existing = path.read_text(encoding="utf-8") if path.exists() else ""
                new = _merge_dsh_text(existing, spec)
            else:
                new = _merge_mcp_json(path, spec)
            action = "update" if path.exists() else "create"
            items.append({"target": name, "path": str(path), "action": action,
                          "ok": True, "content": new})
        except Exception as exc:  # noqa: BLE001
            items.append({"target": name, "path": str(path), "action": "error",
                          "ok": False, "error": str(exc)})
    return {"server": spec, "readonly": not allow_write, "items": items}


def apply(items: list[dict]) -> list[dict]:
    results = []
    for item in items:
        if not item["ok"]:
            results.append({"target": item["target"], "ok": False,
                            "code": "plan", "error": item.get("error", "plan error")})
            continue
        path = Path(item["path"])
        try:
            backup = _atomic_write(path, item["content"])
            results.append({"target": item["target"], "path": str(path), "ok": True,
                            "action": item["action"], "backup": backup})
        except PathNotAllowed:
            raise
        except PermissionError as exc:
            results.append({"target": item["target"], "ok": False,
                            "code": "locked", "error": str(exc)})
        except OSError as exc:
            results.append({"target": item["target"], "ok": False,
                            "code": "io", "error": str(exc)})
        except Exception as exc:  # noqa: BLE001
            results.append({"target": item["target"], "ok": False,
                            "code": "unknown", "error": str(exc)})
    return results


def uninstall(targets: list[str], project_root: Path) -> list[dict]:
    paths = target_paths(project_root)
    out = []
    for name in targets:
        path = paths[name]
        try:
            if not path.exists():
                out.append({"target": name, "path": str(path), "ok": True, "action": "absent"})
                continue
            if name == "dsh":
                text = path.read_text(encoding="utf-8")
                if BEGIN in text and END in text:
                    pre = text.split(BEGIN)[0]
                    post = text.split(END, 1)[1].lstrip("\n")
                    backup = _atomic_write(path, pre.rstrip("\n") + ("\n" + post if post else "\n"))
                    out.append({"target": name, "path": str(path), "ok": True,
                                "action": "removed", "backup": backup})
                else:
                    out.append({"target": name, "path": str(path), "ok": True, "action": "no-block"})
            else:
                data = json.loads(path.read_text(encoding="utf-8") or "{}")
                servers = data.get("mcpServers") if isinstance(data, dict) else None
                if isinstance(servers, dict) and SERVER_NAME in servers:
                    del servers[SERVER_NAME]
                    backup = _atomic_write(path, json.dumps(data, ensure_ascii=False, indent=2) + "\n")
                    out.append({"target": name, "path": str(path), "ok": True,
                                "action": "removed", "backup": backup})
                else:
                    out.append({"target": name, "path": str(path), "ok": True, "action": "no-entry"})
        except Exception as exc:  # noqa: BLE001
            out.append({"target": name, "ok": False, "code": "uninstall", "error": str(exc)})
    return out


ALL_TARGETS = ["claude", "dsh", "cursor", "generic"]


def _parse_targets(value: str) -> list[str]:
    if not value or value == "all":
        return ALL_TARGETS
    chosen = [t.strip() for t in value.split(",") if t.strip()]
    bad = [t for t in chosen if t not in ALL_TARGETS]
    if bad:
        raise SystemExit("未知目标: %s（可选 %s）" % (",".join(bad), ",".join(ALL_TARGETS)))
    return chosen


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description="通感 Syna MCP 一键接入")
    parser.add_argument("action", nargs="?", default="status",
                        choices=["status", "plan", "install", "uninstall"])
    parser.add_argument("--install", dest="do_install", action="store_true", help="等同 action=install")
    parser.add_argument("--dry-run", action="store_true", help="只预览，不写盘")
    parser.add_argument("--write", action="store_true", help="允许 capture 沉淀（加 --allow-write）")
    parser.add_argument("--targets", default="all", help="claude,dsh,cursor,generic 或 all")
    parser.add_argument("--project-root", type=Path, default=ROOT,
                        help="写入 .mcp.json / .cursor 的项目根（默认本项目）")
    parser.add_argument("--json", action="store_true", help="输出机器可读 JSON")
    args = parser.parse_args(argv)

    targets = _parse_targets(args.targets)
    try:
        project_root = resolve_project_root(args.project_root)
    except PathNotAllowed as exc:
        print("错误: %s（%s）" % (exc, args.project_root))
        return 2
    action = "install" if args.do_install else args.action

    if action == "status":
        result = status(targets, project_root)
        if args.json:
            print(json.dumps(result, ensure_ascii=False, indent=2))
        else:
            print("便携 Python: %s" % result["server"]["command"])
            for t in result["targets"]:
                detail = "" if t["ok"] else "  (%s)" % t["error"]
                print("  [%s] %s%s" % ("已装" if t["configured"] else "未装", t["target"], detail))
        return 0

    if action == "uninstall":
        results = uninstall(targets, project_root)
        print(json.dumps({"results": results}, ensure_ascii=False, indent=2))
        return 0 if all(r["ok"] for r in results) else 1

    planned = plan(targets, project_root, args.write)
    if action == "plan" or args.dry_run:
        if args.json:
            print(json.dumps(planned, ensure_ascii=False, indent=2))
        else:
            print("== DRY RUN（未写盘）== 只读=%s" % planned["readonly"])
            for it in planned["items"]:
                print("\n[%s] %s -> %s (%s)" % ("OK" if it["ok"] else "ERR", it["target"],
                                                it["path"], it["action"]))
                if it["ok"]:
                    print("---\n%s" % it["content"].rstrip())
                else:
                    print("  error: %s" % it["error"])
        return 0 if all(i["ok"] for i in planned["items"]) else 1

    results = apply(planned["items"])
    if args.json:
        print(json.dumps({"server": planned["server"], "readonly": planned["readonly"],
                          "results": results}, ensure_ascii=False, indent=2))
    else:
        print("== 已写入（只读=%s）==" % planned["readonly"])
        for r in results:
            mark = "OK" if r["ok"] else "ERR"
            extra = ("  备份: %s" % r["backup"]) if r.get("backup") else ""
            detail = "" if r["ok"] else ("  错误: %s" % r.get("error"))
            print("  [%s] %s -> %s%s%s" % (mark, r["target"], r["path"], extra, detail))
        print("\n提示：Claude Code / Cursor 重启后生效；DSH 需重启或重载配置。")
    return 0 if all(r["ok"] for r in results) else 1


if __name__ == "__main__":
    raise SystemExit(main())
