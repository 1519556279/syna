from __future__ import annotations

import importlib.util
import json
import socket
import sys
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
kb = module.KnowledgeBase(ROOT)
expected = "reverse-vbox-offline-iso"
results, warnings = kb.search("虚拟机里面文件弄不进去怎么办", limit=2, use_vector=True, auto_index=False)
assert results and results[0]["id"] == expected, (results, warnings)
unrelated, _ = kb.search("红烧排骨怎么收汁", limit=1, use_vector=True, auto_index=False)
assert not unrelated, unrelated
print(json.dumps({"socket_network": "blocked", "top_hit": results[0]["id"], "semantic": results[0]["semantic"], "unrelated_query_hits": len(unrelated), "warnings": warnings}, ensure_ascii=False, indent=2))
