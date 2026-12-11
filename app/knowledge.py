from __future__ import annotations

import argparse
import hashlib
import inspect
import json
import math
import os
import re
import shutil
import sqlite3
import sys
import tempfile
import threading
import time
import uuid
import zipfile
import zlib
from datetime import date, datetime
from pathlib import Path, PurePosixPath

ROOT = Path(__file__).resolve().parents[1]
PACKAGES = ROOT / "runtime" / "packages"
if PACKAGES.is_dir() and str(PACKAGES) not in sys.path:
    sys.path.insert(0, str(PACKAGES))

from filelock import FileLock, Timeout as FileLockTimeout
# scoring.py 与 knowledge.py 同目录：脚本方式运行和 importlib 按路径加载都不带包名，
# 所以先把 app 目录塞进 sys.path，再按顶层模块导入。
APP_DIR = Path(__file__).resolve().parent
if str(APP_DIR) not in sys.path:
    sys.path.insert(0, str(APP_DIR))
import scoring
import logging
logging.getLogger("filelock").setLevel(logging.ERROR)

BEGIN = "<!-- AI-KNOWLEDGE:BEGIN -->"
END = "<!-- AI-KNOWLEDGE:END -->"
EMBEDDING_VERSION = "4"
# 性能修复 P2：重建时一次 embed 全部 chunk 会让 onnxruntime 峰值冲到 ~2.2GB（1000 卡实测）。
# 按 chunk 分批（默认 64）embed、逐批写临时库，把峰值压到单批大小；可用 config.json 的
# embedding_batch_size（或同名大写环境变量 EMBEDDING_BATCH_SIZE）覆盖。
EMBEDDING_BATCH_SIZE = 64
# 检索门槛的唯一真源：config.json 必须与这些默认值一致，由 test_config_contract 锁定。
# 三个门槛是两条准入通道，不是一条：覆盖度通道挡"命中一堆 2 字碎片"的长句噪声，
# 语义通道挡"覆盖度够但语义不相干"的卡。实测不可答查询覆盖度上限 0.333、语义上限 0.5538，
# 可答查询覆盖度下限 0.0、语义下限 0.5183——单条通道都有洞，合起来才没有。
# 参数由 experiments/retrieval-bench/select_params.py 最大最小化选出（300 组网格，
# dev/test/holdout 三段最差 split 最高），不是单点调出来的。
DEFAULT_SEMANTIC_MIN = 0.556
DEFAULT_LEXICAL_MIN = 0.0
# 弱证据（长句滑窗切出的碎片）走覆盖度通道时，语义分必须够高。
DEFAULT_WEAK_EVIDENCE_MIN = 0.50
DEFAULT_COVERAGE_MIN = 0.35
# 排序里覆盖度的权重：纯语义 holdout 0.7222，纯覆盖 0.6944，0.40 混合 0.8056。
DEFAULT_COVERAGE_WEIGHT = 0.40
# 覆盖度饱和时的字段裁决加分：单 token 查询里所有候选覆盖度都是 1.0，blend 只剩语义分，
# 标题命中与正文偶然提及同分。实测 13 条答案唯一的单 token 查询首位 8/13→10/13，
# 145 条主基准 dev/test/holdout/short 与误命中全部不变。
FIELD_BONUS = 0.02
# 卡片类型：事实 / 步骤 / 决策。旧卡没有 type 字段一律按 fact 处理（向后兼容），
# 未知值直接报错而不是静默落成 fact——否则导出/过滤会悄悄丢卡。
NOTE_TYPES = ("fact", "procedure", "decision")
DEFAULT_NOTE_TYPE = "fact"
# 今日回看：片段宽度、判定"久未复习"的天数、状态加权（只读，不写任何状态）。
SNIPPET_CHARS = 160
REVIEW_STALE_DAYS = 7
REVIEW_STATUS_BONUS = {"needs-retest": 40, "draft": 20}
CN_RUN = re.compile(r"[\u4e00-\u9fff]{2,}")
ALNUM_TERM = re.compile(r"[a-z0-9][a-z0-9_.+\-/]*")
SCHEMA = """
CREATE TABLE meta(key TEXT PRIMARY KEY, value TEXT NOT NULL);
CREATE TABLE notes(
 id TEXT PRIMARY KEY, path TEXT UNIQUE NOT NULL, title TEXT NOT NULL,
 category TEXT NOT NULL, aliases TEXT NOT NULL, tags TEXT NOT NULL,
 summary TEXT NOT NULL, body TEXT NOT NULL, status TEXT NOT NULL,
 created TEXT NOT NULL, updated TEXT NOT NULL, source TEXT NOT NULL,
 content_hash TEXT NOT NULL, embedding BLOB,
 type TEXT NOT NULL DEFAULT 'fact'
);
CREATE INDEX idx_notes_category ON notes(category);
CREATE INDEX idx_notes_type ON notes(type);
"""
SECRET_PATTERNS = [
    re.compile(r"-----BEGIN (?:RSA |EC |OPENSSH )?PRIVATE KEY-----"),
    re.compile(r"\bsk-[A-Za-z0-9_-]{20,}\b"),
    re.compile(r"\b(?:gh[pousr]_[A-Za-z0-9]{30,}|github_pat_[A-Za-z0-9_]{30,})\b"),
    re.compile(r"\b(?:api[_-]?key|access[_-]?token|secret)\s*[:=]\s*['\"]?[A-Za-z0-9_\-/+]{24,}", re.I),
    re.compile(r"\b(?:AKIA|ASIA)[A-Z0-9]{16}\b"),
]
# 中文语境下的口令：`密码：abc12345`、`口令 = x1y2z3`。SECRET_PATTERNS 只认英文键名，
# 实测 `密码：hunter2pass` 会被静默放行入库。
CREDENTIAL_PATTERNS = [
    re.compile(r"(?:密码|口令|passwd|password|pwd)\s*[:=：]\s*([^\s，。；、,;]{6,})", re.I),
]
STOP_WORDS = {"这个", "那个", "怎么", "为什么", "什么", "一下", "可以", "帮我", "时候", "东西", "问题", "失败", "经验", "知识", "然后", "就是", "没有", "里面"}
# Windows 设备保留名（大小写不敏感，带扩展名同样保留）：`notes/CON/x.md` 在 Windows 上
# 落盘会抛 WinError 123，且 `CON.md` 会被当成设备而不是文件。
WINDOWS_RESERVED = {"CON", "PRN", "AUX", "NUL", "COM0", "COM1", "COM2", "COM3", "COM4", "COM5",
                    "COM6", "COM7", "COM8", "COM9", "LPT0", "LPT1", "LPT2", "LPT3", "LPT4",
                    "LPT5", "LPT6", "LPT7", "LPT8", "LPT9"}


class KnowledgeError(RuntimeError):
    pass


def now_stamp() -> str:
    return datetime.now().strftime("%Y%m%d-%H%M%S-%f")


# 进程内写互斥：filelock 在 Windows 是进程级锁，server.py 用 ThreadingHTTPServer，
# 同一进程里多个 restore_backup 线程并不互斥——并发导入会在目录 rename 上互撞
# （WinError 183，目标已存在）。这里补一把进程内全局 RLock，把 restore/import 的
# 「读活库→合并→备份→切换→重建」整段串行化（跨进程仍由 filelock 兜底）。
_PROCESS_WRITE_LOCK = threading.RLock()


def safe_rename(src: Path, dst: Path, retries: int = 20) -> None:
    """rename 到 dst；dst 已存在就先安全清理，遇占用/已存在短重试。

    FileExistsError 特指 dst 被同名文件/目录瞬态占住（并发切换时另一线程正在
    rmtree/rename 同名目录）：循环顶部 is_dir() 判断后清掉再试，且 FileExistsError
    最多重试 5×0.05s 就放弃；PermissionError（被占用未释放）仍按 retries 放宽重试。
    """
    last: OSError | None = None
    fe = 0
    for _ in range(retries):
        try:
            if dst.exists():
                if dst.is_dir() and not dst.is_symlink():
                    shutil.rmtree(dst, ignore_errors=True)
                else:
                    dst.unlink(missing_ok=True)
            src.rename(dst)
            return
        except (FileExistsError, PermissionError) as exc:
            last = exc
            if isinstance(exc, FileExistsError):
                fe += 1
                if fe >= 5:            # ≤5×0.05s 短重试
                    break
            time.sleep(0.05)
    if last is not None:
        raise last
    raise OSError(f"rename 失败: {src} -> {dst}")


def safe_mkdir(path: Path, retries: int = 5) -> None:
    """mkdir(parents=True, exist_ok=True) 的竞态加固版。

    真实故障：并发 restore 时 A 线程在 safe_rename 里把 notes 目录 rmtree/rename，
    另一线程此刻对 notes 执行 mkdir(exist_ok=True)，路径瞬态「存在但非目录」，
    exist_ok 不吞 FileExistsError(WinError 183) → 冒泡成 500。这里对 FileExistsError
    做 is_dir() 判断 + 短暂重试（≤5×0.05s）；确认已是目录即视为成功，仍失败才抛。
    """
    attempt = 0
    while True:
        try:
            path.mkdir(parents=True, exist_ok=True)
            return
        except FileExistsError:
            if path.is_dir():
                return
            attempt += 1
            if attempt >= retries:
                raise
            time.sleep(0.05)


def load_json(path: Path, default: dict) -> dict:
    if not path.exists():
        return dict(default)
    try:
        loaded = json.loads(path.read_text(encoding="utf-8-sig"))
    except (OSError, json.JSONDecodeError) as exc:
        raise KnowledgeError(f"配置读取失败 {path}: {exc}") from exc
    # 顶层不是对象时 {**default, **loaded} 会抛裸 TypeError（"'list' object is not a mapping"），
    # 调用方拿不到"哪个文件坏了"的信息，这里统一包成 KnowledgeError。
    if not isinstance(loaded, dict):
        raise KnowledgeError(f"配置必须是 JSON 对象 {path}: 实际是 {type(loaded).__name__}")
    return {**default, **loaded}


def config_number(value, key: str, low: float, high: float) -> float:
    """校验配置数值：非数字、NaN、Inf、越界一律报错，不允许静默降级。

    真实故障：手改 config 写成 "nan"（Python json 接受这个字面量）后 w_cov 变成 NaN，
    分数全 NaN，`json.dumps(allow_nan=False)` 直接失败；写成 Infinity 时
    `int(inf)` 抛未包装的 OverflowError。这类错误必须在构造期暴露，不能等到检索时才炸。
    """
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise KnowledgeError(f"config.json 的 {key} 必须是数字，实际是 {value!r}")
    number = float(value)
    if not math.isfinite(number):
        raise KnowledgeError(f"config.json 的 {key} 不能是 NaN/Inf：{value!r}")
    if not low <= number <= high:
        raise KnowledgeError(f"config.json 的 {key}={value!r} 超出范围 [{low}, {high}]")
    return number


def config_text(value, key: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise KnowledgeError(f"config.json 的 {key} 必须是非空字符串，实际是 {value!r}")
    return value.strip()


def optional_int_config(config: dict, key: str, default: int, low: int, high: int) -> int:
    """读取"可选"配置项：config.json 没有该键时回退到环境变量或默认值。

    与 config_number 走同一套校验（非数字/NaN/Inf/越界一律报错），不会静默把坏值当默认。
    用独立函数而不是 self.config.get('x', ...)，是为了让 config.json 保持最小键集：
    embedding_batch_size 这类调优项默认不出现在 config.json 里，需要时手动加即可生效。
    """
    value = config.get(key)
    if value is None:
        value = os.environ.get(key.upper(), default)
        if isinstance(value, str):
            try:
                value = int(value.strip())
            except ValueError as exc:
                raise KnowledgeError(f"{key.upper()} 必须是整数，实际是 {value!r}") from exc
    return int(config_number(value, key, low, high))


def safe_component(value: str, label: str) -> str:
    value = str(value).strip()
    if not value or value in {".", ".."} or re.search(r"[\\/:*?\"<>|\x00-\x1f]", value):
        raise KnowledgeError(f"{label} 含非法路径字符: {value!r}")
    if len(value) > 80:
        raise KnowledgeError(f"{label} 过长（{len(value)} 字符，上限 80）: {value[:40]!r}…")
    # Windows 设备名：CON / PRN / AUX / NUL / COM1-9 / LPT1-9（大小写不敏感，带扩展名也算）。
    # 实测 category: CON 时 add() 落盘抛 OSError [WinError 123]，被外层包成"写入经验卡失败"，
    # 用户看到的是临时路径而不是"这个名字不能用"。这里提前拒绝并说清原因。
    if value.split(".")[0].upper() in WINDOWS_RESERVED:
        raise KnowledgeError(f"{label} 是 Windows 设备保留名，不能用作目录或文件名: {value!r}")
    # Windows 会静默去掉结尾的点和空格：`a.` 与 `a` 落到同一个目录，但函数返回的路径
    # 仍是 `a.`，与磁盘上的真实路径不一致 —— add() 的返回值、update 的存在性判断、
    # 备份相对路径全部会错位。实测 `category: a.` 时 add 返回 notes/a./x.md，
    # 磁盘上却是 notes/a/x.md。直接拒绝，不猜用户想写哪个。
    if value != value.rstrip(". "):
        raise KnowledgeError(f"{label} 不能以点或空格结尾（Windows 会静默去掉）: {value!r}")
    return value


def check_sensitive(text: str) -> None:
    for pattern in SECRET_PATTERNS:
        if pattern.search(text):
            raise KnowledgeError("检测到疑似真实密钥/私钥；请先替换为 TOKEN、SECRET 等占位符再入库")
    for pattern in CREDENTIAL_PATTERNS:
        for match in pattern.finditer(text):
            value = match.group(1)
            # 只看"像真口令"的值：必须同时含字母和数字、且不含中文。
            # 这样 "密码为空"、"密码：<你的密码>"、"密码：********"、"密码不对" 全部放行，
            # 而 "密码：Abc12345" 拦下。实测现有 58 张卡零误伤。
            if re.search(r"[\u4e00-\u9fff]", value):
                continue
            # 两个条件任一成立就拦：字母+数字混排（最常见），或纯字母但够长（8 位以上，
            # 如 `密码：secretkey`）。只认"字母+数字"会漏掉纯字母口令。
            mixed = re.search(r"\d", value) and re.search(r"[A-Za-z]", value)
            long_alpha = len(value) >= 8 and re.search(r"[A-Za-z]", value)
            if not (mixed or long_alpha):
                continue
            raise KnowledgeError("检测到疑似真实口令；请先替换为 PASSWORD 等占位符再入库")


# 审计 P1-1：check_sensitive 每次 collect 都要把全库正文过一遍正则（262 张卡 ≈14ms，
# 且其中 92% 是 SECRET_PATTERNS 的空扫）。同一 content_hash 的结论不会变，按哈希记忆。
_SENSITIVE_OK: set[str] = set()


def check_sensitive_cached(note: dict) -> None:
    key = note["content_hash"]
    if key in _SENSITIVE_OK:
        return
    check_sensitive(note["raw"])
    if len(_SENSITIVE_OK) >= 200000:
        _SENSITIVE_OK.clear()
    _SENSITIVE_OK.add(key)


def temporary_path(path: Path) -> Path:
    return path.with_name(f".{path.name}.{os.getpid()}.{uuid.uuid4().hex}.tmp")


def atomic_write_text(path: Path, content: str) -> None:
    atomic_write_bytes(path, content.encode("utf-8"))


def atomic_write_bytes(path: Path, content: bytes) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = temporary_path(path)
    try:
        with temporary.open("wb") as handle:
            handle.write(content)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temporary, path)
    finally:
        if temporary.exists():
            temporary.unlink()


