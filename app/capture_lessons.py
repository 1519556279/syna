from __future__ import annotations

import argparse
import json
import re
from datetime import datetime
from pathlib import Path

from import_lessons import BASE_REQUIRED
from knowledge import atomic_write_text, check_sensitive


def stage_candidate(card: dict, root: Path, project_memory: Path | None = None) -> Path:
    if not isinstance(card, dict):
        raise ValueError("capture root must be one JSON object")
    missing = BASE_REQUIRED - card.keys()
    if missing:
        raise ValueError(f"{card.get('id', '<unknown>')}: missing {sorted(missing)}")
    note_id = card.get("id", "")
    if not isinstance(note_id, str) or not re.fullmatch(r"[a-z0-9][a-z0-9-]{0,79}", note_id):
        raise ValueError("candidate id must be lowercase kebab-case")
    saved = dict(card)
    saved.update(status="draft", evidence=[], review={"decision": "pending", "counterargument": "", "dedup_queries": []})
    if project_memory is not None:
        saved["project_memory"] = str(project_memory)
    text = json.dumps(saved, ensure_ascii=False, indent=2) + "\n"
    check_sensitive(text)
    now = datetime.now().astimezone()
    target = root.resolve() / "imports" / "inbox" / now.date().isoformat() / f"{note_id}-{now:%H%M%S-%f}.json"
    atomic_write_text(target, text)
    return target


def main() -> int:
    parser = argparse.ArgumentParser(description="Stage a draft lesson candidate; never indexes or promotes it")
    parser.add_argument("json_file", type=Path)
    parser.add_argument("--root", type=Path, default=Path(__file__).resolve().parents[1])
    parser.add_argument("--project-memory", type=Path)
    args = parser.parse_args()
    card = json.loads(args.json_file.read_text(encoding="utf-8"))
    if not isinstance(card, dict):
        raise ValueError("capture root must be one JSON object")
    path = stage_candidate(card, args.root, args.project_memory)
    print(json.dumps({"staged": str(path), "status": "draft", "indexed": False}, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
