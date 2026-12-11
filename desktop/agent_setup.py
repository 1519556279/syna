"""通感 Syna · 一键接入本机各 AI Agent（安装 Skill / 规则段，幂等、可回滚）

用法：
  python agent_setup.py scan      # 探测本机已装的 Agent 与目标路径（JSON）
  python agent_setup.py install   # 为所有已探测到的 Agent 安装「通感」Skill / 规则
  python agent_setup.py uninstall # 按清单移除（保留用户原有内容）

设计：
- 只写用户级目录（~/.agents ~/.claude ~/.codex ~/.cursor），不污染项目
- SKILL.md 为本工具专属目录，直接写；AGENTS.md 用受管标记段，只替换段内
- 清单存 %APPDATA%/MemoryBase/installed_skills.json（路径 + 哈希 + 时间）
"""
import hashlib
import json
import os
import shutil
import sys
from datetime import datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent  # 项目 knowledge 根
HOME = Path(os.environ.get("USERPROFILE", str(Path.home())))
APPDATA = Path(os.environ.get("APPDATA", str(HOME / "AppData" / "Roaming")))
MANIFEST = APPDATA / "MemoryBase" / "installed_skills.json"
CLI = str(ROOT / "知识库.cmd")

BEGIN = "<!-- MEMORY-BASE:BEGIN (managed by 记忆基; 勿手改段内) -->"
END = "<!-- MEMORY-BASE:END -->"

SKILL_MD = f"""---
name: memory-base
description: 本地经验库（通感 Syna）。完成数据库/知识库/工程类任务或需要复用历史经验时使用：先检索旧经验，收尾把可复用结论沉淀为候选卡。触发词：经验库/通感/Syna/查旧经验/沉淀经验/知识库检索。
---

# 通感 Syna · 本地经验库

本机装有「通感 Syna」本地经验库，离线、私有、带 11 道质检闸门。

## 何时用
- 开始非平凡任务前：先检索是否已有同类经验，避免重走弯路。
- 任务收尾：把可复用结论沉淀为**候选卡**（进 imports/inbox，不直接入库，待复核）。

## 命令（在任意目录，用绝对路径执行）
- 检索：`"{CLI}" search "<任务描述>" --limit 3`
- 查看：`"{CLI}" show <card_id>`
- 沉淀：把卡片写成 JSON 文件后 `"{CLI}" capture <file.json>`

## capture 需要的卡片字段
id, title, category, aliases, tags, summary, steps, verification, limitations, source

## 原则
只沉淀跨项目可复用、带证据与可核对坐标（绝对路径/行号/URL）的结论；
密钥、Cookie、个人敏感数据一律不入库。
"""

RULE_BLOCK = f"""{BEGIN}
## 本地经验库（通感 Syna）
- 非平凡任务开始前，先检索旧经验：`"{CLI}" search "<任务>" --limit 3`
- 任务收尾把可复用结论写成 JSON，用 `"{CLI}" capture <file.json>` 进候选池（不直接入库）。
- 只沉淀跨项目可复用、带证据与坐标的结论；密钥/个人信息不入库。
{END}
"""

# 目标：name -> (skill 目录 or None, 规则文件 or None)
TARGETS = {
    "agents": (HOME / ".agents" / "skills" / "memory-base", None),
    "claude": (HOME / ".claude" / "skills" / "memory-base", None),
    "codex": (HOME / ".codex" / "skills" / "memory-base", None),
    "cursor": (HOME / ".cursor" / "skills" / "memory-base", None),
    "dsh": (None, HOME / ".dsh" / "AGENTS.md"),
    "claude_md": (None, HOME / ".claude" / "CLAUDE.md"),
}