# 审计 P1-1：add()/collect() 每写一张卡都要把全库 Markdown 重新解析一遍，cProfile 里
# yaml.safe_load 占单次 add 的 85%（257 张卡 ≈ 0.44s/次，且是在写锁内）。缓存以
# (路径, 原文 sha256) 为键：文件被别的进程改过时哈希变化自然失效，不依赖 mtime 这种
# 可被 touch/时钟回拨骗过的启发式；只读路径不占锁，缓存本身不加锁（dict 读写原子）。
_NOTE_CACHE: dict[str, tuple[str, dict]] = {}
_NOTE_CACHE_MAX = 8192
# 审计 P1-1：以前每个 KnowledgeBase 实例各自 self._model，add()/restore() 里每次 _rebuild
# 都可能把一个实例变成"首次加载"（模型冷启动 1–3s，且是在写锁内）。按
# (模型名, 缓存目录, 线程数, 离线) 进程内复用：同进程里 import/restore/后续 add 全部命中。
_MODEL_CACHE: dict[tuple, object] = {}
# 性能修复 P1：collect() 以前每个请求都要把全库 md 重新 read_bytes + sha256 + YAML 解析
# （58 卡 ≈10ms，且在 GIL 下把并发串成 ~11 QPS）。这里按"规范化根目录"缓存
# {文件路径: ((mtime_ns, size, ino), 解析后的 note)}：每次 collect 只用 os.stat 逐文件
# 比对签名，只有签名变化的文件才重读重解析。用 stat 而不是只靠 sha256，是因为 stat 便宜
# （58 卡 ≈0.4ms vs 读 120KB+哈希 ≈10ms）；而外部直接改 md（不经 API）同样会改 mtime_ns/
# size，所以照样能被立刻发现。读路径采用"取快照→算新表→整体替换"，不加锁。
_COLLECT_CACHE: dict[str, dict[str, tuple[tuple[int, int, int], dict]]] = {}
_COLLECT_CACHE_MAX = 20000   # 单库文件数上限：超过就不缓存，避免超大库把内存顶上去
_COLLECT_CACHE_ROOTS_MAX = 256  # 缓存的不同根目录数上限（测试里每个临时库一个根，防无限增长）


def _clone_note(note: dict) -> dict:
    # 浅拷贝 + 复制列表字段：调用方改返回值时不会污染缓存里的那一份。
    return {**note, "aliases": list(note["aliases"]), "tags": list(note["tags"])}


def read_note(path: Path) -> dict:
    import yaml

    # 缺文件抛 FileNotFoundError、传目录抛 IsADirectoryError，都是未包装的 OSError，
    # 调用方（CLI、Skill）拿到的是崩溃栈而不是"卡片路径不对"这类可处理错误。
    # 这里直接用 read_bytes 的异常分流，省掉 is_file() 那次 stat（260 张卡 ≈22ms/次 collect）。
    try:
        data = path.read_bytes()
    except (FileNotFoundError, IsADirectoryError, NotADirectoryError) as exc:
        raise KnowledgeError(f"经验卡文件不存在或不是文件: {path}") from exc
    except OSError as exc:
        # Windows 上 open() 一个目录抛的是 PermissionError[WinError 5]，不是 IsADirectoryError，
        # 必须额外判一次（只在出错路径上多一次 stat，热路径不受影响），否则"路径写错"会被
        # 报成"读取失败/权限不足"，让人去查 ACL。
        if path.is_dir():
            raise KnowledgeError(f"经验卡文件不存在或不是文件: {path}") from exc
        raise KnowledgeError(f"经验卡读取失败: {path}: {exc}") from exc
    try:
        # 统一成 LF：老实现用 open(..., encoding="utf-8-sig") 文本模式读，CRLF 会被通用换行
        # 归一成 \n；改成 read_bytes 后不归一就会让同一张卡在 Windows 上 content_hash 变化
        # （每次重建都全量重算向量），add 的"内容未变即幂等"判断也会失效。
        raw = data.decode("utf-8-sig").replace("\r\n", "\n").replace("\r", "\n")
    except UnicodeError as exc:
        raise KnowledgeError(f"经验卡不是有效 UTF-8: {path}: {exc}") from exc
    # 缓存键用原始字节的摘要（raw 已归一，不能用 raw 判定文件是否被改动）
    cache_key = os.fspath(path)
    digest = hashlib.sha256(data).hexdigest()
    hit = _NOTE_CACHE.get(cache_key)
    if hit is not None and hit[0] == digest:
        return _clone_note(hit[1])
    lines = raw.splitlines()
    if not lines or lines[0].strip() != "---":
        raise KnowledgeError(f"缺少 YAML frontmatter: {path}")
    try:
        end = next(i for i in range(1, len(lines)) if lines[i].strip() == "---")
    except StopIteration as exc:
        raise KnowledgeError(f"frontmatter 未闭合: {path}") from exc
    try:
        meta = yaml.safe_load("\n".join(lines[1:end])) or {}
    except yaml.YAMLError as exc:
        raise KnowledgeError(f"YAML 格式错误 {path}: {exc}") from exc
    if not isinstance(meta, dict):
        raise KnowledgeError(f"frontmatter 必须是键值表: {path}")
    note_id = str(meta.get("id", "")).strip().lower()
    if not re.fullmatch(r"[a-z0-9][a-z0-9-]{0,79}", note_id):
        raise KnowledgeError(f"id 必须为1–80位小写字母/数字/连字符: {path}")
    title = str(meta.get("title", "")).strip()
    if not title:
        raise KnowledgeError(f"缺少 title: {path}")
    category = safe_component(str(meta.get("category") or "misc"), "category")
    # 旧卡没有 type 字段 → 默认 fact；显式写了非法值就报错（拼错 factt 不能悄悄变 fact）。
    note_type = str(meta.get("type") or DEFAULT_NOTE_TYPE).strip().lower()
    if note_type not in NOTE_TYPES:
        raise KnowledgeError(f"type 必须是 {'/'.join(NOTE_TYPES)} 之一，实际是 {note_type!r}: {path}")

    def string_list(key: str) -> list[str]:
        value = meta.get(key, [])
        if isinstance(value, str):
            value = [value]
        if not isinstance(value, list):
            raise KnowledgeError(f"{key} 必须是字符串或列表: {path}")
        return [str(item).strip() for item in value if str(item).strip()]

    body = "\n".join(lines[end + 1:]).strip()
    if not body:
        raise KnowledgeError(f"正文为空: {path}")
    summary = str(meta.get("summary", "")).strip()
    if not summary:
        summary = next((line.strip() for line in body.splitlines() if line.strip() and not line.startswith("#")), "")[:240]
    note = {
        "id": note_id, "title": title, "category": category, "type": note_type,
        "aliases": string_list("aliases"), "tags": string_list("tags"),
        "summary": summary, "body": body,
        "status": str(meta.get("status") or "draft"),
        "created": str(meta.get("created") or datetime.now().date()),
        "updated": str(meta.get("updated") or datetime.now().date()),
        "source": str(meta.get("source") or ""), "raw": raw,
        "content_hash": hashlib.sha256(raw.encode("utf-8")).hexdigest(),
    }
    if len(_NOTE_CACHE) >= _NOTE_CACHE_MAX:
        _NOTE_CACHE.clear()
    _NOTE_CACHE[cache_key] = (digest, note)
    return _clone_note(note)


def field_names(row: sqlite3.Row | dict, key: str) -> str:
    """把 aliases / tags 这类 JSON 数组列摊平成文本（不依赖 note_text，供排序用）。

    缺列时返回空串而不是抛 IndexError：sqlite3.Row 对不存在的列抛 IndexError、dict 抛
    KeyError，而调用方（实验脚本、字段裁决）常常只 SELECT 部分列。
    """
    try:
        value = row[key]
    except (IndexError, KeyError):
        return ""
    if value is None:
        return ""
    if isinstance(value, str):
        try:
            value = json.loads(value)
        except json.JSONDecodeError:
            value = [value]
    if not isinstance(value, list):
        value = [value]
    return "\n".join(str(item) for item in value)


def field_list(row: sqlite3.Row | dict, key: str) -> list[str]:
    """把 aliases / tags 列还原成字符串列表；缺列或格式坏时给空表，不抛异常。"""
    try:
        value = row[key]
    except (IndexError, KeyError):
        return []
    if value is None:
        return []
    if isinstance(value, str):
        try:
            value = json.loads(value)
        except json.JSONDecodeError:
            value = [value]
    if not isinstance(value, list):
        value = [value]
    return [str(item) for item in value if str(item)]


def note_text(row: sqlite3.Row | dict, include_body: bool = True) -> str:
    def names(key: str) -> str:
        return field_names(row, key)

    def plain(key: str) -> str:
        try:
            return str(row[key] or "")
        except (IndexError, KeyError):
            return ""

    parts = [plain("title"), names("aliases"), names("tags"), plain("summary")]
    if include_body:
        parts.append(plain("body"))
    return "\n".join(parts)


def field_str(row: sqlite3.Row | dict, key: str, default: str = "") -> str:
    """取一个标量列；缺列（实验脚本只 SELECT 部分列）或 NULL 时给 default，不抛异常。"""
    try:
        value = row[key]
    except (IndexError, KeyError):
        return default
    return default if value is None else str(value)


def note_type(row: sqlite3.Row | dict) -> str:
    """行上的卡片类型；老索引没有 type 列或值为空时按 fact。"""
    return field_str(row, "type") or DEFAULT_NOTE_TYPE


def html_escape(text: str) -> str:
    """片段要在前端原样显示：转义 & < > 之后再叠加 [[...]] 高亮标记。"""
    return text.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")


