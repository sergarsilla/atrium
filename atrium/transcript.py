"""Load the visible conversation of a saved session for display."""

from __future__ import annotations

import json
from pathlib import Path

RENDERED = {"user", "assistant", "system"}
MAX_MESSAGES = 400


def load_history(path: Path, limit: int = MAX_MESSAGES) -> tuple[list[dict], bool]:
    """Return (messages, truncated) along the active branch, oldest first.

    Transcripts are append-only trees: after a rewind the abandoned branch stays in
    the file, so the conversation is rebuilt by walking parentUuid from the last leaf.
    """
    by_uuid: dict[str, dict] = {}
    last: str | None = None
    try:
        with path.open("rb") as handle:
            for raw in handle:
                if b'"uuid"' not in raw:
                    continue
                try:
                    record = json.loads(raw)
                except ValueError:
                    continue
                uid = record.get("uuid")
                if not uid or record.get("isSidechain"):
                    continue
                by_uuid[uid] = {
                    "type": record.get("type"),
                    "parentUuid": record.get("parentUuid") or record.get("logicalParentUuid"),
                    "message": record.get("message"),
                    "subtype": record.get("subtype"),
                    "content": record.get("content"),
                    "isMeta": record.get("isMeta"),
                    "isCompactSummary": record.get("isCompactSummary"),
                    "timestamp": record.get("timestamp"),
                    "toolUseResult": record.get("toolUseResult"),
                }
                if record.get("type") in ("user", "assistant"):
                    last = uid
    except OSError:
        return [], False

    chain: list[dict] = []
    seen: set[str] = set()
    cursor = last
    while cursor and cursor in by_uuid and cursor not in seen:
        seen.add(cursor)
        record = by_uuid[cursor]
        if record["type"] in RENDERED and not record.get("isMeta"):
            chain.append(record)
        cursor = record["parentUuid"]
    chain.reverse()
    truncated = len(chain) > limit
    return chain[-limit:], truncated
