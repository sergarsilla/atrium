"""Read-only index of Claude Code session transcripts."""

from __future__ import annotations

import json
import os
import re
import threading
from dataclasses import dataclass
from pathlib import Path

HEAD_BYTES = 512 * 1024
TAIL_BYTES = 256 * 1024
TITLE_MAX = 90
SESSION_FILE = re.compile(r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}\.jsonl$")

# Prompts that are tool/system plumbing rather than something the user typed.
PROMPT_NOISE = (
    "<command-",
    "<local-command",
    "<system-reminder",
    "<bash-",
    "<task-notification",
    "<user-prompt-submit-hook",
    "Caveat:",
    "[Request interrupted",
)

# Cheap byte filters so multi-megabyte API blobs are never JSON-decoded.
INTERESTING = (b'"cwd"', b'"type":"user"', b'"custom-title"', b'"ai-title"')


@dataclass(frozen=True)
class Session:
    id: str
    cwd: str
    title: str
    mtime: float
    path: str


def projects_dir(env: dict[str, str] | None = None) -> Path:
    env = env or os.environ
    base = env.get("CLAUDE_CONFIG_DIR") or os.path.join(env.get("HOME", str(Path.home())), ".claude")
    return Path(base) / "projects"


def find_transcript(session_id: str, root: Path) -> Path | None:
    for candidate in root.glob(f"*/{session_id}.jsonl"):
        return candidate
    return None


def _user_text(record: dict) -> str | None:
    if record.get("type") != "user" or record.get("isMeta") or record.get("isSidechain"):
        return None
    content = (record.get("message") or {}).get("content")
    if isinstance(content, list):
        content = next(
            (c.get("text") for c in content if isinstance(c, dict) and c.get("type") == "text"),
            None,
        )
    if not isinstance(content, str):
        return None
    text = content.strip()
    if not text or text.startswith(PROMPT_NOISE):
        return None
    return text


def _records(chunk: bytes):
    for line in chunk.split(b"\n"):
        if not line or not any(marker in line for marker in INTERESTING):
            continue
        try:
            yield json.loads(line)
        except ValueError:
            continue  # line cut at a chunk boundary


def _shorten(text: str) -> str:
    line = " ".join(text.split())
    return line if len(line) <= TITLE_MAX else line[: TITLE_MAX - 1].rstrip() + "…"


def parse_session(path: Path) -> Session | None:
    try:
        stat = path.stat()
        with path.open("rb") as handle:
            head = handle.read(HEAD_BYTES)
            tail = b""
            if stat.st_size > HEAD_BYTES:
                handle.seek(max(HEAD_BYTES, stat.st_size - TAIL_BYTES))
                tail = handle.read()
    except OSError:
        return None

    cwd = prompt = custom_title = ai_title = None
    for chunk in (head, tail):
        for record in _records(chunk):
            kind = record.get("type")
            if kind == "custom-title":
                custom_title = record.get("customTitle") or custom_title
            elif kind == "ai-title":
                ai_title = record.get("aiTitle") or ai_title
            else:
                cwd = cwd or record.get("cwd")
                if prompt is None:
                    prompt = _user_text(record)

    title = custom_title or ai_title or (prompt and _shorten(prompt))
    if not cwd or not title:
        return None
    return Session(id=path.stem, cwd=cwd, title=title, mtime=stat.st_mtime, path=str(path))


class SessionIndex:
    """Incremental scanner: only transcripts whose size or mtime changed are re-read."""

    def __init__(self, root: Path):
        self.root = root
        self._cache: dict[str, tuple[float, int, Session | None]] = {}
        self._lock = threading.Lock()

    def scan(self) -> list[Session]:
        with self._lock:
            seen: dict[str, tuple[float, int, Session | None]] = {}
            try:
                project_dirs = [e for e in os.scandir(self.root) if e.is_dir()]
            except OSError:
                project_dirs = []
            for project in project_dirs:
                try:
                    entries = list(os.scandir(project.path))
                except OSError:
                    continue
                for entry in entries:
                    if not SESSION_FILE.match(entry.name) or not entry.is_file():
                        continue
                    try:
                        stat = entry.stat()
                    except OSError:
                        continue
                    cached = self._cache.get(entry.path)
                    if cached and cached[0] == stat.st_mtime and cached[1] == stat.st_size:
                        seen[entry.path] = cached
                    else:
                        seen[entry.path] = (stat.st_mtime, stat.st_size, parse_session(Path(entry.path)))
            self._cache = seen
            sessions = [s for _, _, s in seen.values() if s]
        sessions.sort(key=lambda s: s.mtime, reverse=True)
        return sessions