def make_snippet(row: sqlite3.Row | dict, units: list[str], width: int = SNIPPET_CHARS) -> str:
    """命中上下文片段：窗口 ≤width 字，命中词用 [[...]] 高亮，文本已 HTML 转义。

    找不到命中时退回开头窗口（前端仍能看出这张卡讲什么）；空卡片给空串。
    首尾截断时加省略号，省略号不计入 width。
    """
    flat = re.sub(r"\s+", " ", note_text(row)).strip()
    if not flat:
        return ""
    low = flat.lower()
    hits = [pos for pos in (low.find(unit) for unit in units if unit) if pos >= 0]
    start = max(0, min(hits) - width // 3) if hits else 0
    start = min(start, max(0, len(flat) - width))
    piece = flat[start:start + width]
    spans: list[tuple[int, int]] = []
    for unit in sorted(units, key=len, reverse=True):
        if not unit:
            continue
        for match in re.finditer(re.escape(unit), piece, re.IGNORECASE):
            if not any(match.start() < end and begin < match.end() for begin, end in spans):
                spans.append((match.start(), match.end()))
    out: list[str] = []
    cursor = 0
    for begin, end in sorted(spans):
        out.append(html_escape(piece[cursor:begin]))
        out.append("[[" + html_escape(piece[begin:end]) + "]]")
        cursor = end
    out.append(html_escape(piece[cursor:]))
    body = "".join(out)
    head = "…" if start > 0 else ""
    tail = "…" if start + width < len(flat) else ""
    return head + body + tail


def parse_day(value, fallback: date | None = None) -> date:
    """把 YYYY-MM-DD（或 ISO 时间戳前 10 位）解析成日期；坏值退回 fallback/今天。"""
    try:
        return date.fromisoformat(str(value)[:10])
    except ValueError:
        return fallback or date.today()


def sqlite_projection_matches(note: dict, path: Path, root: Path, row: sqlite3.Row) -> bool:
    try:
        fields = ("title", "category", "summary", "body", "status", "created", "updated", "source",
                  "content_hash", "type")
        return (
            row["id"] == note["id"]
            and row["path"] == path.relative_to(root).as_posix()
            and all(row[field] == note[field] for field in fields)
            and all(json.loads(row[field]) == note[field] for field in ("aliases", "tags"))
        )
    except (KeyError, IndexError, TypeError, json.JSONDecodeError):
        return False


def embedding_chunks(note: dict, chunk_chars: int = 1200) -> list[str]:
    full_header = note_text(note, include_body=False).strip()
    header_limit = max(80, min(320, chunk_chars // 2))
    if len(full_header) <= header_limit:
        header = full_header
        metadata_chunks = []
    else:
        header = f"{note['title']}\n{note['summary']}".strip()[:header_limit].rstrip()
        metadata_chunks = [full_header[i:i + chunk_chars] for i in range(0, len(full_header), chunk_chars)]
    budget = max(80, chunk_chars - len(header) - 2)
    paragraphs = re.split(r"(\n\s*\n)", note["body"])
    pieces: list[str] = []
    for paragraph in paragraphs:
        while len(paragraph) > budget:
            cut = paragraph.rfind("\n", 0, budget)
            if cut < budget // 2:
                cut = budget
            pieces.append(paragraph[:cut])
            paragraph = paragraph[cut:].lstrip()
        if paragraph:
            pieces.append(paragraph)
    chunks, current = [], ""
    for piece in pieces:
        if current and len(current) + len(piece) > budget:
            chunks.append(header + "\n\n" + current.strip())
            current = ""
        current += piece
    if current.strip() or not chunks:
        chunks.append(header + "\n\n" + current.strip())
    return metadata_chunks + chunks


# 性能修复 P1：inspect.getsource 每次要读文件+编译 AST（≈1ms），而 stats()/ensure_index()
# 每个请求都会调一次。分块算法源码在进程生命周期内不会变，算一次记住即可。
_EMBEDDING_CHUNKS_SHA: str | None = None


def embedding_chunks_sha256() -> str:
    global _EMBEDDING_CHUNKS_SHA
    if _EMBEDDING_CHUNKS_SHA is None:
        payload = inspect.getsource(embedding_chunks) + "\n" + inspect.getsource(note_text)
        _EMBEDDING_CHUNKS_SHA = hashlib.sha256(payload.encode("utf-8")).hexdigest()
    return _EMBEDDING_CHUNKS_SHA


def lexical_terms(query: str) -> list[str]:
    query = query.lower()
    terms: set[str] = set(re.findall(r"[a-z0-9][a-z0-9_.+\-/]{1,}", query))
    for run in re.findall(r"[\u4e00-\u9fff]{2,}", query):
        if len(run) <= 12 and run not in STOP_WORDS:
            terms.add(run)
        for size in (4, 3, 2):
            for i in range(max(0, len(run) - size + 1)):
                term = run[i:i + size]
                if term not in STOP_WORDS:
                    terms.add(term)
    return sorted(terms, key=lambda value: (-len(value), value))


class KnowledgeBase:
    def __init__(self, root: Path):
        self.root = root.resolve()
        self.notes_dir = self.root / "notes"
        self.db_path = self.root / "index" / "experience.db"
        self.config = load_json(self.root / "config.json", {
            "model": "BAAI/bge-small-zh-v1.5", "threads": 4,
            "semantic_min_score": DEFAULT_SEMANTIC_MIN, "lexical_min_score": DEFAULT_LEXICAL_MIN,
            "weak_evidence_min_score": DEFAULT_WEAK_EVIDENCE_MIN, "embedding_chunk_chars": 1200,
        })
        self._model = None
        # 审计 P1-1：一次 add 里同一路径要算好几遍 relative_to（fingerprint + 入库 + 排序），
        # 260 张卡光 relative_to 就 13ms。路径在进程内不变，按 Path 缓存相对 posix 路径。
        self._rel_cache: dict[Path, str] = {}
        # 配置在构造期一次性校验：坏配置当场报错，而不是在检索里变成 NaN 分数
        # 或 sqlite 的 NOT NULL/绑定类型错误（实测 model=None 会抛 IntegrityError）。
        self._normalize_config()

    def _normalize_config(self) -> None:
        """校验并把规范化后的值写回 config，同时触发一次全部读取（fail fast）。"""
        self.config.update({
            "model": self.model_name, "threads": self.threads,
            "semantic_min_score": self.semantic_min, "lexical_min_score": self.lexical_min,
            "weak_evidence_min_score": self.weak_min, "coverage_min_score": self.coverage_min,
            "coverage_weight": self.coverage_weight, "embedding_chunk_chars": self.chunk_chars,
            "embedding_batch_size": self.embedding_batch_size,
        })

    @property
    def model_name(self) -> str:
        return config_text(self.config.get("model"), "model")

    @property
    def threads(self) -> int:
        return int(config_number(self.config.get("threads", 4), "threads", 1, 64))

    @property
    def semantic_min(self) -> float:
        return config_number(self.config.get("semantic_min_score", DEFAULT_SEMANTIC_MIN),
                             "semantic_min_score", 0.0, 1.0)

    @property
    def lexical_min(self) -> float:
        return config_number(self.config.get("lexical_min_score", DEFAULT_LEXICAL_MIN),
                             "lexical_min_score", 0.0, 1e6)

    @property
    def weak_min(self) -> float:
        return config_number(self.config.get("weak_evidence_min_score", DEFAULT_WEAK_EVIDENCE_MIN),
                             "weak_evidence_min_score", 0.0, 1.0)

    @property
    def coverage_min(self) -> float:
        return config_number(self.config.get("coverage_min_score", DEFAULT_COVERAGE_MIN),
                             "coverage_min_score", 0.0, 1.0)

    @property
    def coverage_weight(self) -> float:
        return config_number(self.config.get("coverage_weight", DEFAULT_COVERAGE_WEIGHT),
                             "coverage_weight", 0.0, 1.0)

    @property
    def chunk_chars(self) -> int:
        # 下限 200 是硬约束：小于它头部就占满整个分块，正文永远进不了向量。
        # 这里保持"夹到 200"的既有语义（调用方传 80 是有意的压力测试），只拒绝非法数值。
        return max(200, int(config_number(self.config.get("embedding_chunk_chars", 1200),
                                          "embedding_chunk_chars", 1, 20000)))

    @property
    def embedding_batch_size(self) -> int:
        # 重建时每批 embed 的 chunk 数。下限 1（逐条算），上限 4096（防手滑把峰值打回去）。
        return optional_int_config(self.config, "embedding_batch_size",
                                   EMBEDDING_BATCH_SIZE, 1, 4096)

    def write_lock(self):
        self.prepare()
        return FileLock(str(self.root / "index" / ".write.lock"), timeout=30)

    def prepare(self) -> None:
        for name in ("notes", "index", "models/fastembed", "backups", "templates"):
            safe_mkdir(self.root / name)

    def _root_key(self) -> str:
        return os.path.normcase(os.fspath(self.root))

    @staticmethod
    def _cache_key(path: Path) -> str:
        return os.path.normcase(os.fspath(path))

    def invalidate_notes_cache(self) -> None:
        """性能修复 P1：主动作废 collect 缓存。

        add/update/import 走 _cache_put 精确更新；restore/rebuild 这类会大面积改文件的
        操作收尾直接整库作废，下一次 collect 全量重解析（写路径本就不频繁）。
        """
        _COLLECT_CACHE.pop(self._root_key(), None)

    def _cache_put(self, path: Path, note: dict) -> None:
        """把刚写入的单张卡按当前 stat 签名放进缓存，避免 add() 之后整库重解析。"""
        try:
            st = os.stat(path)
        except OSError:
            # 刚写完就 stat 不到（被并发删/无权限）：保守起见整库作废。
            self.invalidate_notes_cache()
            return
        root_key = self._root_key()
        cache = _COLLECT_CACHE.get(root_key)
        if cache is None:
            cache = _COLLECT_CACHE[root_key] = {}
        cache[self._cache_key(path)] = ((st.st_mtime_ns, st.st_size, st.st_ino), _clone_note(note))

    def _scan_notes(self) -> list[tuple[Path, tuple[int, int, int] | None]]:
        """一次目录枚举拿到所有 .md 及其 (mtime_ns, size, ino)。

        以前用 `sorted(self.notes_dir.rglob("*.md"))`：pathlib 会为每个条目再 stat 一次判断
        目录/文件（58 卡 ≈5ms）。这里手写 os.scandir 递归，DirEntry 的 is_dir()/stat() 在
        Windows 上直接来自 FindFirstFile 的返回数据、不用额外磁盘访问，签名仍是每个文件的
        (mtime_ns, size, ino)——外部直接改 md 同样会变。
        """
        found: list[tuple[Path, tuple[int, int, int] | None]] = []
        stack = [self.notes_dir]
        while stack:
            current = stack.pop()
            try:
                entries = list(os.scandir(current))
            except OSError:
                continue
            for entry in entries:
                try:
                    is_dir = entry.is_dir(follow_symlinks=False)
                except OSError:
                    is_dir = False
                if is_dir:
                    stack.append(Path(entry.path))
                    continue
                if not entry.name.endswith(".md"):
                    continue
                try:
                    st = entry.stat(follow_symlinks=False)
                    signature = (st.st_mtime_ns, st.st_size, st.st_ino)
                except OSError:
                    signature = None
                found.append((Path(entry.path), signature))
        found.sort(key=lambda item: item[0])
        return found

    def collect(self, strict: bool = True, warnings: list[str] | None = None) -> list[tuple[Path, dict]]:
        self.prepare()
        scanned = self._scan_notes()
        root_key = self._root_key()
        snapshot = _COLLECT_CACHE.get(root_key) or {}
        use_cache = len(scanned) <= _COLLECT_CACHE_MAX
        refresh: dict[str, tuple[tuple[int, int, int], dict]] = {}
        result, ids = [], {}
        for path, signature in scanned:
            key = self._cache_key(path)
            if not use_cache:
                signature = None
            hit = snapshot.get(key)
            if hit is not None and signature is not None and hit[0] == signature:
                refresh[key] = hit
                note = _clone_note(hit[1])
                conflict = f"重复 id {note['id']}: {ids[note['id']]} 与 {path}" if note["id"] in ids else None
                if conflict is not None:
                    if strict:
                        raise KnowledgeError(f"{path}: {conflict}")
                    if warnings is not None:
                        warnings.append(f"已跳过 {path}: {conflict}")
                    continue
            else:
                try:
                    note = read_note(path)
                    check_sensitive_cached(note)
                    if note["id"] in ids:
                        raise KnowledgeError(f"重复 id {note['id']}: {ids[note['id']]} 与 {path}")
                except Exception as exc:
                    if strict:
                        raise KnowledgeError(f"{path}: {exc}") from exc
                    if warnings is not None:
                        warnings.append(f"已跳过 {path}: {exc}")
                    continue
                if use_cache and signature is not None:
                    # 存一份未被调用方污染的副本：refresh 里的是"原始"，返回的是 clone。
                    refresh[key] = (signature, note)
                note = _clone_note(note)
            ids[note["id"]] = path
            result.append((path, note))
        if use_cache:
            _COLLECT_CACHE[root_key] = refresh
            if len(_COLLECT_CACHE) > _COLLECT_CACHE_ROOTS_MAX:
                _COLLECT_CACHE.clear()
                _COLLECT_CACHE[root_key] = refresh
        return result

    def _relative(self, path: Path) -> str:
        rel = self._rel_cache.get(path)
        if rel is None:
            rel = self._rel_cache[path] = path.relative_to(self.root).as_posix()
        return rel

    def fingerprint(self, notes: list[tuple[Path, dict]]) -> str:
        digest = hashlib.sha256()
        for path, note in notes:
            digest.update(self._relative(path).encode("utf-8"))
            digest.update(note["content_hash"].encode("ascii"))
        return digest.hexdigest()

    def cached_embeddings(self) -> dict[tuple[str, str], bytes]:
        if not self.db_path.exists():
            return {}
        con = None
        try:
            con = sqlite3.connect(self.db_path)
            meta = dict(con.execute("SELECT key, value FROM meta WHERE key IN ('model','embedding_version','chunk_chars','chunks_sha256')"))
            if (meta.get("model") != self.config["model"] or meta.get("embedding_version") != EMBEDDING_VERSION
                    or meta.get("chunk_chars") != str(self.chunk_chars)
                    or meta.get("chunks_sha256") != embedding_chunks_sha256()):
                return {}
            rows = con.execute("SELECT id, content_hash, embedding FROM notes WHERE embedding IS NOT NULL").fetchall()
            return {(row[0], row[1]): row[2] for row in rows}
        except (sqlite3.Error, OSError):
            return {}
        finally:
            if con is not None:
                con.close()

    def existing_vector_count(self) -> int:
        """旧索引里现在有多少条真向量（审计 P1-2 用来判断"0 向量重建"是否有损失）。"""
        if not self.db_path.exists():
            return 0
        con = None
        try:
            con = sqlite3.connect(self.db_path)
            return con.execute("SELECT COUNT(*) FROM notes WHERE embedding IS NOT NULL").fetchone()[0]
        except (sqlite3.Error, OSError):
            return 0
        finally:
            if con is not None:
                con.close()

    def load_model(self, offline: bool = True):
        if self._model is not None:
            return self._model
        cache_dir = str(self.root / "models" / "fastembed")
        threads = int(self.config.get("threads", 4))
        key = (self.config["model"], cache_dir, threads, bool(offline))
        shared = _MODEL_CACHE.get(key)
        if shared is not None:
            self._model = shared
            return shared
        os.environ["HF_HUB_OFFLINE"] = "1" if offline else "0"
        os.environ["TRANSFORMERS_OFFLINE"] = "1" if offline else "0"
        try:
            from fastembed import TextEmbedding
            kwargs = {
                "model_name": self.config["model"],
                "cache_dir": cache_dir,
                "threads": threads,
            }
            if offline:
                kwargs["local_files_only"] = True
            model = TextEmbedding(**kwargs)
        except Exception as exc:
            raise KnowledgeError(f"本地向量模型加载失败: {exc}") from exc
        _MODEL_CACHE[key] = model
        self._model = model
        return model

    @staticmethod
    def vectors(items) -> list:
        import numpy as np
        result = []
        for item in items:
            vector = np.asarray(item, dtype=np.float32).reshape(-1)
            norm = float(np.linalg.norm(vector))
            if not vector.size or not np.isfinite(vector).all() or norm == 0:
                raise KnowledgeError("模型返回了空向量或非有限值")
            result.append(vector / norm)
        return result

    def _precompute_vectors(self, note: dict) -> dict[tuple[str, str], bytes]:
        """锁外算单张卡的向量（审计 P1-1）。失败返回空 dict，由 _rebuild 走原报错/降级路径。"""
        try:
            model = self.load_model(offline=True)
            vectors = self.vectors(model.embed(embedding_chunks(note, self.chunk_chars)))
            if not vectors:
                return {}
            return {(note["id"], note["content_hash"]):
                    b"".join(vector.astype("float32").tobytes() for vector in vectors)}
        except Exception:
            return {}

    def rebuild(self, use_vector: bool = True, strict: bool = True, allow_degraded: bool = False) -> dict:
        try:
            with self.write_lock():
                return self._rebuild(use_vector=use_vector, strict=strict, allow_degraded=allow_degraded)
        except FileLockTimeout as exc:
            raise KnowledgeError("另一个进程正在写索引；等待30秒后仍忙，请稍后重试 reindex") from exc
        except KnowledgeError:
            raise
        # 审计 P2：磁盘满、只读库、目录权限这类 OSError/sqlite 错误以前直接裸抛（或落进
        # "被其他进程占用"的错报）。这里统一变成可读错误，且明确"旧索引已保留"——
        # _rebuild 只在临时库校验通过后才 os.replace，任何中途失败都不会破坏旧索引。
        except PermissionError as exc:
            raise KnowledgeError(f"索引不可写（只读库或权限不足），旧索引已保留: {exc}") from exc
        except sqlite3.Error as exc:
            raise KnowledgeError(f"索引写入失败（磁盘空间不足或数据库错误），旧索引已保留: {exc}") from exc
        except OSError as exc:
            raise KnowledgeError(f"索引写入失败（磁盘/权限/IO 错误），旧索引已保留: {exc}") from exc

    def _rebuild(self, use_vector: bool = True, strict: bool = True, allow_degraded: bool = False,
                 notes: list[tuple[Path, dict]] | None = None,
                 precomputed: dict[tuple[str, str], bytes] | None = None,
                 warnings: list[str] | None = None) -> dict:
        warnings = list(warnings or [])
        # 审计 P1-1：add()/restore() 已经在自己那把锁里拿到/拼好了 notes，再 collect 一次
        # 等于把全库读完两遍；调用方传进来时直接用，避免锁内重复 IO。
        collected_here = notes is None
        notes = self.collect(strict=strict, warnings=warnings) if notes is None else notes
        cached = self.cached_embeddings()
        precomputed = precomputed or {}
        fresh = [note for _, note in notes if (note["id"], note["content_hash"]) not in cached]
        embeddings: dict[str, bytes] = {}
        new_chunks = 0
        # 需要现算向量的卡按 (path, note) 排队；后面在临时库里分批 embed、逐批落盘。
        pending_items = [(path, note) for path, note in notes
                         if (note["id"], note["content_hash"]) not in cached
                         and (note["id"], note["content_hash"]) not in precomputed]
        for _, note in notes:
            key = (note["id"], note["content_hash"])
            if key in cached:
                embeddings[note["id"]] = cached[key]
            elif key in precomputed:
                embeddings[note["id"]] = precomputed[key]
        # 审计 P1-2：先把"旧索引里现有多少条向量"记下来。只有会被覆盖掉的真向量才算损失，
        # 纯关键词库（0 向量）降级重建和以前一样只出警告，不改变既有行为。
        replacing_vectors = self.existing_vector_count()
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        tmp = temporary_path(self.db_path)
        con = None
        try:
            con = sqlite3.connect(tmp)
            # 临时库只在本进程内建好后一次性 os.replace 上台：关掉 journal 与 fsync，
            # 省掉每次 rebuild 的 20ms+ 落盘（崩了最多丢这张临时库，旧索引毫发无损）。
            con.execute("PRAGMA journal_mode=OFF")
            con.execute("PRAGMA synchronous=OFF")
            con.executescript(SCHEMA)

            # 逐条 execute 260 行要 43ms，executemany 一条语句打包 ≈ 十几毫秒。
            def write_rows(rows: list[tuple[Path, dict]]) -> None:
                con.executemany(
                    "INSERT INTO notes VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                    [(note["id"], self._relative(path), note["title"], note["category"],
                      json.dumps(note["aliases"], ensure_ascii=False), json.dumps(note["tags"], ensure_ascii=False),
                      note["summary"], note["body"], note["status"], note["created"], note["updated"], note["source"],
                      note["content_hash"], embeddings.get(note["id"]), note["type"]) for path, note in rows],
                )

            # 先把"向量已在缓存/预计算里"的卡落盘，需要现算的留到分批处理。
            pending_ids = {note["id"] for _, note in pending_items}
            write_rows([(path, note) for path, note in notes if note["id"] not in pending_ids])
            if pending_items and not use_vector:
                write_rows(pending_items)
            elif pending_items:
                # P2：以前一次性 embed 全库 chunk，1000 卡时 onnxruntime 峰值 ~2.2GB；
                # 改成每 embedding_batch_size 个 chunk 一批，算完立刻写临时库并释放本批
                # 中间结果，峰值只跟单批大小相关。向量（同一模型/分块/归一化）与分批无关，
                # 检索指标不变；唯一代价是多次 embed 调用的固定开销。
                try:
                    model = self.load_model(offline=True)
                    chunk_chars = self.chunk_chars
                    batch_size = max(1, self.embedding_batch_size)
                    chunks_by_note = {note["id"]: embedding_chunks(note, chunk_chars) for _, note in pending_items}

                    def emit(group: list[tuple[Path, dict]]) -> None:
                        nonlocal new_chunks
                        texts, owners = [], []
                        for _, note in group:
                            for chunk in chunks_by_note[note["id"]]:
                                owners.append(note["id"])
                                texts.append(chunk)
                        if texts:
                            vectors = self.vectors(model.embed(texts))
                            # 少返回一条就说明模型/分块有问题：按位置对齐写库会把后面的卡
                            # 全写成同一张卡的向量，必须当场拒绝，不能落进临时库。
                            if len(vectors) != len(texts):
                                raise KnowledgeError(
                                    f"模型返回向量数不匹配: {len(vectors)}/{len(texts)}")
                            packed: dict[str, list[bytes]] = {note["id"]: [] for _, note in group}
                            for note_id, vector in zip(owners, vectors):
                                packed[note_id].append(vector.astype("float32").tobytes())
                            for _, note in group:
                                embeddings[note["id"]] = b"".join(packed[note["id"]])
                            new_chunks += len(texts)
                        else:
                            for _, note in group:
                                embeddings[note["id"]] = b""
                        write_rows(group)

                    group: list[tuple[Path, dict]] = []
                    group_chunks = 0
                    for item in pending_items:
                        size = len(chunks_by_note[item[1]["id"]])
                        if group and group_chunks + size > batch_size:
                            emit(group)
                            group, group_chunks = [], 0
                        group.append(item)
                        group_chunks += size
                    if group:
                        emit(group)
                    if not new_chunks:
                        raise KnowledgeError("模型没有返回任何向量")
                except Exception as exc:
                    # 审计 P1-2：本应生成向量却一条都没生成时，绝不能把"有向量"的库换成 0 向量版本。
                    # 旧索引存在 → 抛错让调用方继续用旧索引（reindex 走非 0 退出）；
                    # 库还不存在（首次建库）且显式 allow_degraded → 才允许建纯关键词索引。
                    if replacing_vectors and not allow_degraded:
                        raise KnowledgeError(
                            f"向量生成失败，索引未替换（旧索引保留 {replacing_vectors} 条向量）: {exc}"
                        ) from exc
                    warnings.append(f"向量生成失败，已降级为关键词: {exc}")
                    if con is not None:
                        con.close()
                        con = None
                    if tmp.exists():
                        tmp.unlink()
                    # 已经写进临时库的这批向量作废，丢掉临时库、按纯关键词重来一次。
                    return self._rebuild(use_vector=False, strict=strict, allow_degraded=allow_degraded,
                                         notes=notes, warnings=warnings)
            fingerprint = self.fingerprint(notes)
            con.executemany("INSERT INTO meta VALUES (?,?)", [
                ("fingerprint", fingerprint), ("model", self.config["model"]),
                ("embedding_version", EMBEDDING_VERSION), ("chunk_chars", str(self.chunk_chars)),
                ("chunks_sha256", embedding_chunks_sha256()), ("schema_version", "2"),
                ("rebuilt_at", datetime.now().isoformat(timespec="seconds")),
            ])
            count = con.execute("SELECT COUNT(*) FROM notes").fetchone()[0]
            integrity = con.execute("PRAGMA integrity_check").fetchone()[0]
            if count != len(notes) or integrity != "ok":
                raise KnowledgeError(f"新索引校验失败: count={count}, expected={len(notes)}, integrity={integrity}")
            con.commit()
            con.close()
            con = None
            # 审计 P0-2：总重试压到 <=1s。Windows 上换文件与任何持有者互斥，长时间空转只是
            # 让读路径卡 5 秒；快速放弃后由 ensure_index 捕获并继续用旧索引检索。
            for attempt in range(5):
                try:
                    os.replace(tmp, self.db_path)
                    break
                except PermissionError as exc:
                    if attempt == 4:
                        # 审计 P2：只读库/只读目录也会在这里抛 PermissionError，以前一律
                        # 错报成"被其他进程占用"，让人关错东西。
                        readonly = ((self.db_path.exists() and not os.access(self.db_path, os.W_OK))
                                    or not os.access(self.db_path.parent, os.W_OK))
                        if readonly:
                            raise KnowledgeError(
                                f"索引不可写（只读库或目录权限不足），旧索引已保留: {self.db_path}") from exc
                        raise KnowledgeError("索引被其他进程占用，旧索引已保留；请关闭占用程序后重试 reindex") from exc
                    time.sleep(0.2)
            # P1：只有"自己 collect 的"重建（reindex/restore/CLI）才整库作废——这些路径下
            # md 可能被整批换过，靠逐文件 stat 不如直接重来一次稳；add() 传 notes 进来时
            # 已用 _cache_put 精确更新过那一张卡，不必整库重解析。
            if collected_here:
                self.invalidate_notes_cache()
        finally:
            if con is not None:
                con.close()
            if tmp.exists():
                tmp.unlink()
        return {"notes": len(notes), "vectors": len(embeddings), "new_notes": len(fresh), "new_chunks": new_chunks,
                "warning": "；".join(warnings), "warnings": warnings}

    def ensure_index(self, use_vector: bool = True) -> list[str]:
        warnings: list[str] = []
        notes = self.collect(strict=False, warnings=warnings)
        expected = self.fingerprint(notes)
        chunk_mismatch = False
        if self.db_path.exists():
            con = None
            try:
                con = sqlite3.connect(self.db_path)
                con.row_factory = sqlite3.Row
                meta = dict(con.execute("SELECT key, value FROM meta WHERE key IN ('fingerprint','model','embedding_version','chunk_chars','chunks_sha256')"))
                pending = con.execute("SELECT COUNT(*) FROM notes WHERE embedding IS NULL").fetchone()[0]
                rows = {row["id"]: row for row in con.execute("SELECT * FROM notes")}
                projection_ok = len(rows) == len(notes) and all(
                    note["id"] in rows and sqlite_projection_matches(note, path, self.root, rows[note["id"]])
                    for path, note in notes
                )
                current = meta.get("fingerprint") == expected and projection_ok
                chunk_mismatch = (meta.get("chunk_chars") != str(self.chunk_chars)
                                  or meta.get("chunks_sha256") != embedding_chunks_sha256())
                vectors_ready = not use_vector or (
                    pending == 0 and meta.get("model") == self.config["model"]
                    and meta.get("embedding_version") == EMBEDDING_VERSION and not chunk_mismatch
                )
                if current and vectors_ready:
                    return warnings
            except (sqlite3.Error, OSError):
                pass
            finally:
                if con is not None:
                    con.close()
        if use_vector and chunk_mismatch:
            warnings.append(f"向量分块参数已变为 {self.chunk_chars}，正在重算向量")
        try:
            # 读路径上的重建允许降级（首次建库 / 模型缺失时建纯关键词索引）；
            # 但旧索引存在时 _rebuild 会抛错，由下面接住并继续用旧索引。
            result = self.rebuild(use_vector=use_vector, strict=False, allow_degraded=True)
        except KnowledgeError as exc:
            # 审计 P0-2：索引被占用或重建失败时，读操作必须降级到旧索引而不是整体抛错。
            warnings.append(f"索引重建失败，继续使用旧索引: {exc}")
            return warnings
        return warnings + result["warnings"]

    @staticmethod
    def discriminative_terms(terms: list[str], texts: list[str]) -> list[str]:
        # 出现在每一张卡里的词 idf=0，不携带任何区分信息；留着它等于把全库都捞出来。
        if len(texts) < 2:
            return terms
        return [term for term in terms if any(term not in text for text in texts)]

    @staticmethod
    def lexical_score(row: sqlite3.Row, query: str, terms: list[str], text: str | None = None) -> float:
        # 字段一律走 field_names / str(or "")：实测直接 json.loads(row["aliases"]) 时，
        # aliases 是裸串 `plain`、半截 JSON `[bad json`、数字 `5`、NULL 分别抛
        # JSONDecodeError / TypeError: can only join an iterable / TypeError: not NoneType；
        # title 为 NULL 时 `.lower()` 抛 AttributeError。真实库有 NOT NULL 约束，
        # 但实验脚本与手工 SELECT 的行不受约束，两处容错标准必须一致。
        title = str(row["title"] or "").lower()
        aliases = field_names(row, "aliases").lower()
        text = note_text(row).lower() if text is None else text
        folded = re.sub(r"\s+", "", query.lower())
        score = 0.0
        if len(folded) >= 2 and folded in re.sub(r"\s+", "", text):
            score += 12.0
        for term in terms:
            # 英文/数字词按 token 边界判断：卡里写 `utf-16le` 时要认 `utf16le`，
            # 但不能让 `wer` 因为出现在 `powershell` 里而算命中。中文词仍用子串。
            hit = scoring.alnum_hit(term, text) if ALNUM_TERM.fullmatch(term) else (1.0 if term in text else 0.0)
            if hit <= 0:
                continue
            weight = min(len(term), 8) ** 1.35 * hit
            score += weight
            alias_hit = scoring.alnum_hit(term, aliases) if ALNUM_TERM.fullmatch(term) else (1.0 if term in aliases else 0.0)
            if alias_hit > 0:
                score += weight * 3.0
            title_hit = scoring.alnum_hit(term, title) if ALNUM_TERM.fullmatch(term) else (1.0 if term in title else 0.0)
            if title_hit > 0:
                score += weight * 1.5
        return score

    @staticmethod
    def strong_evidence(query: str, terms: list[str], text: str) -> bool:
        """卡里命中的词是"强证据"还是长句滑窗切出的碎片。

        强证据：查询整串出现在卡里；或命中英文/数字整 token；或命中来自长度<=5的中文连续段
        （口语关键词，如"脱壳 加壳"）。弱证据：长句切出的 2-4 字碎片，单靠它不能证明相关。
        """
        folded = re.sub(r"\s+", "", query.lower())
        if len(folded) >= 2 and folded in re.sub(r"\s+", "", text):
            return True
        short_runs = [run for run in CN_RUN.findall(query.lower()) if len(run) <= 5]
        for term in terms:
            if ALNUM_TERM.fullmatch(term):
                if scoring.alnum_hit(term, text) > 0:
                    return True
                continue
            if term not in text:
                continue
            if any(term in run for run in short_runs):
                return True
        return False

    def _semantic_scores(self, rows: list[sqlite3.Row], query: str, warnings: list[str]) -> list[float]:
        """逐卡语义分：512 维点积在块内取 max。取不到向量时返回全 0 并记一条 warning。

        检索和域外闸门（审计 P0-1）都要用这个分数，抽出来避免同一查询重复载模型两次。
        """
        semantic = [0.0] * len(rows)
        try:
            model = self.load_model(offline=True)
            # 不给查询加指令前缀：库内文档向量也不带前缀，加了会把查询推出文档分布。
            # 实测（experiments/retrieval-bench）去前缀后正确卡语义分 89 升 0 降，最低 0.4973。
            query_vector = self.vectors(model.query_embed([query]))[0]
            import numpy as np
            valid = []
            chunk_vectors = []
            for i, row in enumerate(rows):
                if row["embedding"] is None:
                    continue
                vector = np.frombuffer(row["embedding"], dtype=np.float32)
                if vector.size and vector.size % query_vector.size == 0:
                    chunk_vectors.append(vector.reshape(-1, query_vector.size))
                    valid.append(i)
            for i, chunks in zip(valid, chunk_vectors):
                semantic[i] = float(np.max(chunks @ query_vector))
        except Exception as exc:
            warnings.append(f"语义检索失败，已降级为关键词: {exc}")
        return semantic

    def search(self, query: str, limit: int = 3, use_vector: bool = True, auto_index: bool = True) -> tuple[list[dict], list[str]]:
        # 类型守卫：None / int / list 会抛未包装的 AttributeError（'int' object has no attribute 'strip'），
        # 调用方（CLI、Skill、子进程）拿到的是崩溃栈而不是"检索词为空"这类可处理错误。
        if not isinstance(query, str):
            raise KnowledgeError(f"检索词必须是字符串，实际是 {type(query).__name__}")
        # limit 也必须提前校验：非整数（2.9 / "3" / None）原本抛
        # TypeError: slice indices must be integers，属于未包装异常。
        if not isinstance(limit, int) or isinstance(limit, bool):
            raise KnowledgeError(f"limit 必须是整数，实际是 {type(limit).__name__}")
        query = query.strip()
        if not query:
            raise KnowledgeError("检索词为空")
        warnings: list[str] = []
        if auto_index:
            warnings.extend(self.ensure_index(use_vector=use_vector))
        con = None
        try:
            con = sqlite3.connect(self.db_path)
            con.row_factory = sqlite3.Row
            rows = con.execute("SELECT * FROM notes").fetchall()
        except sqlite3.Error as exc:
            raise KnowledgeError(f"索引读取失败，请运行 rebuild: {exc}") from exc
        finally:
            if con is not None:
                con.close()
        if not rows:
            return [], warnings
        texts = [note_text(row).lower() for row in rows]
        terms = self.discriminative_terms(lexical_terms(query), texts)
        raw_lexical = [self.lexical_score(row, query, terms, texts[i]) for i, row in enumerate(rows)]
        units = scoring.query_units(query)
        cover = [scoring.coverage(units, text) for text in texts]
        semantic = [0.0] * len(rows)
        # 审计 P0-1：域外闸门只按字面证据判（scoring.out_of_scope），语义分不再参与否决，
        # 因此先过闸门再算语义，域外查询省掉一次模型计算。
        if scoring.out_of_scope(units, texts):
            return [], warnings
        semantic = [0.0] * len(rows)
        if use_vector:
            semantic = self._semantic_scores(rows, query, warnings)
        strong = [self.strong_evidence(query, terms, texts[i]) for i in range(len(rows))]
        # 字段位置只在覆盖度饱和时做同分裁决（见 scoring.field_hit 的实测注释）。
        # aliases 只取别名与标签，不含标题，避免标题命中被重复计一次。
        field = [scoring.field_hit(units, str(row["title"] or "").lower(),
                                   (field_names(row, "aliases") + "\n" + field_names(row, "tags")).lower())
                 for row in rows]
        cov_min = self.coverage_min
        w_cov = self.coverage_weight
        threshold = self.semantic_min
        min_lex = self.lexical_min
        weak_min = self.weak_min
        # 没有可用向量时（离线降级、首次未建索引）语义分全为 0：弱证据门槛和语义通道都会失效，
        # 此时只剩"覆盖度 + 强证据"这一条通道，关键词检索仍然可用。
        if not any(score > 0 for score in semantic):
            weak_min = 0.0
        results = self._rank(rows, raw_lexical, cover, semantic, strong, field, threshold, min_lex,
                             cov_min, weak_min, w_cov, units)
        results.sort(key=lambda item: item["score"], reverse=True)
        # limit 必须显式夹到 >=0：Python 的 results[:-1] 会静默丢掉最后一条并返回其余，
        # 调用方传 -1 时既没报错也没拿到"空"，属于隐蔽的语义错误。类型校验已在函数开头完成。
        return results[:max(0, limit)], list(dict.fromkeys(warnings))

    def _rank(self, rows: list[sqlite3.Row], raw_lexical: list[float], cover: list[float],
              semantic: list[float], strong: list[bool], field: list[int], threshold: float,
              min_lex: float, cov_min: float, weak_min: float, w_cov: float,
              units: list[str] | None = None) -> list[dict]:
        # 损坏或非有限向量会产生 NaN 分数：NaN 参与比较恒为假，会绕过门槛并让 JSON 输出非法。
        lexical = [score if math.isfinite(score) and score >= min_lex else 0.0 for score in raw_lexical]
        semantic = [score if math.isfinite(score) and score > 0 else 0.0 for score in semantic]
        cover = [score if math.isfinite(score) and score >= 0 else 0.0 for score in cover]
        coverage_ok, semantic_ok = scoring.admit(cover, semantic, strong, cov_min, weak_min, threshold)
        coverage_ok = [ok and lexical[i] > 0 for i, ok in enumerate(coverage_ok)]
        passed = [a or b for a, b in zip(coverage_ok, semantic_ok)]
        # 审计 P1-2：词法强度按 0.05 权重并入排序分（方案与扫描见 scoring.blend）。
        blended = scoring.blend(cover, semantic, passed, w_cov, lexical)
        # 覆盖度饱和（所有候选都 1.0）时 blend 只剩语义分，字段位置差异被丢掉：
        # 单 token 查询里标题命中与正文偶然提及同分。只在饱和时加 0.02×字段分，
        # 实测 13 条单 token 查询首位 8/13→10/13，主基准与误命中零变化。
        blended = [score + FIELD_BONUS * field[i] if passed[i] and cover[i] >= scoring.SATURATED else score
                   for i, score in enumerate(blended)]
        results = []
        for i, row in enumerate(rows):
            if not passed[i]:
                continue
            matches = []
            if coverage_ok[i]:
                matches.append("关键词覆盖")
            if semantic_ok[i]:
                matches.append("语义")
            results.append({
                "id": row["id"], "title": row["title"], "category": row["category"],
                "summary": row["summary"], "aliases": field_list(row, "aliases"),
                "status": row["status"], "updated": row["updated"], "path": str(self.root / row["path"]),
                "score": round(blended[i], 6), "semantic": round(semantic[i], 4),
                "coverage": round(cover[i], 4), "lexical": round(lexical[i], 3),
                "match": "+".join(matches), "type": note_type(row),
                # 可解释检索：match 保持原中文字符串（前端 chip 契约不变），
                # match_type 给机器可读通道，match_score 就是排序分，snippet 是命中上下文。
                "match_type": "both" if coverage_ok[i] and semantic_ok[i] else ("semantic" if semantic_ok[i] else "lexical"),
                "match_score": round(blended[i], 4),
                "snippet": make_snippet(row, units or []),
            })
        return results

    def review_daily(self, limit: int = 3, day: str | None = None) -> dict:
        """今日回看：按天稳定抽样，优先"7 天没动过 / 待复测"的卡。

        只读：不建索引、不写状态、不记活动日志；同一天同一库多次调用结果完全一致
        （并列分用 sha256(日期:卡片id) 做确定性打散，换一天才轮换）。不重复返回同一张卡。
        """
        if not isinstance(limit, int) or isinstance(limit, bool):
            raise KnowledgeError(f"limit 必须是整数，实际是 {type(limit).__name__}")
        if day is not None and not isinstance(day, str):
            raise KnowledgeError(f"day 必须是 YYYY-MM-DD 字符串，实际是 {type(day).__name__}")
        today = parse_day(day) if day else date.today()
        limit = max(0, min(limit, 20))
        ranked: list[tuple[int, str, dict, Path]] = []
        for path, note in self.collect(strict=False):
            idle = (today - parse_day(note["updated"], today)).days
            # 复习次数不可得（活动日志不逐卡记录），用"距上次更新天数"当代理：
            # 越久没碰 = 越该回看；needs-retest/draft 状态再加权。
            priority = min(max(idle, 0), 90) + REVIEW_STATUS_BONUS.get(note["status"], 0)
            seed = hashlib.sha256(f"{today.isoformat()}:{note['id']}".encode("utf-8")).hexdigest()
            ranked.append((-priority, seed, note, path))
        ranked.sort(key=lambda item: (item[0], item[1]))
        cards = [{
            "id": note["id"], "title": note["title"], "category": note["category"],
            "type": note_type(note), "status": note["status"], "summary": note["summary"],
            "updated": note["updated"], "path": path.relative_to(self.root).as_posix(),
            "idle_days": max(0, (today - parse_day(note["updated"], today)).days),
        } for _, _, note, path in ranked[:limit]]
        return {"day": today.isoformat(), "limit": limit, "total": len(ranked), "cards": cards}

    def show(self, note_id: str) -> tuple[Path, str]:
        # 非字符串（None / int / list）原本抛 AttributeError: 'NoneType' object has no attribute 'lower'，
        # 属于未包装异常；这里统一成可处理的 KnowledgeError。
        if not isinstance(note_id, str):
            raise KnowledgeError(f"卡片 id 必须是字符串，实际是 {type(note_id).__name__}")
        for path, note in self.collect(strict=False):
            if note["id"] == note_id.lower() or path.relative_to(self.root).as_posix() == note_id:
                return path, note["raw"]
        raise KnowledgeError(f"找不到经验卡: {note_id}")

    def add(self, source: Path, update: bool = False, use_vector: bool = True) -> Path:
        self.prepare()
        note = read_note(source)
        check_sensitive_cached(note)
        destination = self.notes_dir / note["category"] / f"{note['id']}.md"
        # 审计 P1-1：向量在锁外算。模型冷启动 1–3s、单次 embed 几十毫秒，以前全在写锁里，
        # 8 线程时后到的线程只能排队等锁。算失败就返回空，_rebuild 仍走原来的报错/降级路径。
        precomputed = self._precompute_vectors(note) if use_vector else {}
        dest_key = os.path.normcase(os.fspath(destination))
        try:
            with self.write_lock():
                destination.parent.mkdir(parents=True, exist_ok=True)
                warnings: list[str] = []
                notes = self.collect(strict=False, warnings=warnings)
                duplicates = [(path, old) for path, old in notes
                              if old["id"] == note["id"] and os.path.normcase(os.fspath(path)) != dest_key]
                if duplicates:
                    raise KnowledgeError(f"id {note['id']} 已存在于 {duplicates[0][0]}；先整理旧卡，避免同 id 多份副本")
                unchanged = destination.exists() and destination.read_text(encoding="utf-8-sig") == note["raw"]
                if destination.exists() and not update and not unchanged:
                    raise KnowledgeError(f"经验卡已存在: {destination}；确认更新时使用 --update")
                if update and not destination.exists():
                    raise KnowledgeError(f"要更新的经验卡不存在: {destination}")
                if not unchanged:
                    if destination.exists():
                        backup = self.root / "backups" / "notes" / now_stamp() / destination.relative_to(self.root)
                        backup.parent.mkdir(parents=True, exist_ok=True)
                        shutil.copy2(destination, backup)
                    temp = temporary_path(destination)
                    try:
                        shutil.copyfile(source, temp)
                        os.replace(temp, destination)
                    finally:
                        if temp.exists():
                            temp.unlink()
                # P1：把刚写入/确认的这张卡按当前 stat 签名放进缓存；_rebuild 传了 notes 不会
                # 整库作废，下一次 collect 就只需 stat 一下、不必重读解析这张卡。
                self._cache_put(destination, note)
                # 锁已持有，卡片目录不会再被别人改动：用这次 collect 的结果加上刚写入的这张卡，
                # 直接交给 _rebuild，省掉锁内第二次全库 collect（260 张卡 ≈ 70ms）。
                notes = [(path, old) for path, old in notes if os.path.normcase(os.fspath(path)) != dest_key]
                notes.append((destination, note))
                notes.sort(key=lambda item: item[0])
                try:
                    result = self._rebuild(use_vector=use_vector, strict=False, notes=notes,
                                           precomputed=precomputed, warnings=warnings)
                except Exception as exc:
                    raise KnowledgeError(f"Markdown 已保存于 {destination}，但索引待补；请运行 reindex。原因: {exc}") from exc
        except FileLockTimeout as exc:
            raise KnowledgeError("另一个进程正在写入；等待30秒后仍忙，请稍后重试") from exc
        except OSError as exc:
            raise KnowledgeError(f"写入经验卡失败 {destination}: {exc}") from exc
        print(f"已写入: {destination}")
        print(f"索引: {result['notes']} 张卡片，{result['vectors']} 条向量")
        if result["warning"]:
            print(f"警告: {result['warning']}；关键词检索仍可用", file=sys.stderr)
        return destination

    def stats(self) -> dict:
        """只读统计：绝不触发重建（审计 P1-1）。

        旧实现先 `ensure_index(use_vector=False)`，改过 chunk 参数后那一步会真的按新分块
        重建索引、把所有 embedding 写成 NULL——"看一眼统计"就能把 58 条向量清空。
        现在只读索引和 Markdown，把"该不该重建"用 index_stale / pending_vectors 报出来，
        真重建只发生在 reindex 或显式 add。

        O2：`notes` 是 Markdown 真源条数（直接改/增 md 未 reindex 也立即正确）；
        `index_notes`/`index_vectors` 是索引实际值；两者不一致或指纹变化即 index_stale。
        """
        warnings: list[str] = []
        notes = self.collect(strict=False, warnings=warnings)
        result = {"notes": len(notes), "vectors": 0, "pending_vectors": 0,
                  "index_notes": 0, "index_vectors": 0, "index_stale": True,
                  "model": self.config["model"], "categories": {}, "root": str(self.root),
                  "warnings": warnings}
        if not self.db_path.exists():
            warnings.append("索引尚未建立；运行 reindex 建立")
            result["warnings"] = list(dict.fromkeys(warnings))
            return result
        con = None
        try:
            con = sqlite3.connect(self.db_path)
            con.row_factory = sqlite3.Row
            total = con.execute("SELECT COUNT(*) FROM notes").fetchone()[0]
            vectors = con.execute("SELECT COUNT(*) FROM notes WHERE embedding IS NOT NULL").fetchone()[0]
            categories = dict(con.execute("SELECT category, COUNT(*) FROM notes GROUP BY category ORDER BY category"))
            meta = dict(con.execute("SELECT key, value FROM meta WHERE key IN ('fingerprint','model','embedding_version','chunk_chars','chunks_sha256')"))
            chunk_mismatch = (meta.get("chunk_chars") != str(self.chunk_chars)
                              or meta.get("chunks_sha256") != embedding_chunks_sha256())
            # 只比指纹、不逐行投影：指纹覆盖了笔记内容与路径，读路径上够用且不碰写锁。
            stale = (chunk_mismatch or total != len(notes)
                     or meta.get("fingerprint") != self.fingerprint(notes)
                     or meta.get("model") != self.config["model"]
                     or meta.get("embedding_version") != EMBEDDING_VERSION)
            if stale:
                warnings.append("索引与笔记或分块参数不一致；运行 reindex 重建（stats 不会改写索引）")
            if chunk_mismatch:
                warnings.append(f"向量分块参数已变为 {self.chunk_chars}；运行 reindex 重算向量")
            result.update({"notes": len(notes), "vectors": vectors,
                           "pending_vectors": total - vectors,
                           "index_notes": total, "index_vectors": vectors,
                           "index_stale": stale, "categories": categories})
        except (sqlite3.Error, OSError) as exc:
            warnings.append(f"索引无法读取，请运行 reindex: {exc}")
        finally:
            if con is not None:
                con.close()
        result["warnings"] = list(dict.fromkeys(warnings))
        return result

    def backup(self, validate: bool = True) -> Path:
        self.prepare()
        try:
            with self.write_lock():
                return self._backup(validate=validate)
        except FileLockTimeout as exc:
            raise KnowledgeError("另一个进程正在写入，备份尚未执行；请稍后重试") from exc

    def _backup(self, validate: bool = True) -> Path:
        if validate:
            self.collect(strict=True)  # 常规备份拒绝坏卡、重复 id 和疑似秘密。
        target = self.root / "backups" / f"knowledge-{now_stamp()}.zip"
        include = ["notes", "app", "templates", "tests"]
        file_meta = {}
        with zipfile.ZipFile(target, "w", zipfile.ZIP_DEFLATED) as archive:
            for name in include:
                base = self.root / name
                if base.exists():
                    for path in base.rglob("*"):
                        if path.is_file() and "__pycache__" not in path.parts:
                            relative = path.relative_to(self.root).as_posix()
                            data = path.read_bytes()
                            archive.writestr(relative, data)
                            if name in {"notes", "templates"}:
                                file_meta[relative] = {"modified_ns": path.stat().st_mtime_ns, "sha256": hashlib.sha256(data).hexdigest()}
            for name in ("config.json", "README.md", "知识库.cmd", "恢复.cmd"):
                path = self.root / name
                if path.exists():
                    archive.writestr(name, path.read_bytes())
            note_meta = {name: value for name, value in file_meta.items() if name.startswith("notes/")}
            archive.writestr("manifest.json", json.dumps({"created": datetime.now().isoformat(), "model": self.config["model"], "kind": "data-backup; runtime/model/index excluded; restore imports notes/templates only", "files": file_meta, "notes": note_meta}, ensure_ascii=False, indent=2))
        return target

    @staticmethod
    def _manifest_files(manifest) -> dict[str, dict]:
        """把 manifest 归一化成 {包内相对路径: 元数据dict}。

        P0-4：只接受对象或对象数组；结构不合法一律拒绝，绝不静默兜底为 {} 跳过校验。
        """
        if isinstance(manifest, dict):
            raw = manifest.get("files")
            if raw is None:
                raw = manifest.get("notes")
            if raw is None:
                raw = {}
            if not isinstance(raw, dict):
                raise KnowledgeError("备份 manifest.json 的 files 必须是对象（路径→元数据），拒绝恢复")
            files: dict[str, dict] = {}
            for key, value in raw.items():
                if not isinstance(value, dict):
                    raise KnowledgeError(f"备份 manifest.json 条目必须是对象，拒绝恢复: {key}")
                files[key] = value
            return files
        if isinstance(manifest, list):
            if not manifest:
                raise KnowledgeError("备份 manifest.json 是空数组，缺少文件校验信息，拒绝恢复")
            files = {}
            for item in manifest:
                if not isinstance(item, dict):
                    raise KnowledgeError("备份 manifest.json 数组元素必须是对象，拒绝恢复")
                path = item.get("path") or item.get("name") or item.get("filename")
                if not isinstance(path, str) or not path:
                    raise KnowledgeError("备份 manifest.json 数组条目缺少 path/name，拒绝恢复")
                files[path] = item
            return files
        raise KnowledgeError("备份 manifest.json 必须是对象或对象数组，拒绝恢复")

    @staticmethod
    def _public_restore_message(message: str, *roots: Path) -> str:
        """把错误消息里的绝对目录前缀换成包内相对路径，日志仍保留原文。"""
        text = str(message)
        for root in sorted((str(r) for r in roots), key=len, reverse=True):
            for variant in (root, root.replace("\\", "/")):
                text = text.replace(variant + "\\", "").replace(variant + "/", "").replace(variant, "")
        return text.replace("\\", "/").lstrip("/")

    def restore_backup(self, source: Path, use_vector: bool = True, prefer_backup: bool = False) -> dict:
        # 进程内写互斥：并发 restore/import（ThreadingHTTPServer 多线程）会互撞目录
        # rename/mkdir。整个恢复流程——含 prepare()、staging 解包、合并、备份、切换、
        # 重建——统一纳入可重入 _PROCESS_WRITE_LOCK，彻底消除 prepare() 与 safe_rename
        # 的目录竞态（WinError 183 → 500）。RLock 可重入，内部再取同一把锁安全。
        with _PROCESS_WRITE_LOCK:
            return self._restore_backup_locked(source, use_vector, prefer_backup)

    def _restore_backup_locked(self, source: Path, use_vector: bool = True, prefer_backup: bool = False) -> dict:
        source = source.resolve()
        if not source.is_file():
            raise KnowledgeError(f"备份文件不存在: {source.name}")
        try:
            self.prepare()
        except OSError as exc:
            raise KnowledgeError(f"准备恢复目录失败: {exc}") from exc
        staging = Path(tempfile.mkdtemp(prefix="restore-", dir=self.root / "backups"))
        imported = staging / "imported"
        merged = staging / "merged"
        allowed = {"notes", "templates", "app", "tests", "config.json", "README.md", "知识库.cmd", "恢复.cmd", "manifest.json", "MANIFEST.json"}
        copied = 0
        skipped_code = False
        imported_casefold: dict[str, str] = {}
        imported_root = imported.resolve()
        try:
            with zipfile.ZipFile(source) as archive:
                members = archive.infolist()
                if len(members) > 5000:
                    raise KnowledgeError("备份条目过多，拒绝恢复")
                if sum(info.file_size for info in members) > 200 * 1024 * 1024:
                    raise KnowledgeError("备份解压后超过200MB，拒绝恢复")
                names = [info.filename for info in members if not info.is_dir()]
                if len(names) != len(set(names)):
                    raise KnowledgeError("备份包含重复路径，拒绝恢复")
                # 审计 P1-3：空包 / 只有目录 / 没有 manifest 的包以前会一路走到
                # restored_files=0 并"成功"返回，用户拿错包会以为已经恢复。这里在动手
                # 之前就拒绝：包内一个文件都没有、或没有 manifest.json，都不是本工具产出的备份。
                if not names:
                    raise KnowledgeError(f"备份包是空的（0 个文件），拒绝恢复: {source.name}")
                # 兼容大小写：本工具导出写小写 manifest.json；也接受旧版大写 MANIFEST.json。
                manifest_name = next(
                    (n for n in names
                     if len(PurePosixPath(n).parts) == 1 and PurePosixPath(n).name.lower() == "manifest.json"),
                    None)
                if manifest_name is None:
                    raise KnowledgeError(
                        f"备份包缺少 manifest.json，无法确认内容与完整性，拒绝恢复: {source.name}")
                try:
                    manifest = json.loads(archive.read(manifest_name))
                except (json.JSONDecodeError, UnicodeDecodeError, RecursionError) as exc:
                    raise KnowledgeError(f"备份 manifest.json 不是合法 JSON，拒绝恢复: {exc}") from exc
                # 审计 P0-4：manifest 必须是对象或对象数组；`[]` / `[1,2,3]` / 字符串之类的
                # 类型混淆以前会被 `manifest_files={}` 兜底从而跳过 sha，等于接受任意未校验内容。
                # 这里严格区分：结构不对直接拒绝；每个被导入的文件都必须带 sha256 并逐字节校验。
                manifest_files = self._manifest_files(manifest)
                for info in members:
                    name = PurePosixPath(info.filename)
                    if name.is_absolute() or ".." in name.parts or not name.parts or name.parts[0] not in allowed:
                        raise KnowledgeError(f"备份包含不允许的路径: {info.filename}")
                    if os.name == "nt" and any(":" in part or "\\" in part for part in name.parts):
                        raise KnowledgeError(f"备份包含Windows驱动器或数据流路径: {info.filename}")
                    if info.is_dir():
                        continue
                    if name.parts[0] not in {"notes", "templates"}:
                        # manifest.json 是备份自带的账本，不属于"被跳过的代码/配置"；
                        # 否则任何纯卡片备份都会谎报 code_config_untouched=True。
                        if name.parts[0].lower() != "manifest.json":
                            skipped_code = True
                        continue
                    relative_name = name.as_posix()
                    folded = relative_name.casefold()
                    if folded in imported_casefold:
                        raise KnowledgeError(f"备份包含大小写冲突路径: {imported_casefold[folded]} / {relative_name}")
                    imported_casefold[folded] = relative_name
                    target = imported.joinpath(*name.parts).resolve()
                    if not target.is_relative_to(imported_root):
                        raise KnowledgeError(f"备份路径越出恢复目录: {info.filename}")
                    target.parent.mkdir(parents=True, exist_ok=True)
                    with archive.open(info) as src, target.open("wb") as dst:
                        shutil.copyfileobj(src, dst)
                    meta = manifest_files.get(name.as_posix())
                    if not isinstance(meta, dict):
                        raise KnowledgeError(f"备份 manifest 缺少条目，无法校验完整性，拒绝恢复: {name.as_posix()}")
                    expected = meta.get("sha256")
                    if not isinstance(expected, str) or not expected:
                        raise KnowledgeError(f"备份 manifest 缺少 sha256，无法校验完整性，拒绝恢复: {name.as_posix()}")
                    if hashlib.sha256(target.read_bytes()).hexdigest() != expected:
                        raise KnowledgeError(f"备份文件校验失败: {name.as_posix()}")
                    copied += 1
            # 审计 P1-3 续：包里有 manifest 但没有任何 notes/templates 条目时，restored_files 会是 0，
            # 以前同样静默返回成功。此刻只写了 staging，活库一个字节都没动，直接拒绝即可。
            if copied == 0:
                raise KnowledgeError(
                    f"备份包里没有可恢复的 notes/templates 文件（restored_files=0），拒绝恢复: {source.name}")
            # ZIP 校验在锁外完成；从读取现有库开始，合并、预校验、备份、切换和重建必须在同一写锁内。
            try:
                with self.write_lock(), _PROCESS_WRITE_LOCK:
                    kept_newer = 0
                    live_casefold = {
                        path.relative_to(self.root).as_posix().casefold(): path.relative_to(self.root).as_posix()
                        for area in ("notes", "templates") if (self.root / area).exists()
                        for path in (self.root / area).rglob("*") if path.is_file()
                    }
                    for folded, relative in imported_casefold.items():
                        existing = live_casefold.get(folded)
                        if existing and existing != relative:
                            raise KnowledgeError(f"备份与现有库存在大小写冲突路径: {existing} / {relative}")
                    for area in ("notes", "templates"):
                        if (self.root / area).exists():
                            shutil.copytree(self.root / area, merged / area, dirs_exist_ok=True)
                        source_area = imported / area
                        if not source_area.exists():
                            continue
                        for path in source_area.rglob("*"):
                            if not path.is_file():
                                continue
                            relative = path.relative_to(imported).as_posix()
                            destination = merged / relative
                            if area == "notes" and destination.exists() and not prefer_backup:
                                backup_time = manifest_files.get(relative, {}).get("modified_ns", 0)
                                # modified_ns 是外部数据：写成字符串/None 时和 int 比较会抛 TypeError。
                                if not isinstance(backup_time, int) or isinstance(backup_time, bool):
                                    backup_time = 0
                                if destination.stat().st_mtime_ns > backup_time:
                                    conflict = self.root / "backups" / "restore-conflicts" / now_stamp() / relative
                                    conflict.parent.mkdir(parents=True, exist_ok=True)
                                    shutil.copy2(destination, conflict)
                                    kept_newer += 1
                                    continue
                            if area == "templates" and destination.exists() and destination.read_bytes() != path.read_bytes():
                                conflict = self.root / "backups" / "restore-conflicts" / now_stamp() / relative
                                conflict.parent.mkdir(parents=True, exist_ok=True)
                                shutil.copy2(destination, conflict)
                            destination.parent.mkdir(parents=True, exist_ok=True)
                            shutil.copyfile(path, destination)
                    try:
                        KnowledgeBase(merged).collect(strict=True)
                    except KnowledgeError as exc:
                        # 审计 P0-3：collect 的报错会拼上 staging/merged 的绝对路径，
                        # 转成相对包内路径再抛出，避免错误体泄露本机目录结构。
                        raise KnowledgeError(
                            self._public_restore_message(str(exc), merged, imported, staging)) from exc
                    before = self._backup(validate=False)
                    rollback = staging / "rollback"
                    rollback.mkdir()
                    swapped: list[tuple[Path, Path]] = []
                    try:
                        for area in ("notes", "templates"):
                            live, old, new = self.root / area, rollback / area, merged / area
                            if live.exists():
                                safe_rename(live, old)
                            swapped.append((live, old))
                            if new.exists():
                                safe_rename(new, live)
                            else:
                                live.mkdir(parents=True, exist_ok=True)
                        result = self._rebuild(use_vector=use_vector, strict=True)
                    except Exception as exc:
                        for live, old in reversed(swapped):
                            if live.exists():
                                shutil.rmtree(live, ignore_errors=True)
                            if old.exists():
                                safe_rename(old, live)
                        if isinstance(exc, OSError):
                            raise KnowledgeError(f"恢复切换失败，原数据已回滚: {exc}") from exc
                        raise
            except FileLockTimeout as exc:
                raise KnowledgeError("另一个进程正在写入，恢复尚未执行；请稍后重试") from exc
            return {"restored_files": copied, "data_only": True, "newer_live_cards_kept": kept_newer,
                    "prefer_backup": prefer_backup, "code_config_untouched": skipped_code,
                    "pre_restore_backup": str(before), "index": result}
        except KnowledgeError:
            raise
        except (zipfile.BadZipFile, zlib.error, EOFError, NotImplementedError) as exc:
            # 损坏的中央目录 / 非法压缩数据 / 不支持的压缩方式：都是坏包，不是编程错误。
            raise KnowledgeError("压缩包损坏或已加密，无法导入，请确认文件完整后重试") from exc
        except RuntimeError as exc:
            # 加密 zip 在 archive.read() 时抛 RuntimeError("File ... is encrypted")。
            if "encrypt" in str(exc).lower():
                raise KnowledgeError("压缩包损坏或已加密，无法导入，请确认文件完整后重试") from exc
            raise
        finally:
            shutil.rmtree(staging, ignore_errors=True)

    def global_block(self) -> str:
        command = self.root / "知识库.cmd"
        return f"""{BEGIN}
## 跨项目经验库（受管段）
- 非琐碎任务开始时加载 `knowledge-first` Skill，用用户大白话＋技术关键词检索旧经验；其他任务 Skill 照常使用。闲聊、追问和一步操作跳过。
- 只读最相关的1–2张卡，核对版本、环境和限制；无可靠匹配就继续主任务，不反复搜索。CLI：`& \"{command}\" search \"<当前任务描述>\" --limit 3`。
- 任务收尾先更新 `PROJECT-MEMORY.md`，再按 Skill 自动做经验沉淀检查：候选草稿→同义去重→反驳审查→证据分级；符合跨项目价值门槛才入全局，纯项目决策和未验证猜测留在项目或候选。
- 真实密钥、Cookie、个人敏感数据不入库；保留拒绝/合并理由，避免重复误收。Markdown 是真源，索引损坏可重建，经验库故障不阻塞主任务。
{END}"""

    @staticmethod
    def managed_block_spans(lines: list[str]) -> list[tuple[int, int]]:
        """定位受管块（只认独占一行的标记行），返回 [(起始行号, 结束行号), ...]。

        真实故障：旧实现用正则 `BEGIN.*?END` 找块。当文件里有 BEGIN 却没有 END（手改、
        编辑器截断、写到一半断电）时正则匹配不到，于是走"追加新块"分支——文件里从此
        有两个 BEGIN，doctor 的"唯一且完整"检查永久 FAIL，而且每跑一次 register 再多一个，
        永远不会自愈。这里改成行级扫描：标记不配对就报错（这是用户的全局规则文件，
        宁可拒绝也不猜）；配对了但出现多个块，由调用方保留第一个、删掉多余的（自愈）。
        """
        begins = [i for i, line in enumerate(lines) if line.strip() == BEGIN]
        ends = [i for i, line in enumerate(lines) if line.strip() == END]
        if not begins and not ends:
            return []
        if len(begins) != len(ends):
            raise KnowledgeError(
                f"全局规则文件里的受管标记不配对（BEGIN {len(begins)} 个，END {len(ends)} 个）；"
                f"请手工删掉多余的标记行后重试。标记：{BEGIN} / {END}")
        spans = []
        for begin, end in zip(begins, ends):
            if end < begin:
                raise KnowledgeError(
                    f"全局规则文件里 END（第 {end + 1} 行）出现在 BEGIN（第 {begin + 1} 行）之前；"
                    f"请手工修正后重试")
            spans.append((begin, end))
        return spans

    def register(self, agents_path: Path | None = None, skill_path: Path | None = None) -> None:
        source = self.root / "app" / "SKILL.md"
        if not source.exists():
            raise KnowledgeError(f"缺少 Skill 源文件: {source}")
        skill_path = skill_path or Path.home() / ".agents" / "skills" / "knowledge-first" / "SKILL.md"
        content = source.read_text(encoding="utf-8").replace("{{KNOWLEDGE_ROOT}}", str(self.root))
        agents_path = agents_path or Path.home() / ".dsh" / "AGENTS.md"
        original_bytes = agents_path.read_bytes() if agents_path.exists() else b""
        # 用户文件带 BOM 时要原样带回去：否则 register 一次就把别人的文件编码特征改掉，
        # 有些编辑器/工具（以及 diff 工具）会因此认为整个文件都变了。
        has_bom = original_bytes.startswith(b"\xef\xbb\xbf")
        original = original_bytes.decode("utf-8-sig") if original_bytes else ""
        block = self.global_block()
        lines = original.split("\n")
        spans = self.managed_block_spans(lines)
        if not spans:
            head = original.rstrip()
            updated = head + ("\n\n" if head.strip() else "") + block + "\n"
        else:
            # 从后往前删多余块，再替换第一个块，行号才不会被前面的删除打乱。
            for begin, end in reversed(spans[1:]):
                del lines[begin:end + 1]
            begin, end = spans[0]
            # 块外内容逐行原样保留，连空行位置都不动：用户可能靠空行分隔自己的规则段落，
            # 而 doctor 会逐字比对 global_block()，多一个空行就报 FAIL。
            updated = "\n".join(lines[:begin] + block.split("\n") + lines[end + 1:])
        registration_path = self.root / "index" / "registration.json"
        registration = {"root": str(self.root), "skill_path": str(skill_path), "agents_path": str(agents_path),
                        "skill_sha256": hashlib.sha256(content.encode("utf-8")).hexdigest(),
                        "global_block_sha256": hashlib.sha256(block.encode("utf-8")).hexdigest()}
        writes = [(skill_path, content)]
        if updated != original:
            # 原文件带 BOM 就把 BOM 带回去（`utf-8-sig` 读掉的是 BOM，写回时得自己补）。
            writes.append((agents_path, updated, has_bom))
        writes.append((registration_path, json.dumps(registration, ensure_ascii=False, indent=2)))
        snapshots = {entry[0]: entry[0].read_bytes() if entry[0].exists() else None for entry in writes}
        if agents_path.exists() and updated != original:
            backup = self.root / "backups" / f"AGENTS-{now_stamp()}.md"
            shutil.copy2(agents_path, backup)
        try:
            for entry in writes:
                path, value = entry[0], entry[1]
                if len(entry) > 2 and entry[2]:
                    atomic_write_bytes(path, value.encode("utf-8-sig"))
                else:
                    atomic_write_text(path, value)
        except Exception as exc:
            rollback_errors = []
            for path, previous in snapshots.items():
                try:
                    if previous is None:
                        if path.exists():
                            path.unlink()
                    else:
                        atomic_write_bytes(path, previous)
                except OSError as rollback_error:
                    rollback_errors.append(f"{path}: {rollback_error}")
            if rollback_errors:
                exc.add_note("部分回滚失败: " + "; ".join(rollback_errors))
            raise
        print(f"Skill: {skill_path}")
        print(f"全局规则: {agents_path}")

    def doctor(self, deep: bool = False, check_registry: bool = True) -> bool:
        # 注册校验读的是用户机器上的全局文件（~/.dsh/AGENTS.md、~/.agents/skills/...），
        # 它们会被别的会话改掉；做机械闸门时用 --no-registry 关掉，保证闸门只看本仓库状态。

        self.prepare()
        checks = []
        checks.append(("Python >= 3.10", sys.version_info >= (3, 10), sys.version.split()[0]))
        checks.append(("目录可写", self.root.is_dir() and os.access(self.root, os.W_OK), str(self.root)))
        try:
            notes = self.collect(strict=True)
            checks.append(("Markdown 解析", True, f"{len(notes)} 张"))
        except Exception as exc:
            notes = []
            checks.append(("Markdown 解析", False, str(exc)))
        skill_source = self.root / "app" / "SKILL.md"
        if check_registry and skill_source.exists() and (self.root == ROOT or (self.root / "index" / "registration.json").exists()):
            try:
                registration = load_json(self.root / "index" / "registration.json", {})
                registered_root = registration.get("root")
                if self.root != ROOT and (not registered_root or Path(registered_root).resolve() != self.root):
                    command = self.root / "知识库.cmd"
                    checks.append(("Skill 注册", False, f"当前副本尚未注册；运行 \"{command}\" register"))
                    checks.append(("全局受管规则", False, "当前副本尚未注册；先执行 register，再复查"))
                else:
                    skill_path = Path(registration.get("skill_path", str(Path.home() / ".agents" / "skills" / "knowledge-first" / "SKILL.md")))
                    agents_path = Path(registration.get("agents_path", str(Path.home() / ".dsh" / "AGENTS.md")))
                    expected_skill = skill_source.read_text(encoding="utf-8").replace("{{KNOWLEDGE_ROOT}}", str(self.root))
                    skill_ok = skill_path.is_file() and skill_path.read_text(encoding="utf-8-sig") == expected_skill
                    agents_text = agents_path.read_text(encoding="utf-8-sig") if agents_path.exists() else ""
                    # 必须按"独占一行的标记"计数，不能用 text.count(BEGIN)：用户在自己的规则里
                    # 顺口提到这个标记（例如写"不要手改 AI-KNOWLEDGE:BEGIN 这段"）时，子串计数
                    # 会变成 2，doctor 从此永久 FAIL，而文件其实完全正常。
                    try:
                        spans = self.managed_block_spans(agents_text.split("\n"))
                        agents_ok = len(spans) == 1 and self.global_block() in agents_text
                    except KnowledgeError:
                        agents_ok = False
                    checks.append(("Skill 已注册且完整", skill_ok, str(skill_path)))
                    checks.append(("全局受管规则唯一且完整", agents_ok, str(agents_path)))
            except Exception as exc:
                checks.append(("Skill/全局规则", False, str(exc)))
        if not self.db_path.exists() and not notes:
            checks.append(("SQLite 索引", True, "空库尚未初始化；未创建空数据库"))
        else:
            try:
                con = sqlite3.connect(self.db_path)
                con.row_factory = sqlite3.Row
                try:
                    integrity = con.execute("PRAGMA integrity_check").fetchone()[0]
                    count = con.execute("SELECT COUNT(*) FROM notes").fetchone()[0]
                    meta = dict(con.execute("SELECT key, value FROM meta"))
                    rows = {row["id"]: row for row in con.execute("SELECT * FROM notes")}
                    blobs = [row[0] for row in con.execute("SELECT embedding FROM notes WHERE embedding IS NOT NULL")]
                finally:
                    con.close()
                expected = self.fingerprint(notes)
                projection_ok = len(rows) == len(notes) and all(
                    note["id"] in rows and sqlite_projection_matches(note, path, self.root, rows[note["id"]])
                    for path, note in notes
                )
                same = integrity == "ok" and count == len(notes) and meta.get("fingerprint") == expected and projection_ok
                checks.append(("SQLite 完整性", integrity == "ok", integrity))
                checks.append(("索引与Markdown一致", same, f"{count} 张索引 / {len(notes)} 张卡片" + ("" if same else "；请运行 rebuild")))
                vector_meta_ok = (meta.get("model") == self.config["model"]
                                  and meta.get("embedding_version") == EMBEDDING_VERSION
                                  and meta.get("chunk_chars") == str(self.chunk_chars)
                                  and meta.get("chunks_sha256") == embedding_chunks_sha256())
                checks.append(("向量模型标记", vector_meta_ok, f"{meta.get('model', '-')} / v{meta.get('embedding_version', '-')} / chunk={meta.get('chunk_chars', '-')} / chunks={str(meta.get('chunks_sha256', '-'))[:12]}"))
                if blobs:
                    import numpy as np
                    dimensions = {int(np.frombuffer(blob, dtype=np.float32).size) for blob in blobs if len(blob) % 4 == 0}
                    valid = all(len(blob) % 4 == 0 and np.frombuffer(blob, dtype=np.float32).size > 0 and np.frombuffer(blob, dtype=np.float32).size % 512 == 0 and np.isfinite(np.frombuffer(blob, dtype=np.float32)).all() for blob in blobs)
                    checks.append(("向量数据", valid, f"{len(blobs)} 条；每卡维度/分块倍数 {sorted(dimensions)}"))
            except Exception as exc:
                checks.append(("SQLite 索引", False, str(exc)))
        try:
            import importlib.metadata as metadata, numpy, yaml
            checks.append(("运行依赖", True, f"numpy {numpy.__version__}; PyYAML {yaml.__version__}; fastembed {metadata.version('fastembed')}; onnxruntime {metadata.version('onnxruntime')}"))
        except Exception as exc:
            checks.append(("运行依赖", False, str(exc)))
        if deep:
            model_dir = self.root / "models" / "fastembed"
            checks.append(("本地模型缓存", model_dir.exists() and any(model_dir.rglob("*.onnx")), str(model_dir)))
            try:
                model = self.load_model(offline=True)
                vector = self.vectors(model.query_embed(["离线检索测试"]))[0]
                checks.append(("离线向量模型", vector.size == 512, f"维度 {vector.size}; local_files_only=True"))
                results, warnings = self.search("虚拟机里文件传不进去", limit=1, use_vector=True)
                expected = "reverse-vbox-offline-iso"
                has_seed = any(note["id"] == expected for _, note in self.collect())
                if has_seed:
                    checks.append(("自然语言检索", bool(results) and results[0]["id"] == expected, results[0]["title"] if results else "无结果"))
                unrelated, _ = self.search("红烧排骨怎么收汁", limit=1, use_vector=True)
                checks.append(("无关查询抑制", not unrelated, unrelated[0]["title"] if unrelated else "无误命中"))
            except Exception as exc:
                checks.append(("离线深度测试", False, str(exc)))
        ok = True
        for name, passed, detail in checks:
            if not passed:
                ok = False
            print(f"[{'PASS' if passed else 'FAIL'}] {name}: {detail}")
        return ok


def print_search(results: list[dict], warnings: list[str], as_json: bool) -> None:
    if as_json:
        print(json.dumps({"results": results, "warnings": warnings}, ensure_ascii=False, indent=2))
        return
    for warning in dict.fromkeys(warnings):
        print(f"警告: {warning}；本次使用可用检索通道", file=sys.stderr)
    if not results:
        print("未找到可靠匹配。可换用户原话/报错关键词再试一次；无需反复检索。")
        return
    for index, item in enumerate(results, 1):
        print(f"{index}. {item['title']}  [{item['id']}]")
        print(f"   匹配={item['match']} 语义={item['semantic']} 状态={item['status']} 更新={item['updated']}")
        print(f"   {item['summary']}")
        print(f"   读取: 知识库.cmd show {item['id']}")
        print(f"   路径: {item['path']}")


def main() -> int:
    parser = argparse.ArgumentParser(prog="知识库.cmd",
                                     description="通感 Syna · 本地跨项目经验库：Markdown + SQLite + 本地中文向量")
    parser.add_argument("command", choices=["add", "capture", "import-reviewed", "reindex", "rebuild", "search", "show", "stats", "doctor", "backup", "restore-backup", "download-model", "restore", "register"])
    parser.add_argument("value", nargs="?", help="检索词、经验卡 id 或 Markdown 文件")
    parser.add_argument("--file", dest="file_path")
    parser.add_argument("--update", action="store_true")
    parser.add_argument("--limit", type=int, default=3)
    parser.add_argument("--json", action="store_true")
    parser.add_argument("--no-vector", action="store_true")
    parser.add_argument("--prefer-backup", action="store_true", help="恢复时用备份版本覆盖较新的现有卡片")
    parser.add_argument("--no-auto-index", action="store_true")
    parser.add_argument("--project-memory", help="候选来源项目的PROJECT-MEMORY.md")
    parser.add_argument("--deep", action="store_true")
    parser.add_argument("--no-registry", action="store_true", help="跳过 ~/.dsh/AGENTS.md 与 Skill 的注册校验（机械闸门用）")
    parser.add_argument("--allow-degraded", action="store_true",
                        help="向量生成失败时允许建纯关键词索引（审计 P1-2：默认拒绝并保留旧索引）")
    args = parser.parse_args()
    kb = KnowledgeBase(ROOT)
    try:
        if args.command == "capture":
            source = Path(args.file_path or args.value or "")
            if not source.is_file():
                raise KnowledgeError("请用 capture --file <候选.json> 指定候选文件")
            from capture_lessons import stage_candidate
            card = json.loads(source.read_text(encoding="utf-8"))
            path = stage_candidate(card, kb.root, Path(args.project_memory) if args.project_memory else None)
            print(json.dumps({"staged": str(path), "status": "draft", "indexed": False}, ensure_ascii=False, indent=2))
        elif args.command == "import-reviewed":
            source = Path(args.file_path or args.value or "")
            if not source.is_file():
                raise KnowledgeError("请用 import-reviewed --file <审核后候选.json> 指定文件")
            from import_lessons import import_cards
            cards = json.loads(source.read_text(encoding="utf-8"))
            print(json.dumps(import_cards(cards, kb, use_vector=not args.no_vector, update=args.update), ensure_ascii=False, indent=2))
        elif args.command == "add":
            source = Path(args.file_path or args.value or "")
            if not source.is_file():
                raise KnowledgeError("请用 add --file <Markdown经验卡> 指定已存在的文件")
            kb.add(source.resolve(), update=args.update, use_vector=not args.no_vector)
        elif args.command in {"reindex", "rebuild"}:
            result = kb.rebuild(use_vector=not args.no_vector, allow_degraded=args.allow_degraded)
            print(json.dumps(result, ensure_ascii=False, indent=2))
        elif args.command == "search":
            results, warnings = kb.search(args.value or "", limit=max(1, min(args.limit, 10)), use_vector=not args.no_vector, auto_index=not args.no_auto_index)
            print_search(results, warnings, args.json)
        elif args.command == "show":
            path, raw = kb.show(args.value or "")
            print(f"PATH: {path}")
            print(raw)
        elif args.command == "stats":
            print(json.dumps(kb.stats(), ensure_ascii=False, indent=2))
        elif args.command == "doctor":
            return 0 if kb.doctor(deep=args.deep, check_registry=not args.no_registry) else 1
        elif args.command == "backup":
            print(f"备份: {kb.backup()}")
        elif args.command == "restore-backup":
            if not args.value:
                raise KnowledgeError("请用 restore-backup <备份zip> 指定备份文件")
            print(json.dumps(kb.restore_backup(Path(args.value), use_vector=not args.no_vector, prefer_backup=args.prefer_backup), ensure_ascii=False, indent=2))
        elif args.command == "download-model":
            kb.prepare()
            # 首次安装允许联网拉模型；之后检索仍走离线缓存
            model = kb.load_model(offline=False)
            vector = kb.vectors(model.query_embed(["本地模型安装测试"]))[0]
            print(f"模型就绪: {kb.config['model']}，维度 {vector.size}，缓存 {kb.root / 'models' / 'fastembed'}")
        elif args.command in {"restore", "register"}:
            kb.prepare()
            kb.register()
            result = kb.rebuild(use_vector=not args.no_vector)
            print(json.dumps(result, ensure_ascii=False, indent=2))
        return 0
    except (KnowledgeError, ValueError, OSError, sqlite3.Error, zipfile.BadZipFile, json.JSONDecodeError) as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
