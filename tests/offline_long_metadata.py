from __future__ import annotations

import importlib.util
import json
import socket
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]

def blocked(*args, **kwargs):
    raise AssertionError("OFFLINE_TEST: attempted socket access")

socket.create_connection = blocked
socket.getaddrinfo = blocked
socket.socket.connect = blocked
socket.socket.connect_ex = blocked
spec = importlib.util.spec_from_file_location("knowledge", ROOT / "app" / "knowledge.py")
module = importlib.util.module_from_spec(spec)
sys.modules[spec.name] = module
spec.loader.exec_module(module)
real = module.KnowledgeBase(ROOT)
model = real.load_model(offline=True)
body = "虚拟机工具传输前的通用准备记录。" + "用于占位的中性正文。" * 80 + "\n通过关机挂载光盘镜像完成断网文件传输"
with tempfile.TemporaryDirectory(prefix="kb-long-metadata-") as temp:
    kb = module.KnowledgeBase(Path(temp))
    kb._model = model
    kb.config["embedding_chunk_chars"] = 200
    common = dict(category="reverse", title="虚拟机断网文件传输记录", summary="记录离线虚拟机文件传输步骤", body=body, tags=["虚拟机"])
    for note_id, aliases in (("ordinary-alias", ["虚拟机"]), ("long-aliases", [f"虚拟机离线迁移说法{i:03d}" for i in range(100)])):
        source = Path(temp) / f"{note_id}.md"
        source.write_text("---\n" + "\n".join([
            f"id: {note_id}", f"category: {common['category']}", f"title: {common['title']}",
            f"aliases: {json.dumps(aliases, ensure_ascii=False)}", f"tags: {json.dumps(common['tags'], ensure_ascii=False)}",
            f"summary: {common['summary']}", "status: verified", "created: 2026-12-07", "updated: 2026-12-07", "source: local-test",
        ]) + "\n---\n" + body + "\n", encoding="utf-8")
        kb.add(source)
    results, warnings = kb.search("无网络环境如何用虚拟光驱复制工具", limit=10, auto_index=False)
    hits = {item["id"]: item["semantic"] for item in results}
    assert "ordinary-alias" in hits, (hits, warnings)
    assert "long-aliases" in hits, (hits, warnings)
    print({"offline_long_metadata": "PASS", "hits": hits})
