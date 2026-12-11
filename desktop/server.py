#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""本地经验库 · 桌面服务（Python 同进程，stdlib only）。

职责：把 app/knowledge.py 的真引擎能力（混合检索 / 卡片 / 闸门 / 备份）
暴露成 127.0.0.1 上的 HTTP API，并托管 desktop/web 前端。
被 tray.py（托盘常驻）或一键启动脚本调用；也可直接:

    python desktop/server.py --open            # 起服务并打开 Edge 应用窗口
    python desktop/server.py --port 8787       # 指定端口

设计约束：本文件位于 desktop/（app/ 之外），不参与 audit_loop 覆盖率闸门。
"""
from __future__ import annotations

import hashlib
import ipaddress
import json
import os
import re
import secrets
import shutil
import socket
import subprocess
import sys
import tempfile
import threading
import time
import traceback
import urllib.error
import urllib.request
import zipfile
from datetime import datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import urlparse, parse_qs, unquote

os.environ.setdefault("PYTHONIOENCODING", "utf-8")
os.environ.setdefault("PYTHONUTF8", "1")

CODE_ROOT = Path(__file__).resolve().parents[1]          # 代码目录（sys.path 用，不受 MB_ROOT 影响）
ROOT = Path(os.environ.get("MB_ROOT") or CODE_ROOT).resolve()  # 数据目录（测试可隔离）
WEB = Path(__file__).resolve().parent / "web"
for p in (CODE_ROOT / "runtime" / "packages", CODE_ROOT / "app"):
    if str(p) not in sys.path:
        sys.path.insert(0, str(p))

from knowledge import KnowledgeBase, KnowledgeError, read_note, NOTE_TYPES  # noqa: E402

APP_NAME = "通感"
VERSION_FILE = Path(os.environ.get("MB_VERSION_FILE") or (Path(__file__).resolve().parent / "version.json"))
ACTIVITY_LOG = ROOT / "index" / "activity.jsonl"
GROWTH_LOG = ROOT / "index" / "growth.jsonl"
INBOX = ROOT / "imports" / "inbox"

_KB: KnowledgeBase | None = None
_KB_LOCK = threading.Lock()
_SEARCH_LOCK = threading.Lock()  # fastembed/onnx 非线程安全，检索串行
_ACT_LOCK = threading.Lock()
_WARNED_NO_WEBVIEW2 = False

# ── 安全配置 ────────────────────────────────────────────────────────────
TOKEN_FILE = ROOT / ".runtime-token"
ERROR_LOG = ROOT / "index" / "server-errors.log"
DOWNLOADS = Path(os.environ.get("MB_DOWNLOADS") or "D:/AI/downloads")
MAX_JSON_BODY = 256 * 1024        # JSON 端点请求体上限
MAX_IMPORT_BODY = 64 * 1024 * 1024  # 备份包上传上限
MAX_UPDATE_BYTES = 64 * 1024 * 1024  # 更新包下载上限
UPDATE_TIMEOUT = 30.0

# ── 实例签名（用于端口归属判定 + 更新健康检查）────────────────────────────
APP_SIGNATURE = "memorybase-desktop/1"
INSTANCE_ID = secrets.token_hex(8)
PROCESS_ID = os.getpid()
STARTED_AT = time.time()
READONLY = False            # 数据目录不可写时由 preflight 置 True
READONLY_REASON = ""
PRESERVE_ON_UPDATE = {      # 升级时绝不覆盖的路径（相对 ROOT）
    "notes", "imports", "index", "config.json", "backups", ".runtime-token",
    ".runtime-port", "logs",
}


def _lp(p) -> str:
    """Windows 长路径（>240 字符）加 \\\\?\\ 扩展前缀，规避 WinError 206。"""
    s = str(p)
    if os.name != "nt" or s.startswith("\\\\?\\"):
        return s
    s = os.path.abspath(s)
    if len(s) >= 240:
        if s.startswith("\\\\"):
            return "\\\\?\\UNC\\" + s.lstrip("\\")
        return "\\\\?\\" + s
    return s


def _mkparents(p: Path) -> None:
    Path(_lp(p)).mkdir(parents=True, exist_ok=True)


def preflight_writable() -> tuple[bool, str]:
    """探测数据目录可写性；返回 (可写, 原因)。"""
    probes = [ROOT / "index", ROOT / "notes"]
    for d in probes:
        try:
            # 已存在就不必 mkdir：只读/受限 ACL 的目录上 mkdir 与 stat 都可能 WinError 5
            if not d.exists():
                _mkparents(d)
        except OSError as e:
            return False, f"数据目录不可创建：{d}（{e}）"
    probe = ROOT / "index" / ".write-probe"
    try:
        with open(_lp(probe), "w", encoding="utf-8") as f:
            f.write("ok")
        os.remove(_lp(probe))
    except OSError as e:
        return False, f"数据目录只读或权限不足：{ROOT}（{e}）"
    return True, ""

_TOKEN = ""
_TOKEN_LOCK = threading.Lock()
_ERR_LOCK = threading.Lock()
_UPDATE_CACHE: dict | None = None
_UPDATE_LOCK = threading.Lock()
# 备份目录生命周期锁：import 创建/使用 _upload-*.zip 临时包，与 _prune_backup_archives
# 遍历删除同一 backups 目录，必须互斥——否则并发时别的线程的 prune 会把在途
# _upload-*.zip 当旧备份删掉（QA round10 #7 的 166/200 400）。RLock 便于 import 内再调 prune。
_BACKUP_LOCK = threading.RLock()


class BadRequest(Exception):
    """入参不合法：只回固定短语，绝不带异常类名/内部文本。"""


_MAX_JSON_DEPTH = 64
_ABS_WIN_RE = re.compile(r"[A-Za-z]:[\\/][^\r\n\t\"'<>|]*[\\/]([^\\/\r\n\t\"'<>|]*)")


def _check_json_depth(raw: bytes) -> None:
    """预扫描 JSON 嵌套深度：深嵌套 json.loads 会触发 RecursionError，提前拒绝为 400。"""
    depth = 0
    in_str = False
    escape = False
    for ch in raw.decode("utf-8-sig", "ignore"):
        if in_str:
            if escape:
                escape = False
            elif ch == "\\":
                escape = True
            elif ch == '"':
                in_str = False
            continue
        if ch == '"':
            in_str = True
        elif ch in "{[":
            depth += 1
            if depth > _MAX_JSON_DEPTH:
                raise BadRequest("json too deep")
        elif ch in "}]":
            if depth > 0:
                depth -= 1


def _clean_mcp_results(results: list[dict]) -> list[dict]:
    """mcp setup 失败响应：去掉 path/backup，错误文本压成不含绝对路径的形式。"""
    out = []
    for r in results:
        item = {k: v for k, v in r.items() if k not in ("path", "backup")}
        if not item.get("ok") and item.get("error"):
            item["error"] = public_error_message(str(item["error"]))
        out.append(item)
    return out


def public_error_message(msg: str) -> str:
    """对外错误只保留相对/通用描述：剥掉 ROOT/CODE_ROOT 前缀，残余盘符路径压成文件名。"""
    text = str(msg)
    for base in (ROOT, CODE_ROOT):
        b = str(base)
        for variant in (b, b.replace("\\", "/")):
            text = text.replace(variant + "\\", "").replace(variant + "/", "").replace(variant, "")
    text = _ABS_WIN_RE.sub(lambda m: m.group(1), text)
    return text


# O1：/api/precipitate 候选卡必填字段的显式校验（与 import_lessons.BASE_REQUIRED 一致）。
# 缺失、None、类型错统一回 400 "missing field: X"，不产生 inbox 文件。
_CAND_STR_FIELDS = ("id", "title", "category", "summary", "verification", "limitations", "source")
_CAND_LIST_FIELDS = ("aliases", "tags", "steps")
# 卡结构合法键：10 个必填 + 契约里允许的可选扩展键（import_lessons.markdown 会读取/归一）。
# 未知顶层字段一律拒绝，避免把任意键原样落进 inbox（QA T2-unknownextra）。
_CAND_OPTIONAL_FIELDS = ("status", "evidence", "review", "created", "updated")
_CAND_ALLOWED_KEYS = frozenset(
    ("id", "title", "category", "aliases", "tags", "summary",
     "steps", "verification", "limitations", "source") + _CAND_OPTIONAL_FIELDS)


def _validate_candidate(card: dict) -> None:
    """按 capture/import 契约校验候选卡；缺失或类型不符 → BadRequest(400)。"""
    for key in ("id", "title", "category", "aliases", "tags", "summary",
                "steps", "verification", "limitations", "source"):
        if key not in card or card[key] is None:
            raise BadRequest("missing field: " + key)
    for key in _CAND_STR_FIELDS:
        val = card[key]
        if not isinstance(val, str) or not val.strip():
            raise BadRequest("missing field: " + key)
    for key in _CAND_LIST_FIELDS:
        val = card[key]
        if not isinstance(val, list):
            raise BadRequest("missing field: " + key)
        if not all(isinstance(item, str) and item.strip() for item in val):
            raise BadRequest("missing field: " + key)
    unknown = sorted(set(card) - _CAND_ALLOWED_KEYS)
    if unknown:
        raise BadRequest("unknown field: " + unknown[0])


_TOKEN_RE = re.compile(r"\A(?:[0-9a-f]{32}|[0-9a-f]{64})\Z")


def _existing_token() -> str | None:
    """读磁盘 .runtime-token；仅当内容是 32/64 位 hex 时返回，否则 None。"""
    try:
        raw = TOKEN_FILE.read_text(encoding="utf-8").strip()
    except OSError:
        return None
    return raw if _TOKEN_RE.fullmatch(raw) else None


def _harden_token() -> None:
    """尽力收紧 .runtime-token 权限到仅当前用户（保持 0600）。"""
    try:
        os.chmod(TOKEN_FILE, 0o600)
    except OSError:
        pass
    if os.name == "nt":
        try:
            import subprocess
            subprocess.run(
                ["icacls", str(TOKEN_FILE), "/inheritance:r",
                 "/grant:r", f"{os.environ.get('USERNAME', '')}:F"],
                capture_output=True, timeout=8,
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
            )
        except Exception:
            pass


def ensure_token() -> str:
    """进程令牌：落盘到数据目录 .runtime-token，权限尽力收紧。

    O3：多实例共用同一数据根时，后启动的实例必须复用磁盘上已存在的合法令牌，
    不得覆盖轮换——否则先启动实例已打开的页面 POST 会因令牌变化被判 403。
    仅当文件缺失或内容非法时才生成新令牌。
    """
    global _TOKEN
    with _TOKEN_LOCK:
        if _TOKEN:
            return _TOKEN
        tok = _existing_token()
        if tok is None:
            tok = secrets.token_hex(16)
            try:
                TOKEN_FILE.parent.mkdir(parents=True, exist_ok=True)
                TOKEN_FILE.write_text(tok, encoding="utf-8")
                disk = _existing_token()
                if disk is not None:
                    tok = disk
            except OSError:
                pass
        _harden_token()
        _TOKEN = tok
        return _TOKEN


def current_token() -> str:
    return ensure_token()


def log_exception(where: str) -> None:
    """异常细节只进日志文件，不回给客户端。"""
    with _ERR_LOCK:
        try:
            ERROR_LOG.parent.mkdir(parents=True, exist_ok=True)
            try:
                if ERROR_LOG.stat().st_size > 1024 * 1024:
                    ERROR_LOG.unlink()
            except OSError:
                pass
            with ERROR_LOG.open("a", encoding="utf-8") as f:
                print(f"[{datetime.now().isoformat(timespec='seconds')}] {where}", file=f)
                traceback.print_exc(file=f)
        except Exception:
            pass


def _public_ip(a) -> bool:
    """只放行公网单播地址；含 IPv6 与 v4-mapped。"""
    if isinstance(a, ipaddress.IPv6Address) and a.ipv4_mapped is not None:
        a = a.ipv4_mapped
    if (a.is_private or a.is_loopback or a.is_link_local or a.is_multicast
            or a.is_reserved or a.is_unspecified):
        return False
    if isinstance(a, ipaddress.IPv6Address) and getattr(a, "is_site_local", False):
        return False
    return bool(getattr(a, "is_global", False))


def url_allowed(url: str) -> tuple[bool, str]:
    """只允许 http/https，且解析出的每个 IP 都必须是公网地址。"""
    try:
        u = urlparse(url)
    except ValueError:
        return False, "URL 无法解析"
    if u.scheme not in ("http", "https"):
        return False, "只允许 http/https"
    if not u.hostname:
        return False, "URL 缺少主机名"
    if u.username or u.password:
        return False, "URL 不允许带凭据"
    try:
        infos = socket.getaddrinfo(
            u.hostname, u.port or (443 if u.scheme == "https" else 80),
            proto=socket.IPPROTO_TCP)
    except OSError:
        return False, "域名解析失败"
    addrs = {str(i[4][0]).split("%")[0] for i in infos if i[4]}
    if not addrs:
        return False, "域名无解析结果"
    for ip in addrs:
        try:
            a = ipaddress.ip_address(ip)
        except ValueError:
            return False, "解析结果不是 IP"
        if not _public_ip(a):
            return False, "目标地址不是公网地址"
    return True, ""


class _SafeRedirect(urllib.request.HTTPRedirectHandler):
    """每一跳都重新做地址校验；不合法直接拒绝。"""

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        ok, _why = url_allowed(newurl)
        if not ok:
            return None
        return super().redirect_request(req, fp, code, msg, headers, newurl)


def kb() -> KnowledgeBase:
    global _KB
    if _KB is None:
        with _KB_LOCK:
            if _KB is None:
                _KB = KnowledgeBase(ROOT)
    return _KB


def version_info() -> dict:
    default = {"app_version": "0.2.1", "engine": "knowledge.py", "feed": ""}
    try:
        default.update(json.loads(VERSION_FILE.read_text(encoding="utf-8")))
    except Exception:
        pass
    return default


def _webview2():
    here = str(Path(__file__).resolve().parent)
    if here not in sys.path:
        sys.path.insert(0, here)
    import webview2
    return webview2


def env_info() -> dict:
    """只读环境信息：WebView2 版本 / 系统 / 架构 / 缩放倍率。"""
    import platform
    try:
        wv = _webview2().version()
    except Exception:
        wv = None
    try:
        scale = _webview2().dpi_scale()
    except Exception:
        scale = 1.0
    return {
        "webview2": wv,
        "os": f"{platform.system()} {platform.release()} ({platform.version()})",
        "arch": platform.machine(),
        "dpi_scale": scale,
    }


def _fetch_feed(url: str, timeout: float = 6.0) -> dict | None:
    """拉取远程更新清单 JSON：{version,url,sha256,notes}。失败返回 None。"""
    if not url or not url.lower().startswith(("http://", "https://")):
        return None
    ok, _why = url_allowed(url)          # 清单地址也不许指向内网/本机
    if not ok:
        return None
    try:
        req = urllib.request.Request(url, headers={"User-Agent": "MemoryBase-updater"})
        with urllib.request.urlopen(req, timeout=timeout) as r:
            data = json.loads(r.read(256 * 1024).decode("utf-8-sig"))
        return data if isinstance(data, dict) else None
    except Exception:
        return None


def _semver(s: str) -> tuple:
    parts = []
    for p in str(s).replace("-", ".").split("."):
        parts.append(int(p) if p.isdigit() else 0)
    return tuple(parts[:4]) if parts else (0,)


def _is_newer(latest: str, cur: str) -> bool:
    return _semver(latest) > _semver(cur)


def log_activity(kind: str, detail: str, extra: dict | None = None) -> None:
    rec = {"ts": datetime.now().isoformat(timespec="seconds"), "kind": kind, "detail": detail}
    if extra:
        rec.update(extra)
    with _ACT_LOCK:
        try:
            ACTIVITY_LOG.parent.mkdir(parents=True, exist_ok=True)
            with ACTIVITY_LOG.open("a", encoding="utf-8") as f:
                f.write(json.dumps(rec, ensure_ascii=False) + "\n")
        except Exception:
            pass


def read_activity(limit: int = 40) -> list[dict]:
    if not ACTIVITY_LOG.exists():
        return []
    lines = ACTIVITY_LOG.read_text(encoding="utf-8", errors="ignore").splitlines()
    out = []
    for ln in lines[-limit:]:
        try:
            out.append(json.loads(ln))
        except Exception:
            pass
    out.reverse()
    return out


def read_inbox(limit: int = 30) -> list[dict]:
    """未入库的沉淀候选（imports/inbox 下 draft 卡片），供"沉淀"视图展示。"""
    out = []
    if not INBOX.exists():
        return out
    for f in sorted(INBOX.rglob("*.json"), key=lambda p: p.stat().st_mtime, reverse=True)[:limit]:
        try:
            card = json.loads(f.read_text(encoding="utf-8"))
        except Exception:
            continue
        out.append({
            "id": card.get("id", f.stem),
            "title": card.get("title", f.stem),
            "category": card.get("category", ""),
            "status": card.get("status", "draft"),
            "summary": card.get("summary", ""),
            "staged_at": datetime.fromtimestamp(f.stat().st_mtime).isoformat(timespec="seconds"),
            "file": str(f.relative_to(ROOT)).replace("\\", "/"),
        })
    return out


def snapshot_growth(stats: dict) -> list[dict]:
    """按天记录卡片总数，形成"经验随时间增长"的曲线（真实数据，非固定）。"""
    from datetime import date
    today = date.today().isoformat()
    series: dict[str, int] = {}
    if GROWTH_LOG.exists():
        for ln in GROWTH_LOG.read_text(encoding="utf-8", errors="ignore").splitlines():
            try:
                r = json.loads(ln)
                series[str(r["date"])] = int(r["notes"])
            except Exception:
                pass
    series[today] = int(stats.get("notes", 0))
    try:
        GROWTH_LOG.parent.mkdir(parents=True, exist_ok=True)
        with GROWTH_LOG.open("w", encoding="utf-8") as fh:
            for d in sorted(series):
                fh.write(json.dumps({"date": d, "notes": series[d]}, ensure_ascii=False) + "\n")
    except Exception:
        pass
    return [{"date": d, "notes": series[d]} for d in sorted(series)]


def brief_from_note(note: dict, path: Path) -> dict:
    return {
        "id": note.get("id", path.stem),
        "title": note.get("title", path.stem),
        "category": note.get("category", ""),
        "type": note.get("type") or "fact",
        "status": note.get("status", ""),
        "updated": str(note.get("updated", "")),
        "created": str(note.get("created", "")),
        "aliases": note.get("aliases", []) or [],
        "tags": note.get("tags", []) or [],
        "summary": note.get("summary", "") or "",
        "path": str(path.relative_to(ROOT)).replace("\\", "/"),
    }


def card_brief(path: Path) -> dict:
    return brief_from_note(read_note(path), path)


def all_cards() -> list[dict]:
    k = kb()
    cards = []
    for path, note in k.collect(strict=False):
        try:
            cards.append(brief_from_note(note, path))
        except Exception:
            continue
    return cards


class Handler(BaseHTTPRequestHandler):
    server_version = "MemoryBase"      # 不暴露 Python 版本
    sys_version = ""
    protocol_version = "HTTP/1.1"

    # ---- low level ----
    def _send(self, code: int, body: bytes, ctype: str, extra: dict | None = None,
              close: bool = False):
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("X-Frame-Options", "DENY")
        self.send_header("Referrer-Policy", "no-referrer")
        if close:
            self.send_header("Connection", "close")
            self.close_connection = True
        for k, v in (extra or {}).items():
            self.send_header(k, v)
        self.end_headers()
        try:
            self.wfile.write(body)
        except Exception:
            pass

    def _json(self, obj, code=200, close=False):
        body = json.dumps(obj, ensure_ascii=False, default=str).encode("utf-8")
        self._send(code, body, "application/json; charset=utf-8", close=close)

    def _err(self, msg, code=400, close=False):
        self._json({"error": str(msg)}, code, close=close)

    def _deny(self, code: int, msg: str):
        """拒绝并断连，避免 keep-alive 下残留请求体造成错位。"""
        self._err(msg, code, close=True)

    def log_message(self, fmt, *args):  # 静音默认访问日志（避免刷屏/拖慢）
        pass

    # ---- 安全守卫：Host / Origin / Content-Type / Token ----
    def _port(self) -> int:
        try:
            return int(self.server.server_address[1])
        except Exception:
            return 0

    def _host_ok(self) -> bool:
        host = (self.headers.get("Host") or "").strip().lower()
        if not host:
            return False
        port = self._port()
        allowed = {f"127.0.0.1:{port}", f"localhost:{port}", f"[::1]:{port}"}
        if port == 80:
            allowed |= {"127.0.0.1", "localhost", "[::1]"}
        return host in allowed

    def _origin_ok(self) -> bool:
        origin = self.headers.get("Origin")
        if origin is None:
            return True  # 非浏览器客户端（curl/测试）不带 Origin
        o = origin.strip().lower().rstrip("/")
        port = self._port()
        return o in {f"http://127.0.0.1:{port}", f"http://localhost:{port}",
                     f"http://[::1]:{port}"}

    def _guard(self) -> bool:
        if not self._host_ok():
            self._deny(403, "bad host")
            return False
        if not self._origin_ok():
            self._deny(403, "cross-origin not allowed")
            return False
        return True

    def _content_length(self) -> int:
        raw = self.headers.get("Content-Length")
        if raw is None:
            return 0
        s = str(raw).strip()
        if not s.isdigit():          # abc / -5 / 1e9 一律 400
            raise BadRequest("bad content-length")
        return int(s)

    def _json_body(self, raw: bytes) -> dict:
        if not raw:
            return {}
        if len(raw) > MAX_JSON_BODY:
            raise BadRequest("payload too large")
        _check_json_depth(raw)          # 深嵌套预扫描：超限直接 400，避免 RecursionError
        try:
            d = json.loads(raw.decode("utf-8-sig"))
        except (RecursionError, ValueError, UnicodeError):
            # json.JSONDecodeError 是 ValueError 子类；UnicodeDecodeError 是 UnicodeError 子类。
            raise BadRequest("bad request")
        if not isinstance(d, dict):
            raise BadRequest("body must be a json object")
        # 孤立 UTF-16 代理项（如 \ud800）在后续 utf-8 编码时会抛 UnicodeEncodeError → 500；
        # 在这里先做一次可编码性验证，提前拒绝，保证后续 str 处理不再 500。
        try:
            json.dumps(d, ensure_ascii=False).encode("utf-8")
        except (UnicodeError, ValueError):
            raise BadRequest("bad request")
        return d

    def do_OPTIONS(self):
        try:
            if not self._host_ok():
                return self._deny(403, "bad host")
            if not self._origin_ok():
                return self._deny(403, "cross-origin not allowed")
            self.send_response(405)   # 永不 501；且不发 ACAO，跨源预检必然失败
            self.send_header("Allow", "GET, POST")
            self.send_header("Content-Length", "0")
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
        except (BrokenPipeError, ConnectionResetError):
            pass
        except Exception:
            log_exception("OPTIONS " + str(getattr(self, "path", "")))

    # ---- routing ----
    def do_GET(self):
        path = ""
        try:
            if not self._guard():
                return
            u = urlparse(self.path)
            path = u.path
            q = {k: v[0] for k, v in parse_qs(u.query).items()}
            if path == "/" or path == "/index.html":
                return self._static("index.html")
            if path.startswith("/api/"):
                return self._api_get(path, q)
            if path.startswith("/web/"):
                return self._static(path[len("/web/"):])
            # 静态兜底（styles.css / app.js 等）
            return self._static(path.lstrip("/"))
        except BadRequest as e:
            return self._err(str(e), 400)
        except KnowledgeError as e:
            log_exception("GET " + path)                # 细节（含绝对路径）只进日志
            return self._err(public_error_message(str(e)), 400)
        except (BrokenPipeError, ConnectionResetError):
            pass
        except Exception:  # noqa: BLE001
            log_exception("GET " + path)
            return self._err("internal", 500)

    _JSON_ROUTES = {"/api/search", "/api/precipitate", "/api/export", "/api/update/check",
                    "/api/update/apply", "/api/reindex", "/api/autostart", "/api/mcp/setup",
                    "/api/inbox/delete", "/api/agent/install"}
    _IMPORT_TYPES = {"application/zip", "application/x-zip-compressed",
                     "application/octet-stream"}

    def _drain(self, n: int) -> None:
        """拒绝前把已到达的请求体读掉：Windows 上带未读数据 close 会发 RST，
        浏览器/客户端可能只看到"网络错误"而看不到我们的 403/415。"""
        if n <= 0 or n > MAX_IMPORT_BODY:
            return
        try:
            self.connection.settimeout(0.5)
            left = n
            while left > 0:
                chunk = self.rfile.read(min(left, 65536))
                if not chunk:
                    break
                left -= len(chunk)
        except (OSError, ValueError):
            pass

    def _post_guard(self, path: str) -> bool:
        """Content-Type + 进程令牌；返回 False 表示已回错误响应。"""
        ctype = (self.headers.get("Content-Type") or "").split(";")[0].strip().lower()
        if path == "/api/import":
            if ctype not in self._IMPORT_TYPES:
                self._deny(415, "unsupported media type")
                return False
        elif path in self._JSON_ROUTES:
            if ctype != "application/json":
                self._deny(415, "unsupported media type")
                return False
        tok = self.headers.get("X-MB-Token") or ""
        if not secrets.compare_digest(tok, current_token()):
            self._deny(403, "bad token")
            return False
        return True

    def do_POST(self):
        path = ""
        try:
            if not self._guard():
                return
            u = urlparse(self.path)
            path = u.path
            if path not in self._JSON_ROUTES and path != "/api/import":
                return self._err("unknown endpoint", 404)
            if READONLY and path != "/api/search":   # 搜索只读，仍要可用
                return self._err(f"只读模式：{READONLY_REASON}", 409)
            n = self._content_length()
            limit = MAX_IMPORT_BODY if path == "/api/import" else MAX_JSON_BODY
            if n > limit:
                raise BadRequest("payload too large")
            if not self._post_guard(path):
                self._drain(n)
                return
            raw = self.rfile.read(n) if n else b""
            if path == "/api/search":
                return self._handle_search(self._json_body(raw))
            if path == "/api/precipitate":
                return self._handle_precipitate(self._json_body(raw))
            if path == "/api/export":
                return self._handle_export()
            if path == "/api/import":
                return self._handle_import(raw)
            if path == "/api/update/check":
                return self._handle_update_check()
            if path == "/api/update/apply":
                return self._handle_update_apply(self._json_body(raw))
            if path == "/api/reindex":
                if READONLY:
                    return self._err(f"只读模式：{READONLY_REASON}", 409)
                with _SEARCH_LOCK:
                    try:
                        res = kb().rebuild(use_vector=True, strict=True)
                    except KnowledgeError as e:
                        log_activity("reindex", f"失败：{e}")
                        return self._err(public_error_message(str(e)), 409)
                log_activity("reindex", f"强制重建完成：{res}")
                return self._json({"ok": True, "result": res})
            if path == "/api/autostart":
                d = self._json_body(raw)
                return self._json(set_autostart(bool(d.get("enabled"))))
            if path == "/api/mcp/setup":
                return self._handle_mcp_setup(self._json_body(raw))
            if path == "/api/inbox/delete":
                return self._handle_inbox_delete(self._json_body(raw))
            if path == "/api/agent/install":
                return self._handle_agent_install()
            return self._err("unknown endpoint", 404)
        except BadRequest as e:
            return self._err(str(e), 400, close=True)   # 请求体可能没读完，直接断连
        except KnowledgeError as e:
            log_exception("POST " + path)               # 细节（含绝对路径）只进日志
            return self._err(public_error_message(str(e)), 400)
        except (BrokenPipeError, ConnectionResetError):
            pass
        except Exception:  # noqa: BLE001
            log_exception("POST " + path)
            return self._err("internal", 500)

    # ---- static ----
    _MIME = {
        ".html": "text/html; charset=utf-8",
        ".css": "text/css; charset=utf-8",
        ".js": "text/javascript; charset=utf-8",
        ".svg": "image/svg+xml",
        ".png": "image/png",
        ".woff2": "font/woff2",
        ".json": "application/json; charset=utf-8",
    }

    @staticmethod
    def _csp(nonce: str) -> str:
        return ("default-src 'self'; img-src 'self' data:; "
                "style-src 'self' 'unsafe-inline'; "
                f"script-src 'self' 'nonce-{nonce}'; connect-src 'self'; "
                "frame-ancestors 'none'; base-uri 'none'; form-action 'none'")

    @classmethod
    def _inject_token(cls, data: bytes) -> tuple[bytes, str]:
        """把进程令牌注入首页（CSP nonce 白名单内的内联脚本）。"""
        nonce = secrets.token_urlsafe(12)
        script = ('<script nonce="' + nonce + '">window.__MB_TOKEN__='
                  + json.dumps(current_token()) + ';</script>').encode("utf-8")
        idx = data.lower().find(b"</head>")
        if idx >= 0:
            return data[:idx] + script + data[idx:], nonce
        return data + script, nonce

    def _static(self, rel: str):
        rel = unquote(rel)
        try:
            target = (WEB / rel).resolve()
        except (ValueError, OSError):
            # 含 NUL 等非法路径（/web/%00）在 Windows 上抛 ValueError，按坏请求处理
            return self._err("bad path", 400)
        web_root = WEB.resolve()
        # 用 is_relative_to 做目录边界判断，避免 str.startswith 被同名前缀兄弟目录（web2/）绕过
        if not target.is_relative_to(web_root) or not target.is_file():
            return self._err("not found", 404)
        ext = target.suffix.lower()
        ctype = self._MIME.get(ext, "application/octet-stream")
        data = target.read_bytes()
        extra = None
        if ext == ".html":
            data, nonce = self._inject_token(data)
            extra = {"Content-Security-Policy": self._csp(nonce)}
        self._send(200, data, ctype, extra)

    # ---- api ----
    @staticmethod
    def _int_arg(value, name: str, default: int, lo: int, hi: int) -> int:
        if value is None or value == "":
            return default
        s = str(value).strip()
        if not s.lstrip("+").isdigit():
            raise BadRequest(name + " must be an integer")
        return max(lo, min(int(s), hi))

    def _api_get(self, path, q):
        if path == "/api/health":
            return self._json({"ok": True, "app": APP_NAME, "signature": APP_SIGNATURE,
                               "instance": INSTANCE_ID, "pid": PROCESS_ID, "port": self._port(),
                               "version": version_info(), "readonly": READONLY,
                               "readonly_reason": READONLY_REASON,
                               "uptime_s": round(time.time() - STARTED_AT, 1)})
        if path == "/api/env":
            d = env_info()
            d["signature"] = APP_SIGNATURE
            d["readonly"] = READONLY
            return self._json(d)
        if path == "/api/update/check":
            return self._handle_update_check()
        if path == "/api/autostart":
            return self._json(autostart_state())
        if path == "/api/version":
            return self._json(version_info())
        if path == "/api/mcp/status":
            return self._handle_mcp_status(q)
        if path == "/api/agent/status":
            return self._handle_agent_status()
        if path == "/api/stats" and READONLY:
            st = {"notes": 0, "vectors": 0, "pending_vectors": 0,
                  "index_notes": 0, "index_vectors": 0, "index_stale": True,
                  "model": "", "categories": {}, "root": str(ROOT),
                  "warnings": [f"只读模式：{READONLY_REASON}"], "readonly": True}
            try:
                st["notes"] = sum(1 for _ in (ROOT / "notes").rglob("*.md"))
            except OSError:
                pass
            st["app"] = version_info()
            st["growth"] = []
            try:
                st["inbox"] = len(read_inbox(999))
            except Exception:  # noqa: BLE001
                st["inbox"] = 0
            return self._json(st)
        k = kb()
        if path == "/api/stats":
            st = k.stats()
            st["app"] = version_info()
            st["growth"] = snapshot_growth(st)
            st["inbox"] = len(read_inbox(999))
            return self._json(st)
        if path == "/api/update/check":
            return self._handle_update_check()
        if path == "/api/search":
            return self._handle_search({"q": q.get("q", ""),
                                        "limit": self._int_arg(q.get("limit"), "limit", 5, 1, 20)})
        if path == "/api/cards":
            cards = all_cards()
            wanted = str(q.get("type") or "").strip().lower()
            if wanted:
                if wanted not in NOTE_TYPES:
                    return self._err("type must be one of: " + "/".join(NOTE_TYPES))
                cards = [card for card in cards if card.get("type") == wanted]
            return self._json({"cards": cards})
        if path == "/api/review/daily":
            return self._json(k.review_daily(
                limit=self._int_arg(q.get("limit"), "limit", 3, 1, 20)))
        if path == "/api/card":
            cid = q.get("id", "")
            if not cid:
                return self._err("missing id")
            try:
                p, raw = k.show(cid)
            except KnowledgeError as e:
                return self._err(public_error_message(str(e)), 404)
            meta = card_brief(p)
            meta["raw"] = raw
            return self._json(meta)
        if path == "/api/activity":
            return self._json({"activity": read_activity(
                self._int_arg(q.get("limit"), "limit", 40, 1, 500))})
        if path == "/api/inbox":
            return self._json({"inbox": read_inbox(
                self._int_arg(q.get("limit"), "limit", 30, 1, 500))})
        if path == "/api/gates":
            return self._json(self._gates())
        return self._err("unknown endpoint", 404)

    def _handle_search(self, d):
        if not isinstance(d, dict):
            raise BadRequest("body must be a json object")
        raw_q = d.get("q", "")
        if raw_q is None:
            raw_q = ""
        if not isinstance(raw_q, str):
            raise BadRequest("q must be a string")
        query = raw_q.strip()[:500]
        limit = self._int_arg(d.get("limit"), "limit", 5, 1, 20)
        if not query:
            return self._json({"q": "", "results": [], "notes": []})
        if READONLY:                     # 只读：用现有索引尽力检索，绝不建索引/写盘
            try:
                with _SEARCH_LOCK:
                    results, notes = kb().search(query, limit=limit,
                                                 use_vector=bool(d.get("use_vector", True)),
                                                 auto_index=False)
                return self._json({"q": query, "results": results, "notes": notes,
                                   "ms": 0.0, "readonly": True,
                                   "note": f"只读模式：{READONLY_REASON}"})
            except Exception:  # noqa: BLE001
                return self._json({"q": query, "results": [], "notes": [], "ms": 0.0,
                                   "readonly": True,
                                   "note": f"只读模式：{READONLY_REASON}"})
        t0 = time.perf_counter()
        with _SEARCH_LOCK:
            try:
                results, notes = kb().search(query, limit=limit,
                                             use_vector=bool(d.get("use_vector", True)),
                                             auto_index=not READONLY)
            except KnowledgeError as e:
                if not READONLY:
                    raise
                log_activity("search", query, {"hits": 0, "readonly": e.__class__.__name__})
                return self._json({"q": query, "results": [], "notes": [], "ms": 0.0,
                                   "readonly": True, "note": f"只读模式：{public_error_message(str(e))}"})
        ms = round((time.perf_counter() - t0) * 1000, 1)
        log_activity("search", query, {"hits": len(results), "ms": ms})
        return self._json({"q": query, "results": results, "notes": notes, "ms": ms})

    def _handle_precipitate(self, d):
        """沉淀：接受一个候选卡片 dict → 走 capture_lessons.stage_candidate 落 inbox（不建索引）。"""
        card = d.get("card") if isinstance(d, dict) else None
        if not isinstance(card, dict):
            return self._err("需要 {card:{...}}")
        _validate_candidate(card)
        sys.path.insert(0, str(CODE_ROOT / "app"))
        from capture_lessons import stage_candidate
        pm = d.get("project_memory")
        pm_path = None
        if pm:
            if not isinstance(pm, str):
                raise BadRequest("project_memory must be a string")
            pm_path = (ROOT / pm).resolve()
            if pm_path != ROOT and ROOT not in pm_path.parents:
                raise BadRequest("project_memory must stay inside the library")
        try:
            path = stage_candidate(card, ROOT, project_memory=pm_path)
        except ValueError as exc:
            raise BadRequest(public_error_message(str(exc)))
        log_activity("capture", card.get("title") or card.get("id", "?"),
                     {"inbox": str(path.relative_to(ROOT)).replace("\\", "/")})
        return self._json({"ok": True, "staged": str(path.relative_to(ROOT)).replace("\\", "/")})

    # ---- MCP 接入（设置页入口；只暴露接口与契约，不改 web/*）----
    def _mcp_setup_module(self):
        import importlib.util
        p = Path(__file__).resolve().parent / "mcp_setup.py"
        spec = importlib.util.spec_from_file_location("mb_mcp_setup", str(p))
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
        return mod

    def _handle_mcp_status(self, q=None):
        """四端接入状态：任何单端异常都不外抛，始终 200；绝无绝对路径/堆栈。"""
        mod = self._mcp_setup_module()
        try:
            payload = mod.status()
            if not isinstance(payload, dict):
                payload = {}
        except Exception:  # noqa: BLE001
            payload = {}
        targets = payload.get("targets")
        if not isinstance(targets, list):
            targets = []
        seen = {str(t.get("target")) for t in targets if isinstance(t, dict)}
        for name in mod.ALL_TARGETS:
            if name not in seen:
                targets.append({"target": name, "ok": False, "exists": False,
                                "configured": False, "error": "unreadable"})
        payload["targets"] = targets
        payload.setdefault("server", mod.server_spec(False))
        payload.setdefault("readonly_default", True)
        return self._json(payload)

    def _agent_setup_module(self):
        import importlib.util
        p = Path(__file__).resolve().parent / "agent_setup.py"
        spec = importlib.util.spec_from_file_location("mb_agent_setup", str(p))
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
        return mod

    def _handle_agent_status(self):
        """Agent Skill / 规则段接入状态；单端异常只影响该端。"""
        try:
            mod = self._agent_setup_module()
            payload = mod.status()
        except Exception:  # noqa: BLE001
            payload = {"targets": [], "manifest": ""}
        return self._json(payload)

    def _handle_agent_install(self):
        try:
            mod = self._agent_setup_module()
            acts = mod.install()
        except Exception:  # noqa: BLE001
            log_exception("POST /api/agent/install")
            return self._err("internal", 500)
        log_activity("agent_setup", "install skill", {"actions": len(acts)})
        return self._json({"ok": True, "actions": acts})

    def _handle_inbox_delete(self, d):
        if not isinstance(d, dict):
            raise BadRequest("body must be a json object")
        rel = d.get("file")
        if not isinstance(rel, str) or not rel.strip():
            raise BadRequest("missing field: file")
        if "\x00" in rel:
            raise BadRequest("invalid file")
        p = (ROOT / rel).resolve()
        if INBOX.resolve() not in p.parents or p.suffix.lower() != ".json":
            raise BadRequest("file must be a candidate json inside imports/inbox")
        if not p.is_file():
            return self._err("candidate not found", 404)
        try:
            p.unlink()
        except OSError as exc:
            raise BadRequest(f"delete failed: {exc.__class__.__name__}") from exc
        log_activity("inbox_delete", p.stem)
        return self._json({"ok": True, "deleted": str(p.relative_to(ROOT)).replace("\\", "/")})

    def _handle_mcp_setup(self, d):
        if not isinstance(d, dict):
            raise BadRequest("body must be a json object")
        mod = self._mcp_setup_module()
        raw_targets = d.get("targets") or "all"
        if isinstance(raw_targets, list):
            targets = [str(t) for t in raw_targets]
        else:
            s = str(raw_targets)
            targets = list(mod.ALL_TARGETS) if s in ("", "all") else \
                [t.strip() for t in s.split(",") if t.strip()]
        bad = [t for t in targets if t not in mod.ALL_TARGETS]
        if bad:
            raise BadRequest("unknown target: " + ",".join(bad))
        allow_write = bool(d.get("write"))
        try:
            project_root = (mod.resolve_project_root(d["project_root"])
                            if d.get("project_root") else mod.ROOT)
        except mod.PathNotAllowed:
            return self._err(mod.ALLOWED_ERROR, 400)
        if d.get("uninstall"):
            try:
                res = mod.uninstall(targets, project_root)
            except mod.PathNotAllowed:
                return self._err(mod.ALLOWED_ERROR, 400)
            log_activity("mcp_setup", "uninstall %s" % ",".join(targets))
            if not all(r["ok"] for r in res):
                return self._json({"ok": False, "error": "mcp setup failed",
                                   "results": _clean_mcp_results(res)}, 409)
            return self._json({"ok": True, "results": res})
        try:
            planned = mod.plan(targets, project_root, allow_write)
        except mod.PathNotAllowed:
            return self._err(mod.ALLOWED_ERROR, 400)
        if d.get("dry_run"):
            return self._json({"dry_run": True, "readonly": planned["readonly"],
                               "items": planned["items"]})
        try:
            res = mod.apply(planned["items"])
        except mod.PathNotAllowed:
            return self._err(mod.ALLOWED_ERROR, 400)
        log_activity("mcp_setup", "install %s write=%s" % (",".join(targets), allow_write))
        failed = [r for r in res if not r["ok"]]
        if failed:
            code = 500 if any(r.get("code") in ("io", "locked") for r in failed) else 409
            return self._json({"ok": False, "error": "mcp setup failed",
                               "results": _clean_mcp_results(res)}, code)
        return self._json({"ok": True, "readonly": planned["readonly"], "results": res})

    def _handle_export(self):
        """导出经验：打包 notes/ + config.json，并写与 /api/import 兼容的 manifest.json。

        真实故障（Round 6 次要项）：以前写的是大写 `MANIFEST.json` 且没有逐文件 sha256，
        `POST /api/import` 走 restore_backup 要求小写 `manifest.json` + 每个文件的 sha256，
        于是「导出包无法回灌」直接返回 400。这里改为小写 `manifest.json`，并把每个 notes
        文件相对路径 → {modified_ns, sha256} 写进 files/notes，与导入校验结构完全一致，
        导出产物即可被 /api/import 直接导入。
        """
        notes = ROOT / "notes"
        ts = datetime.now().strftime("%Y%m%d-%H%M%S")
        buf = ROOT / "backups" / f"_export-{ts}.zip"
        buf.parent.mkdir(parents=True, exist_ok=True)
        files_meta: dict[str, dict] = {}
        with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as z:
            for f in sorted(notes.rglob("*")):
                if f.is_file():
                    rel = f.relative_to(ROOT).as_posix()
                    data = f.read_bytes()
                    z.writestr(rel, data)
                    files_meta[rel] = {"modified_ns": f.stat().st_mtime_ns,
                                       "sha256": hashlib.sha256(data).hexdigest()}
            for extra in ("config.json",):
                p = ROOT / extra
                if p.exists():
                    z.writestr(extra, p.read_bytes())
            note_meta = {k: v for k, v in files_meta.items() if k.startswith("notes/")}
            z.writestr("manifest.json", json.dumps(
                {"app": APP_NAME, "version": version_info(), "exported": ts,
                 "kind": "data-export; notes only; directly importable via /api/import",
                 "note_count": len(note_meta), "files": files_meta, "notes": note_meta},
                ensure_ascii=False, indent=2))
        data = buf.read_bytes()
        buf.unlink(missing_ok=True)
        log_activity("export", f"导出经验笔记")
        self._send(200, data, "application/zip",
                   {"Content-Disposition": f'attachment; filename="memorybase-{ts}.zip"'})

    def _handle_import(self, raw: bytes):
        if not raw:
            return self._err("空请求体")
        tmpdir = ROOT / "backups"
        tmpdir.mkdir(parents=True, exist_ok=True)
        # 备份锁贯穿「落 _upload 临时包 → restore 读完 → 删临时包」全程：期间任何线程的
        # prune 都无法遍历删除本线程的在途 _upload-*.zip（QA round10 #7 根因）。
        # 唯一临时名 + fsync 原子落盘：并发导入不会互相覆盖半写。
        with _BACKUP_LOCK:
            fd, tmpname = tempfile.mkstemp(prefix="_upload-", suffix=".zip", dir=str(tmpdir))
            tmp = Path(tmpname)
            try:
                with os.fdopen(fd, "wb") as f:
                    f.write(raw)
                    f.flush()
                    os.fsync(f.fileno())
                res = kb().restore_backup(tmp, prefer_backup=False)
            finally:
                tmp.unlink(missing_ok=True)
            log_activity("import", "导入经验备份", {"ok": True})
            # 上传/恢复完成后才触发清理，且与上传共用同一把 _BACKUP_LOCK（RLock 可重入）。
            _prune_backup_archives(ROOT)
        return self._json({"ok": True, "result": res})

    def _manifest(self) -> dict:
        v = version_info()
        cur = v.get("app_version", "0.0.0")
        feed = v.get("feed", "")
        manifest = _fetch_feed(feed) if feed else None
        if manifest:
            latest = str(manifest.get("version") or cur)
            notes = manifest.get("notes", "")
            url = str(manifest.get("url") or "")
            sha = str(manifest.get("sha256") or "").lower()
            source = "feed"
        else:
            latest = str(v.get("latest_version") or cur)
            notes = v.get("release_notes", "")
            url = str(v.get("download_url") or "")
            sha = str(v.get("sha256") or "").lower()
            source = "local" if v.get("latest_version") else "none"
        return {"current": cur, "latest": latest, "feed": feed,
                "update_available": _is_newer(latest, cur), "notes": notes,
                "url": url, "sha256": sha, "source": source}

    def _cache_update(self, m: dict) -> None:
        """只有 url+sha256 齐备的待装版本才进缓存——apply 的唯一合法来源。"""
        global _UPDATE_CACHE
        if m.get("update_available") and m.get("url") and m.get("sha256"):
            with _UPDATE_LOCK:
                _UPDATE_CACHE = m

    def _pending_update(self) -> dict | None:
        global _UPDATE_CACHE
        with _UPDATE_LOCK:
            cached = _UPDATE_CACHE
        if cached is not None:
            return cached
        self._cache_update(self._manifest())
        with _UPDATE_LOCK:
            return _UPDATE_CACHE

    def _handle_update_check(self):
        m = self._manifest()
        self._cache_update(m)
        return self._json(m)

    def _handle_update_apply(self, d):
        """下载更新包到 D:\\AI\\downloads 并校验 sha256，生成一键应用脚本。不覆盖运行中的程序。"""
        want_url = str(d.get("url") or "").strip()
        if want_url:                       # 客户端自带地址先过 scheme/IP 白名单
            ok, why = url_allowed(want_url)
            if not ok:
                return self._err(f"更新地址被拒绝：{why}")
        pending = self._pending_update()
        if not pending:
            return self._err("没有待安装的更新：请先检查更新")
        ver = str(d.get("version") or "").strip()
        sha = str(d.get("sha256") or "").strip().lower()
        if ver != str(pending.get("latest")):
            return self._err("version 与待装清单不一致")
        if not sha or sha != str(pending.get("sha256") or "").lower():
            return self._err("sha256 与待装清单不一致")
        url = str(pending.get("url") or "")
        if want_url and want_url != url:
            return self._err("url 不在待装清单内")
        ok, why = url_allowed(url)         # 清单里的地址同样要过白名单
        if not ok:
            return self._err(f"更新地址被拒绝：{why}")
        dl = DOWNLOADS
        _mkparents(dl)
        safe_ver = re.sub(r"[^0-9A-Za-z._-]", "_", str(pending.get("latest") or "update"))[:40]
        dest = dl / ("memorybase-update-" + (safe_ver or "update") + ".zip")
        ok, res = _download_package(url, dest, str(pending.get("sha256") or "").lower())
        if not ok:
            log_activity("update", "下载失败：" + res)
            return self._err(res, 502)
        try:
            _validate_package(dest, str(pending.get("latest")))
        except UpdateError as e:
            dest.unlink(missing_ok=True)
            log_activity("update", "更新包无效：" + str(e))
            return self._err("更新包无效：" + str(e), 422)
        job = {"zip": str(dest), "root": str(ROOT), "version": str(pending.get("latest")),
               "sha256": str(pending.get("sha256") or "").lower(), "port": self._port(),
               "pid": PROCESS_ID, "token": ensure_token(), "probe": False}
        job_file = ROOT / "backups" / ("_apply-%d.json" % int(time.time()))
        _mkparents(job_file.parent)
        job_file.write_text(json.dumps(job, ensure_ascii=False), encoding="utf-8")
        proc = _spawn_applier(job_file)
        log_activity("update", "升级任务已启动 job=%s pid=%d" % (job_file.name, proc.pid))
        return self._json({"ok": True, "accepted": True, "version": job["version"],
                           "path": str(dest), "sha256": job["sha256"],
                           "job": job_file.name, "pid": proc.pid,
                           "log": str(ROOT / "index" / "update.log")})

    def _gates(self):
        p = ROOT / "experiments" / "audit-loop.json"
        data = {}
        if p.exists():
            try:
                data = json.loads(p.read_text(encoding="utf-8"))
            except Exception:
                data = {}
            mtime = datetime.fromtimestamp(p.stat().st_mtime).isoformat(timespec="seconds")
        else:
            mtime = None
        return {"audit": data, "updated": mtime}


# ── 受控升级引擎（applier 独立进程：停服→备份→替换→健康检查→回滚）────
class UpdateError(RuntimeError):
    pass


def _python_exe(window: bool = False) -> Path:
    name = "pythonw.exe" if window else "python.exe"
    exe = Path(sys.executable)
    if exe.with_name(name).exists():
        return exe.with_name(name)
    for base in (ROOT, CODE_ROOT):
        for d in sorted((base / "runtime" / "python").glob("cpython-*")):
            if (d / name).exists():
                return d / name
    return exe


def _is_preserved(rel: str) -> bool:
    return rel.split("/")[0] in PRESERVE_ON_UPDATE


def _pid_alive(pid: int) -> bool:
    if pid <= 0:
        return False
    import ctypes
    k = ctypes.windll.kernel32
    h = k.OpenProcess(0x1000, False, pid)
    if not h:
        return False
    code = ctypes.c_ulong()
    ok = k.GetExitCodeProcess(h, ctypes.byref(code))
    k.CloseHandle(h)
    return bool(ok) and code.value == 259


def _kill_tree(pid: int) -> None:
    if pid <= 0:
        return
    subprocess.run(["taskkill", "/F", "/T", "/PID", str(pid)], capture_output=True,
                   creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))


def _wait_port_closed(port: int, secs: float = 25.0) -> bool:
    if not port:
        return True
    end = time.time() + secs
    while time.time() < end:
        s = socket.socket()
        s.settimeout(0.25)
        try:
            if s.connect_ex(("127.0.0.1", port)) != 0:
                return True
        finally:
            s.close()
        time.sleep(0.2)
    return False


def _zip_members(zf) -> list:
    names = [i.filename.replace("\\", "/") for i in zf.infolist() if not i.is_dir()]
    strip = ""
    if names:
        tops = {n.split("/")[0] for n in names}
        if len(tops) == 1 and all("/" in n for n in names):
            top = names[0].split("/")[0]
            if top.lower() in ("memorybase", "syna", "记忆基", "通感", "dist"):
                strip = top + "/"
    out = []
    for info in zf.infolist():
        if info.is_dir():
            continue
        name = info.filename.replace("\\", "/")
        if strip:
            if not name.startswith(strip):
                continue
            name = name[len(strip):]
        parts = [p for p in name.split("/") if p not in ("", ".")]
        if not parts or ".." in parts or ":" in parts[0]:
            raise UpdateError("包含非法路径：" + info.filename)
        out.append((info, "/".join(parts)))
    return out


def _validate_package(zip_path: Path, version: str) -> list:
    """校验 zip 完整性、路径安全、包内 desktop/version.json 与清单版本一致。"""
    try:
        with zipfile.ZipFile(_lp(zip_path)) as zf:
            bad = zf.testzip()
            if bad:
                raise UpdateError("zip 已损坏：" + str(bad))
            members = _zip_members(zf)
            if not members:
                raise UpdateError("更新包为空")
            rels = {rel for _i, rel in members}
            for need in ("desktop/version.json", "desktop/server.py"):
                if need not in rels:
                    raise UpdateError("缺少 " + need)
            info = next(i for i, r in members if r == "desktop/version.json")
            meta = json.loads(zf.read(info).decode("utf-8-sig"))
            got = str(meta.get("app_version") or meta.get("version") or "")
            if version and got != version:
                raise UpdateError("包内版本 %s 与清单 %s 不一致" % (got, version))
            return members
    except zipfile.BadZipFile as e:
        raise UpdateError("不是合法 zip：%s" % e)


def _download_package(url: str, dest: Path, sha: str, retries: int = 3) -> tuple[bool, str]:
    """边下边校验，写 dest.part，成功才改名；失败/中断一律清理半截包。"""
    part = Path(str(dest) + ".part")
    last = "下载失败"
    for i in range(max(1, retries)):
        try:
            opener = urllib.request.build_opener(urllib.request.ProxyHandler({}), _SafeRedirect)
            req = urllib.request.Request(url, headers={"User-Agent": "MemoryBase-updater"})
            h = hashlib.sha256()
            total = 0
            with opener.open(req, timeout=UPDATE_TIMEOUT) as r, open(_lp(part), "wb") as f:
                cl = str(r.headers.get("Content-Length") or "")
                if cl.isdigit() and int(cl) > MAX_UPDATE_BYTES:
                    raise UpdateError("更新包过大")
                while True:
                    chunk = r.read(1 << 20)
                    if not chunk:
                        break
                    total += len(chunk)
                    if total > MAX_UPDATE_BYTES:
                        raise UpdateError("更新包过大")
                    f.write(chunk)
                    h.update(chunk)
            digest = h.hexdigest()
            if sha and digest != sha:
                part.unlink(missing_ok=True)
                return False, "sha256 校验失败，已删除下载包"
            os.replace(_lp(part), _lp(dest))
            return True, digest
        except UpdateError as e:
            part.unlink(missing_ok=True)
            return False, str(e)
        except Exception as e:  # noqa: BLE001
            part.unlink(missing_ok=True)
            last = "下载中断（第 %d/%d 次）：%s" % (i + 1, retries, e.__class__.__name__)
            if i + 1 < retries:
                time.sleep(1.0 * (i + 1))
    return False, last


def _start_and_check(root: Path, port: int, token: str, expect_version: str | None):
    """启动新版本并做带令牌健康检查（签名+版本），返回 (Popen, port)。"""
    if not port:
        port = find_port()
    logp = root / "index" / "update-server.log"
    _mkparents(logp.parent)
    logf = open(_lp(logp), "ab")
    env = dict(os.environ, MB_ROOT=str(root),
               MB_VERSION_FILE=str(Path(root) / "desktop" / "version.json"),
               PYTHONIOENCODING="utf-8")
    code = root / "desktop" / "server.py"
    if not code.exists():
        code = CODE_ROOT / "desktop" / "server.py"
    cmd = [str(_python_exe(True)), str(code), "--port", str(port)]
    proc = subprocess.Popen(cmd, env=env, cwd=str(root), stdout=logf, stderr=logf,
                            creationflags=getattr(subprocess, "DETACHED_PROCESS", 0))
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    deadline = time.time() + 60
    while time.time() < deadline:
        try:
            req = urllib.request.Request("http://127.0.0.1:%d/api/health" % port,
                                         headers={"X-MB-Token": token})
            with opener.open(req, timeout=1.0) as r:
                d = json.loads(r.read().decode("utf-8"))
            if d.get("signature") != APP_SIGNATURE:
                raise UpdateError("端口 %d 上响应的不是本应用" % port)
            got = str((d.get("version") or {}).get("app_version") or "")
            if expect_version and got != expect_version:
                raise UpdateError("健康检查版本不符：%s != %s" % (got, expect_version))
            return proc, port
        except UpdateError:
            _kill_tree(proc.pid)
            raise
        except Exception:
            if proc.poll() is not None:
                raise UpdateError("新版本启动失败（退出码 %s），详见 index/update-server.log"
                                  % proc.returncode)
            time.sleep(0.2)
    _kill_tree(proc.pid)
    raise UpdateError("健康检查超时（60s）")


def _prune_backups(root: Path, keep: int = 3) -> None:
    bdir = root / "backups"
    if not bdir.exists():
        return
    dirs = sorted([d for d in bdir.glob("update-*") if d.is_dir()], key=lambda d: d.name)
    for d in dirs[:-keep] if len(dirs) > keep else []:
        shutil.rmtree(_lp(d), ignore_errors=True)


# _upload-/_restore-/_tmp- 为导入在途临时包；_export- 为导出在途包，同样不得被清理。
_PRUNE_RESERVED_PREFIXES = ("_upload-", "_restore-", "_tmp-", "_export-")


def _warn_backup(msg: str) -> None:
    """备份清理的软失败只写日志警告，绝不影响主流程（导入/启动照常）。"""
    try:
        with _ERR_LOCK:
            ERROR_LOG.parent.mkdir(parents=True, exist_ok=True)
            with ERROR_LOG.open("a", encoding="utf-8") as f:
                f.write("%s [backup-prune] %s\n"
                        % (datetime.now().isoformat(timespec="seconds"), msg))
    except Exception:
        pass


def _prune_backup_archives(root: Path, keep: int = 20) -> None:
    """backups/ 顶层只保留最近 keep 个 .zip 备份包，超出清理最旧。

    保留策略（QA round10 #7）：
    - 文件名以 _upload- / _restore- / _tmp- 开头的在途临时包永不参与清理；
    - 只清理顶层 *.zip，README/说明/其它扩展名与子目录一律不动；
    - 删除先 os.replace 到 .trash-<pid> 再 unlink，删除失败仅记日志，不影响主流程；
    - 整个遍历+删除在 _BACKUP_LOCK 内，避免与别的线程写 _upload-*.zip 互撞。
    """
    bdir = root / "backups"
    if not bdir.exists():
        return
    with _BACKUP_LOCK:
        try:
            candidates: list[Path] = []
            for p in bdir.iterdir():
                try:
                    if not p.is_file():
                        continue
                except OSError:
                    continue
                if p.suffix.lower() != ".zip":
                    continue
                name = p.name
                if name.startswith(_PRUNE_RESERVED_PREFIXES):
                    continue
                if name.startswith(".trash-"):      # 上次删除残留，顺手清掉
                    try:
                        os.unlink(_lp(p))
                    except OSError as exc:
                        _warn_backup("清理残留失败 %s：%s" % (name, exc))
                    continue
                candidates.append(p)
            if len(candidates) <= keep:
                return
            try:
                candidates.sort(key=lambda p: p.stat().st_mtime_ns, reverse=True)
            except OSError:
                return
            pid = os.getpid()
            for old in candidates[keep:]:
                trash = bdir / (".trash-%d-%s" % (pid, old.name))
                try:
                    os.replace(_lp(old), _lp(trash))
                except OSError as exc:
                    _warn_backup("跳过清理 %s：%s" % (old.name, exc))
                    continue
                try:
                    os.unlink(_lp(trash))
                except OSError as exc:
                    _warn_backup("删除失败 %s：%s" % (trash.name, exc))
        except OSError as exc:
            _warn_backup("清理失败：%s" % exc)


def _spawn_applier(job_file: Path):
    logp = ROOT / "index" / "update.log"
    _mkparents(logp.parent)
    logf = open(_lp(logp), "ab")
    cmd = [str(_python_exe(True)), str(Path(__file__).resolve()), "--apply-update", str(job_file)]
    return subprocess.Popen(cmd, cwd=str(ROOT), stdout=logf, stderr=logf,
                            creationflags=getattr(subprocess, "DETACHED_PROCESS", 0))


def apply_update(job: dict) -> dict:
    """停服→备份→原子替换→健康检查→失败回滚→清理。job 字段见 _handle_update_apply。"""
    zip_path = Path(job["zip"])
    root = Path(job["root"])
    version = str(job.get("version") or "")
    port = int(job.get("port") or 0)
    token = str(job.get("token") or "")
    old_pid = int(job.get("pid") or 0)
    probe = bool(job.get("probe"))
    steps: list[str] = []
    logp = Path(job["root"]) / "index" / "update.log"

    def say(msg: str) -> None:
        steps.append(msg)
        try:
            _mkparents(logp.parent)
            with open(_lp(logp), "a", encoding="utf-8") as f:
                f.write("%s %s\n" % (datetime.now().isoformat(timespec="seconds"), msg))
        except OSError:
            pass

    say("开始升级到 %s：%s" % (version, zip_path.name))
    try:
        members = _validate_package(zip_path, version)
    except UpdateError as e:
        zip_path.unlink(missing_ok=True)
        say("校验失败：" + str(e))
        return {"ok": False, "error": str(e), "steps": steps}
    say("校验通过：%d 个文件" % len(members))

    ts = datetime.now().strftime("%Y%m%d-%H%M%S")
    bdir = root / "backups" / ("update-" + ts)
    stage = root / "backups" / ("_stage-" + ts)
    manifest = {"version": version, "created": ts, "files": {}}
    written: list[str] = []
    new_proc = None
    try:
        if old_pid:
            _kill_tree(old_pid)
        if not _wait_port_closed(port):
            raise UpdateError("端口 %d 仍被占用，无法安全升级" % port)
        say("旧服务已停止" if old_pid else "无需停止旧服务")

        for _info, rel in members:
            if _is_preserved(rel):
                continue
            src = root / rel
            if src.exists():
                dst = bdir / rel
                _mkparents(dst.parent)
                shutil.copy2(_lp(src), _lp(dst))
                manifest["files"][rel] = hashlib.sha256(src.read_bytes()).hexdigest()
        if manifest["files"]:
            _mkparents(bdir)
            (bdir / "manifest.json").write_text(json.dumps(manifest, ensure_ascii=False, indent=2),
                                                encoding="utf-8")
        say("已备份 %d 个文件到 backups/%s" % (len(manifest["files"]), bdir.name))

        _mkparents(stage)
        with zipfile.ZipFile(_lp(zip_path)) as zf:
            for info, rel in members:
                if _is_preserved(rel):
                    continue
                target = stage / rel
                _mkparents(target.parent)
                with zf.open(info) as s, open(_lp(target), "wb") as t:
                    shutil.copyfileobj(s, t, 1 << 20)
        for _info, rel in members:
            if _is_preserved(rel):
                continue
            dst = root / rel
            _mkparents(dst.parent)
            os.replace(_lp(stage / rel), _lp(dst))
            written.append(rel)
        say("已替换 %d 个文件" % len(written))

        vfile = root / "desktop" / "version.json"
        meta = {}
        if vfile.exists():
            try:
                meta = json.loads(vfile.read_text(encoding="utf-8-sig"))
            except Exception:  # noqa: BLE001
                meta = {}
        meta["app_version"] = version
        meta["updated_at"] = datetime.now().isoformat(timespec="seconds")
        vfile.write_text(json.dumps(meta, ensure_ascii=False, indent=2), encoding="utf-8")
        say("version.json → %s" % version)

        new_proc, real_port = _start_and_check(root, port, token, version)
        say("健康检查通过：pid=%d port=%d version=%s" % (new_proc.pid, real_port, version))
        if probe:
            _kill_tree(new_proc.pid)
            new_proc = None
        zip_path.unlink(missing_ok=True)
        say("升级完成")
        return {"ok": True, "version": version, "port": real_port, "steps": steps}
    except Exception as e:  # noqa: BLE001
        say("升级失败：%s: %s" % (e.__class__.__name__, e))
        try:
            if new_proc is not None:
                _kill_tree(new_proc.pid)
                new_proc = None
            for rel, _digest in manifest["files"].items():
                src = bdir / rel
                if src.exists():
                    dst = root / rel
                    _mkparents(dst.parent)
                    shutil.copy2(_lp(src), _lp(dst))
            for rel in written:
                if rel not in manifest["files"]:
                    (root / rel).unlink(missing_ok=True)
            say("已回滚 %d 个文件" % len(manifest["files"]))
            if not probe and port:
                try:
                    old_proc, _p = _start_and_check(root, port, token, None)
                    say("旧版本已重启：pid=%d" % old_proc.pid)
                except Exception as e2:  # noqa: BLE001
                    say("旧版本重启失败：%s" % e2)
        except Exception as e2:  # noqa: BLE001
            say("回滚异常：%s" % e2)
        return {"ok": False, "error": str(e), "rolled_back": True, "steps": steps}
    finally:
        shutil.rmtree(_lp(stage), ignore_errors=True)
        Path(str(zip_path) + ".part").unlink(missing_ok=True)
        _prune_backups(root)


def _tray_command() -> str:
    pyw = Path(sys.executable).with_name("pythonw.exe")
    exe = pyw if pyw.exists() else Path(sys.executable)
    return f'"{exe}" "{Path(__file__).resolve().parent / "tray.py"}"'


RUN_KEY = r"Software\Microsoft\Windows\CurrentVersion\Run"
RUN_NAME = "MemoryBase"


def autostart_state() -> dict:
    try:
        import winreg
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, RUN_KEY) as k:
            v, _ = winreg.QueryValueEx(k, RUN_NAME)
            return {"enabled": True, "command": v}
    except FileNotFoundError:
        return {"enabled": False, "command": ""}
    except Exception as e:  # noqa: BLE001
        return {"enabled": False, "command": "", "error": str(e)}


def set_autostart(enabled: bool) -> dict:
    import winreg
    with winreg.OpenKey(winreg.HKEY_CURRENT_USER, RUN_KEY, 0, winreg.KEY_SET_VALUE) as k:
        if enabled:
            winreg.SetValueEx(k, RUN_NAME, 0, winreg.REG_SZ, _tray_command())
        else:
            try:
                winreg.DeleteValue(k, RUN_NAME)
            except FileNotFoundError:
                pass
    return autostart_state()


def port_is_free(port: int) -> bool:
    """真正独占检测：Windows 用 SO_EXCLUSIVEADDRUSE，bind 成功才代表无人占用。"""
    s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    try:
        if os.name == "nt":
            s.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
        else:
            s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        s.bind(("127.0.0.1", port))
        return True
    except OSError:
        return False
    finally:
        s.close()


def port_owner(port: int) -> str:
    """端口归属：free / self（带本应用签名）/ foreign（他方服务）/ unknown。"""
    if port_is_free(port):
        return "free"
    try:
        opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
        with opener.open("http://127.0.0.1:%d/api/health" % port, timeout=0.6) as r:
            d = json.loads(r.read(64 * 1024).decode("utf-8"))
        return "self" if d.get("signature") == APP_SIGNATURE else "foreign"
    except Exception:  # noqa: BLE001
        return "unknown"


def find_port(preferred: int = 8787) -> int:
    for port in [preferred] + list(range(preferred + 1, preferred + 40)):
        if port_is_free(port):
            return port
    raise RuntimeError("no free port")


class _ExclusiveHTTPServer(ThreadingHTTPServer):
    """独占端口，绝不复用他方监听（allow_reuse_address 必须 False）。"""
    allow_reuse_address = False
    daemon_threads = True
    # 冷启动瞬时并发（数十条首连）默认 backlog=5 会让内核直接 RST(10054)。
    # 调大到 128 消除冷启动抖动，不影响正确性。
    request_queue_size = 128

    def server_bind(self):
        if os.name == "nt":
            try:
                self.socket.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
            except OSError:
                pass
        super().server_bind()

    def handle_error(self, request, client_address):
        """浏览器预连接/断开会触发 ConnectionReset/BrokenPipe：静默，不刷 traceback。
        其余真实异常仍交给基类打印，便于排查（不吞真实错误）。"""
        exc = sys.exc_info()[1]
        if isinstance(exc, (ConnectionResetError, BrokenPipeError, ConnectionAbortedError)):
            return
        super().handle_error(request, client_address)


def _make_server(port: int) -> ThreadingHTTPServer:
    last: OSError | None = None
    for _ in range(12):                     # 给 TIME_WAIT 一点释放时间
        try:
            return _ExclusiveHTTPServer(("127.0.0.1", port), Handler)
        except OSError as e:
            last = e
            time.sleep(0.5)
    raise last  # type: ignore[misc]


def _open_frameless(url: str):
    """用 appwindow.py 起无边框 WebView2 窗口。

    2 秒内退出返回退出码（3 = 没装 pywebview，4 = 缺 WebView2），还活着返回 None。
    """
    import subprocess
    pyw = Path(sys.executable).with_name("pythonw.exe")
    exe = pyw if pyw.exists() else Path(sys.executable)
    flags = getattr(subprocess, "DETACHED_PROCESS", 0x00000008) | getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000)
    try:
        proc = subprocess.Popen(
            [str(exe), str(Path(__file__).resolve().parent / "appwindow.py"), "--url", url, "--onscreen"],
            cwd=str(Path(__file__).resolve().parent), creationflags=flags,
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
        )
    except Exception:
        return -1
    try:
        proc.wait(timeout=2.0)
        return proc.returncode if proc.returncode is not None else -1
    except subprocess.TimeoutExpired:
        return None


def open_app_window(url: str) -> None:
    """优先无边框 WebView2 窗口；不行再退回 Edge/Chrome --app。"""
    global _WARNED_NO_WEBVIEW2
    code = _open_frameless(url)
    if code is None:
        return
    if code == 4 and not _WARNED_NO_WEBVIEW2:
        _WARNED_NO_WEBVIEW2 = True
        print(f"[{APP_NAME}] 未检测到 WebView2，已用 Edge 窗口模式；装 WebView2 可获得无边框界面", flush=True)
    import subprocess
    import shutil
    candidates = [
        shutil.which("msedge"),
        r"C:\Program Files (x86)\Microsoft\Edge\Application\msedge.exe",
        r"C:\Program Files\Microsoft\Edge\Application\msedge.exe",
        shutil.which("chrome"),
        r"C:\Program Files\Google\Chrome\Application\chrome.exe",
        r"C:\Program Files (x86)\Google\Chrome\Application\chrome.exe",
    ]
    for exe in candidates:
        if exe and Path(exe).exists():
            proc = subprocess.Popen([exe, f"--app={url}", "--window-size=1400,900", "--force-dark-mode",
                              "--user-data-dir=" + str(Path(os.environ["LOCALAPPDATA"]) / "MemoryBase" / "webview")])
            try:  # 深色一体化标题栏；失败静默，不影响启动
                _here = str(Path(__file__).resolve().parent)
                if _here not in sys.path:
                    sys.path.insert(0, _here)
                import winchrome
                winchrome.apply_dark_titlebar_async(proc)
            except Exception:
                pass
            return
    import webbrowser
    webbrowser.open(url)


def serve(port: int = 0, open_window: bool = False) -> ThreadingHTTPServer:
    global READONLY, READONLY_REASON
    ensure_token()                       # 进程令牌：生成并落盘（32 hex）
    ok, why = preflight_writable()
    if not ok:
        READONLY, READONLY_REASON = True, why
        print(f"[{APP_NAME}] 只读模式：{why}（health/stats/search 可用，reindex/写入会返回 409）",
              flush=True)
        if not (ROOT / "index" / "experience.db").exists():
            print(f"[{APP_NAME}] 注意：索引 index/experience.db 不存在，检索将为空；"
                  "给数据目录写权限后可运行 reindex。", flush=True)
    if not READONLY:
        _prune_backup_archives(ROOT)
    if port:
        owner = port_owner(port)
        if owner == "self":
            print(f"[{APP_NAME}] 端口 {port} 上已有本应用实例，不再重复启动", flush=True)
            raise SystemExit(0)
        if owner != "free":
            newp = find_port(port + 1)
            print(f"[{APP_NAME}] 端口 {port} 被其他程序占用（无本应用签名），改用 {newp}", flush=True)
            log_activity("port", f"{port} 被他方占用（{owner}），改用 {newp}")
            port = newp
    port = port or find_port()
    httpd = _make_server(port)
    httpd.daemon_threads = True
    url = f"http://127.0.0.1:{httpd.server_address[1]}/"
    print(f"[{APP_NAME}] serving {url}", flush=True)
    if open_window:
        threading.Timer(0.6, lambda: open_app_window(url)).start()
    return httpd


def main(argv=None):
    import argparse
    ap = argparse.ArgumentParser()
    ap.add_argument("--port", type=int, default=0)
    ap.add_argument("--open", action="store_true")
    ap.add_argument("--apply-update", default="", metavar="JOB_JSON")
    a = ap.parse_args(argv)
    if a.apply_update:
        job_file = Path(a.apply_update)
        job = json.loads(job_file.read_text(encoding="utf-8-sig"))
        res = apply_update(job)
        job_file.unlink(missing_ok=True)
        print(json.dumps(res, ensure_ascii=False), flush=True)
        raise SystemExit(0 if res.get("ok") else 1)
    httpd = serve(a.port, a.open)
    try:
        httpd.serve_forever()
    except KeyboardInterrupt:
        print("\nbye", flush=True)


if __name__ == "__main__":
    main()
