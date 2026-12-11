from __future__ import annotations

import argparse
import json
import tempfile
from contextlib import redirect_stdout
from datetime import datetime
from pathlib import Path
import sys

from knowledge import KnowledgeBase, check_sensitive, read_note, NOTE_TYPES

BASE_REQUIRED = {"id", "title", "category", "aliases", "tags", "summary", "steps", "verification", "limitations", "source"}
REQUIRED = BASE_REQUIRED | {"status", "evidence", "review"}
ALLOWED_STATUSES = {"runtime-verified", "static-reviewed", "documented", "needs-retest"}


def markdown(card: dict) -> str:
    if not isinstance(card, dict):
        raise ValueError("each lesson card must be an object")
    missing = REQUIRED - card.keys()
    if missing:
        raise ValueError(f"{card.get('id', '<unknown>')}: missing {sorted(missing)}; status/evidence/review are required")
    import re
    if not isinstance(card["id"], str) or not re.fullmatch(r"[a-z0-9][a-z0-9-]{0,79}", card["id"]):
        raise ValueError("id must be 1-80 lowercase letters, digits or hyphens")
    for key in ("title", "category", "summary", "verification", "limitations", "source"):
        if not isinstance(card[key], str) or not card[key].strip():
            raise ValueError(f"{card['id']}: {key} must be a non-empty string")
    for key in ("aliases", "tags", "steps"):
        if not isinstance(card[key], list) or not card[key] or not all(isinstance(item, str) and item.strip() for item in card[key]):
            raise ValueError(f"{card['id']}: {key} must be a non-empty string array")
    if not isinstance(card["status"], str) or card["status"] not in ALLOWED_STATUSES:
        raise ValueError(f"{card['id']}: status must be one of {sorted(ALLOWED_STATUSES)}, not {card['status']!r}")
    note_type = str(card.get("type") or "fact")
    if note_type not in NOTE_TYPES:
        raise ValueError(f"{card['id']}: type must be one of {list(NOTE_TYPES)}, not {note_type!r}")
    if not isinstance(card["evidence"], list) or not card["evidence"] or not all(isinstance(item, str) and item.strip() for item in card["evidence"]):
        raise ValueError(f"{card['id']}: evidence must be a non-empty string array")
    review = card["review"]
    if not isinstance(review, dict) or review.get("decision") != "global":
        raise ValueError(f"{card['id']}: review.decision must be global")
    if not isinstance(review.get("counterargument"), str) or not review["counterargument"].strip():
        raise ValueError(f"{card['id']}: review.counterargument is required")
    queries = review.get("dedup_queries")
    if not isinstance(queries, list) or not queries or not all(isinstance(item, str) and item.strip() for item in queries):
        raise ValueError(f"{card['id']}: review.dedup_queries must be a non-empty string array")
    today = datetime.now().astimezone().date().isoformat()
    created = str(card.get("created") or today)
    q = lambda value: json.dumps(value, ensure_ascii=False)
    lines = [
        "---", f"id: {card['id']}", f"title: {q(card['title'])}", f"category: {q(card['category'])}",
        f"type: {note_type}",
        f"aliases: {q(card['aliases'])}", f"tags: {q(card['tags'])}", f"summary: {q(card['summary'])}",
        f"status: {card['status']}", f"evidence: {q(card['evidence'])}", f"review: {q(review)}",
        f"created: {created}", f"updated: {today}", f"source: {q(card['source'])}", "---", "",
        "# 现象", card["summary"], "", "# 可复用步骤",
    ]
    lines.extend(f"{index}. {step}" for index, step in enumerate(card["steps"], 1))
    lines.extend(["", "# 验证", card["verification"], "", "# 限制与回滚", card["limitations"], ""])
    return "\n".join(lines)


def import_cards(cards: list[dict] | dict, kb: KnowledgeBase, use_vector: bool = True, update: bool = False) -> dict:
    if isinstance(cards, dict):
        cards = [cards]
    if not isinstance(cards, list):
        raise ValueError("import root must be an object or an array")
    with redirect_stdout(sys.stderr):
        existing = {note["id"]: note for _, note in kb.collect(strict=True)}
        rendered, imported, updated, skipped = [], [], [], []
        batch_ids = set()
        for original in cards:
            card = dict(original) if isinstance(original, dict) else original
            text = markdown(card)
            check_sensitive(text)
            note_id = card["id"]
            if note_id in batch_ids:
                raise ValueError(f"duplicate id in import batch: {note_id}")
            batch_ids.add(note_id)
            if update and note_id not in existing:
                raise ValueError(f"reviewed update target does not exist: {note_id}")
            if not update and note_id in existing:
                if card["category"] != existing[note_id]["category"]:
                    raise ValueError(f"conflicting category for existing id: {note_id}")
                skipped.append(note_id)
                continue
            if update:
                if card["category"] != existing[note_id]["category"]:
                    raise ValueError(f"reviewed update cannot change category: {note_id}; migrate it explicitly")
                card["created"] = existing[note_id]["created"]
                text = markdown(card)
            rendered.append((note_id, card, text))
        with tempfile.TemporaryDirectory(prefix="knowledge-import-", dir=kb.root) as temp:
            prepared = []
            for note_id, card, text in rendered:
                source = Path(temp) / f"{note_id}.md"
                source.write_text(text, encoding="utf-8", newline="\n")
                read_note(source)
                prepared.append((note_id, source))
            for note_id, source in prepared:
                kb.add(source, update=update, use_vector=False)
                (updated if update else imported).append(note_id)
        stats = kb.rebuild(use_vector=use_vector) if rendered else kb.stats()
    return {"imported": imported, "updated": updated, "skipped_existing": skipped, "stats": stats}


def main() -> int:
    parser = argparse.ArgumentParser(description="Import only reviewed, evidence-graded reusable lesson cards")
    parser.add_argument("json_file", type=Path)
    parser.add_argument("--root", type=Path, default=Path(__file__).resolve().parents[1])
    parser.add_argument("--no-vector", action="store_true")
    parser.add_argument("--update", action="store_true", help="Update existing cards after the same reviewed validation")
    args = parser.parse_args()
    cards = json.loads(args.json_file.read_text(encoding="utf-8"))
    result = import_cards(cards, KnowledgeBase(args.root.resolve()), use_vector=not args.no_vector, update=args.update)
    print(json.dumps(result, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
