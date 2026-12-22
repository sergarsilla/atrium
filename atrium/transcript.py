"""Load the visible conversation of a saved session for display."""

from __future__ import annotations

import json
from pathlib import Path

RENDERED = {"user", "assistant", "system"}
MAX_MESSAGES = 400


def _tool_results(message) -> list[tuple[str, object, bool]]:
    content = (message or {}).get("content") if isinstance(message, dict) else None
    if not isinstance(content, list):
        return []
    return [
        (block.get("tool_use_id", ""), block.get("content"), bool(block.get("is_error")))
        for block in content
        if isinstance(block, dict) and block.get("type") == "tool_result"
    ]


def load_history(path: Path, limit: int = MAX_MESSAGES, leaf: str | None = None) -> tuple[list[dict], bool, dict]:
    """Return (messages, truncated, tool results) along the active branch, oldest first.

    Transcripts are append-only trees: after a rewind the abandoned branch stays in
    the file, so the conversation is rebuilt by walking parentUuid from the last leaf.
    Parallel tool calls are chained one after another, but each result hangs off its
    own call, so all but the last result sit beside the main branch; results are
    therefore collected from the whole file, keyed by tool_use_id.

    With `leaf`, the branch ends at that message instead (a fork made from it).
    """
    by_uuid: dict[str, dict] = {}
    results: dict[str, tuple[object, bool]] = {}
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
                if record.get("type") == "user":
                    for tool_id, content, is_error in _tool_results(record.get("message")):
                        results[tool_id] = (content, is_error)
                by_uuid[uid] = {
                    "uuid": uid,
                    "type": record.get("type"),
                    "parentUuid": record.get("parentUuid") or record.get("logicalParentUuid"),
                    "message": record.get("message"),
                    "subtype": record.get("subtype"),
                    "content": record.get("content"),
                    "isMeta": record.get("isMeta"),
                    "isCompactSummary": record.get("isCompactSummary"),
                    "timestamp": record.get("timestamp"),
                }
                if record.get("type") in ("user", "assistant"):
                    last = uid
    except OSError:
        return [], False, {}

    chain: list[dict] = []
    seen: set[str] = set()
    cursor = leaf if leaf in by_uuid else last
    while cursor and cursor in by_uuid and cursor not in seen:
        seen.add(cursor)
        record = by_uuid[cursor]
        if record["type"] in RENDERED and not record.get("isMeta"):
            chain.append(record)
        cursor = record["parentUuid"]
    chain.reverse()
    truncated = len(chain) > limit
    return chain[-limit:], truncated, results


def message_before(path: Path, message_uuid: str) -> str | None:
    """The uuid of the record this message follows: where a fork "from here" resumes."""
    try:
        with path.open("rb") as handle:
            for raw in handle:
                if message_uuid.encode() not in raw:
                    continue
                try:
                    record = json.loads(raw)
                except ValueError:
                    continue
                if record.get("uuid") == message_uuid:
                    return record.get("parentUuid") or record.get("logicalParentUuid")
    except OSError:
        return None
    return None
