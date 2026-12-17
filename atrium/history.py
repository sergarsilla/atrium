"""Prompt history for the composer's Up/Down keys, shared with the CLI.

The interactive CLI records every prompt in <config>/history.jsonl with the
project folder it was typed in; stream-json sessions do not, so Atrium appends
its own prompts in the same format and the terminal sees them too.
"""

from __future__ import annotations

import json
import os
import time
from pathlib import Path

MAX_ENTRIES = 500
TAIL_BYTES = 4 * 1024 * 1024


def history_file(projects_root: Path | None) -> Path | None:
    return projects_root.parent / "history.jsonl" if projects_root else None


def load(path: Path | None, project: str) -> list[str]:
    """Prompts typed in this project, oldest first, without consecutive repeats."""
    if not path:
        return []
    try:
        with path.open("rb") as handle:
            handle.seek(0, os.SEEK_END)
            size = handle.tell()
            handle.seek(max(0, size - TAIL_BYTES))
            data = handle.read()
    except OSError:
        return []
    prompts: list[str] = []
    for line in data.splitlines():
        try:
            entry = json.loads(line)
        except ValueError:
            continue  # also the first, partial line of a tail read
        if not isinstance(entry, dict) or entry.get("project") != project:
            continue
        text = entry.get("display")
        if isinstance(text, str) and text.strip() and (not prompts or prompts[-1] != text):
            prompts.append(text)
    return prompts[-MAX_ENTRIES:]


def record(path: Path | None, project: str, session_id: str, text: str) -> None:
    if not path or not text.strip():
        return
    entry = {"display": text, "pastedContents": {}, "timestamp": int(time.time() * 1000),
             "project": project, "sessionId": session_id}
    line = (json.dumps(entry, ensure_ascii=False, separators=(",", ":")) + "\n").encode()
    try:
        # One O_APPEND write, so a line never interleaves with the CLI's own appends.
        fd = os.open(path, os.O_WRONLY | os.O_APPEND | os.O_CREAT, 0o600)
        try:
            os.write(fd, line)
        finally:
            os.close(fd)
    except OSError:
        pass
