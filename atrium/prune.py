"""Drop old tool screenshots from a saved transcript before Claude Code resumes it.

Resuming resends the whole conversation and rewrites its prompt cache, so every
screenshot still in the transcript is paid for again on that rewrite and on every
later call. Only images returned by tools (Claude in Chrome, computer use, Read of an
image) are removed; images the user attached stay. The newest ones are kept because
Claude may still be looking at the page they show.
"""

from __future__ import annotations

import json
import logging
import os
import tempfile
from dataclasses import dataclass
from pathlib import Path

log = logging.getLogger(__name__)

KEEP_DEFAULT = 3
PLACEHOLDER = "[Older screenshot removed by Atrium to save context; take a new one if needed]"


@dataclass
class PruneResult:
    images: int = 0  # tool calls whose screenshots were removed
    bytes_saved: int = 0


def _is_image(block) -> bool:
    return isinstance(block, dict) and block.get("type") == "image" and isinstance(block.get("source"), dict) \
        and block["source"].get("type") == "base64"


def _strip(content) -> tuple[object, int, int]:
    """Return (content without images, images removed, base64 bytes removed)."""
    if not isinstance(content, list) or not any(_is_image(b) for b in content):
        return content, 0, 0
    kept, removed, size = [], 0, 0
    for block in content:
        if _is_image(block):
            removed += 1
            size += len(block["source"].get("data") or "")
            if not kept or kept[-1] != {"type": "text", "text": PLACEHOLDER}:
                kept.append({"type": "text", "text": PLACEHOLDER})
        else:
            kept.append(block)
    return kept, removed, size


def _tool_results(record: dict) -> list[dict]:
    message = record.get("message")
    content = message.get("content") if isinstance(message, dict) else None
    if not isinstance(content, list):
        return []
    return [b for b in content if isinstance(b, dict) and b.get("type") == "tool_result"]


def _image_tool_ids(records: list[dict | None]) -> list[str]:
    ordered: dict[str, None] = {}
    for record in records:
        if not record or record.get("type") != "user":
            continue
        for block in _tool_results(record):
            content = block.get("content")
            if isinstance(content, list) and any(_is_image(b) for b in content):
                ordered[block.get("tool_use_id", "")] = None
    return list(ordered)


def prune_screenshots(path: Path, keep: int = KEEP_DEFAULT) -> PruneResult:
    """Rewrite `path` in place without tool screenshots older than the newest `keep`.

    Aborts without writing if the file changes while it is being processed.
    """
    result = PruneResult()
    try:
        before = path.stat()
        lines = path.read_bytes().splitlines(keepends=True)
    except OSError as error:
        log.debug("prune: cannot read %s: %s", path, error)
        return result

    records: list[dict | None] = []
    for raw in lines:
        record = None
        if b'"image"' in raw:
            try:
                parsed = json.loads(raw)
                record = parsed if isinstance(parsed, dict) else None
            except ValueError:
                pass
        records.append(record)

    ids = _image_tool_ids(records)
    drop = set(ids[:-keep] if keep > 0 else ids)
    if not drop:
        return result

    stripped: set[str] = set()
    out: list[bytes] = []
    for raw, record in zip(lines, records):
        if record is None:
            out.append(raw)
            continue
        changed = False
        dropped_here = False
        for block in _tool_results(record):
            if block.get("tool_use_id") in drop:
                block["content"], count, size = _strip(block.get("content"))
                if count:
                    changed = dropped_here = True
                    stripped.add(block.get("tool_use_id"))
                    result.bytes_saved += size
        # The CLI keeps a raw copy of the tool output next to the message for its own UI.
        if dropped_here and "toolUseResult" in record:
            record["toolUseResult"], count, size = _strip(record["toolUseResult"])
            result.bytes_saved += size
        if changed:
            ending = b"\n" if raw.endswith(b"\n") else b""
            out.append(json.dumps(record, ensure_ascii=False, separators=(",", ":")).encode() + ending)
        else:
            out.append(raw)

    result.images = len(stripped)
    if not result.images:
        return result
    try:
        fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=".", suffix=".prune")
        try:
            with os.fdopen(fd, "wb") as handle:
                handle.writelines(out)
                handle.flush()
                os.fsync(handle.fileno())
            os.chmod(tmp, before.st_mode & 0o777)
            now = path.stat()
            if (now.st_size, now.st_mtime_ns) != (before.st_size, before.st_mtime_ns):
                os.unlink(tmp)
                log.info("prune: %s changed while pruning; left as is", path)
                return PruneResult()
            os.replace(tmp, path)
        except BaseException:
            if os.path.exists(tmp):
                os.unlink(tmp)
            raise
    except OSError as error:
        log.warning("prune: could not rewrite %s: %s", path, error)
        return PruneResult()
    return result
