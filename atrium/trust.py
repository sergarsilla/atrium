"""Folder trust for the chat view.

The interactive CLI asks before running a folder's hooks and MCP servers; the
stream-json mode does not, so Atrium asks instead. A folder counts as trusted when
Claude Code already trusts it (or a parent) or the user approved it in Atrium.
"""

from __future__ import annotations

import json
import os
from pathlib import Path

PROJECT_FILES = (".claude/settings.json", ".claude/settings.local.json", ".mcp.json", "CLAUDE.md", ".claude/agents", ".claude/commands", ".claude/skills")


def _claude_state(env: dict[str, str]) -> dict:
    base = env.get("CLAUDE_CONFIG_DIR")
    path = Path(base) / ".claude.json" if base else Path(env.get("HOME", str(Path.home()))) / ".claude.json"
    try:
        data = json.loads(path.read_text())
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def _ancestors(folder: str):
    path = Path(os.path.realpath(folder))
    yield str(path)
    yield from (str(p) for p in path.parents)


def is_trusted(folder: str, env: dict[str, str], approved: list[str]) -> bool:
    projects = _claude_state(env).get("projects") or {}
    for candidate in _ancestors(folder):
        if candidate in approved:
            return True
        entry = projects.get(candidate)
        if isinstance(entry, dict) and entry.get("hasTrustDialogAccepted"):
            return True
    return False


def chrome_default(env: dict[str, str]) -> bool:
    """Claude Code's own 'Claude in Chrome by default' setting."""
    return bool(_claude_state(env).get("claudeInChromeDefaultEnabled"))


def project_config(folder: str) -> list[str]:
    """Project files that can change what Claude Code runs in this folder."""
    return [name for name in PROJECT_FILES if os.path.exists(os.path.join(folder, name))]