def sha(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()[:16]


def _app_present(name: str) -> bool:
    """判断「这个 Agent 应用本身」是否装在本机；不能拿我们写过的配置目录当依据。"""
    appdata = Path(os.environ.get("APPDATA", str(HOME / "AppData" / "Roaming")))
    local = Path(os.environ.get("LOCALAPPDATA", str(HOME / "AppData" / "Local")))
    if name == "agents":  # 通用 skills 目录本身即接入点
        return (HOME / ".agents").exists()
    if name == "dsh":
        return (HOME / ".dsh" / "profiles").exists() or shutil.which("dsh") is not None
    if name in ("claude", "claude_md"):
        return (shutil.which("claude") is not None or (HOME / ".claude.json").exists()
                or (appdata / "Claude").exists())
    if name == "codex":
        return shutil.which("codex") is not None or (HOME / ".codex" / "config.toml").exists()
    if name == "cursor":
        return (shutil.which("cursor") is not None
                or (local / "Programs" / "cursor" / "Cursor.exe").exists()
                or (HOME / ".cursor" / "cli-config.json").exists())
    return False


def detect():
    out = []
    for name, (skill, rule) in TARGETS.items():
        out.append({"agent": name, "skill": str(skill) if skill else None,
                    "rule": str(rule) if rule else None, "present": _app_present(name)})
    return out


def status():
    """逐目标返回 present（本机是否有该 Agent）与 installed（是否已装本库 Skill/规则）。"""
    out = []
    for t in detect():
        installed = False
        kind = "skill" if t["skill"] else "rule"
        try:
            if t["skill"]:
                installed = (Path(t["skill"]) / "SKILL.md").exists()
            elif t["rule"]:
                p = Path(t["rule"])
                installed = p.exists() and BEGIN in p.read_text(encoding="utf-8", errors="ignore")
        except OSError:
            installed = False
        out.append({**t, "kind": kind, "installed": bool(installed)})
    return {"targets": out, "manifest": str(MANIFEST)}


def load_manifest():
    if MANIFEST.exists():
        try:
            return json.loads(MANIFEST.read_text(encoding="utf-8"))
        except Exception:
            pass
    return {"installed": []}


def save_manifest(m):
    MANIFEST.parent.mkdir(parents=True, exist_ok=True)
    MANIFEST.write_text(json.dumps(m, ensure_ascii=False, indent=2), encoding="utf-8")


def write_rule_block(path: Path):
    path.parent.mkdir(parents=True, exist_ok=True)
    text = path.read_text(encoding="utf-8") if path.exists() else ""
    if BEGIN in text and END in text:
        pre = text.split(BEGIN)[0]
        post = text.split(END, 1)[1]
        text = pre + RULE_BLOCK + post
    else:
        text = (text.rstrip() + "\n\n" + RULE_BLOCK + "\n") if text.strip() else RULE_BLOCK + "\n"
    path.write_text(text, encoding="utf-8")


def remove_rule_block(path: Path):
    if not path.exists():
        return
    text = path.read_text(encoding="utf-8")
    if BEGIN in text and END in text:
        pre = text.split(BEGIN)[0]
        post = text.split(END, 1)[1]
        path.write_text((pre.rstrip() + "\n" + post.lstrip()).strip() + "\n", encoding="utf-8")


def install():
    m = load_manifest()
    done = set(x.get("path") for x in m["installed"])
    ts = datetime.now().isoformat(timespec="seconds")
    acts = []
    for t in detect():
        if not t["present"]:
            continue
        if t["skill"]:
            p = Path(t["skill"])
            p.mkdir(parents=True, exist_ok=True)
            f = p / "SKILL.md"
            f.write_text(SKILL_MD, encoding="utf-8")
            if str(f) not in done:
                m["installed"].append({"path": str(f), "hash": sha(SKILL_MD), "at": ts, "kind": "skill"})
            acts.append(f"skill -> {f}")
        if t["rule"]:
            rp = Path(t["rule"])
            existed = rp.exists()
            write_rule_block(rp)
            if str(rp) not in done:
                m["installed"].append({"path": str(rp), "hash": sha(RULE_BLOCK), "at": ts, "kind": "rule-block", "existed": existed})
            acts.append(f"rule  -> {rp}")
    save_manifest(m)
    return acts


def uninstall():
    m = load_manifest()
    acts = []
    for item in m["installed"]:
        p = Path(item["path"])
        try:
            if item.get("kind") == "rule-block":
                remove_rule_block(p)
                acts.append(f"rule  removed block: {p}")
            else:
                if p.exists():
                    p.unlink()
                    try:
                        p.parent.rmdir()
                    except OSError:
                        pass
                    acts.append(f"skill removed: {p}")
        except Exception as e:  # noqa: BLE001
            acts.append(f"skip {p}: {e}")
    save_manifest({"installed": []})
    return acts


def main(argv):
    cmd = argv[0] if argv else "scan"
    if cmd == "scan":
        print(json.dumps({"root": str(ROOT), "targets": detect(), "manifest": str(MANIFEST),
                          "installed": load_manifest()["installed"]}, ensure_ascii=False, indent=2))
    elif cmd == "install":
        acts = install()
        print(json.dumps({"ok": True, "actions": acts}, ensure_ascii=False, indent=2))
    elif cmd == "uninstall":
        acts = uninstall()
        print(json.dumps({"ok": True, "actions": acts}, ensure_ascii=False, indent=2))
    else:
        print("usage: agent_setup.py [scan|install|uninstall]")
        return 2
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
