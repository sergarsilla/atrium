"""Extra Claude accounts to continue on when one reaches its usage limit.

The main account is whatever the CLI is logged in with. Each extra account is a
one-year token from `claude setup-token`, kept in the desktop keyring and handed
to Claude Code as CLAUDE_CODE_OAUTH_TOKEN. Everything else (settings, plugins,
MCP servers, the session transcripts) stays shared, so a conversation resumes
under another account unchanged. Such tokens cannot start Remote Control or load
claude.ai connectors; that is a limit of the CLI, not of Atrium.
"""

from __future__ import annotations

import re
import time
import uuid

import gi
from gi.repository import GLib

try:
    gi.require_version("Secret", "1")
    from gi.repository import Secret
except (ValueError, ImportError):  # libsecret's typelib is missing: extra accounts are unavailable
    Secret = None

MAIN = ""
TOKEN_VAR = "CLAUDE_CODE_OAUTH_TOKEN"
TOKEN = re.compile(r"sk-ant-oat\d+-[A-Za-z0-9_-]{20,}")
SCHEMA = Secret.Schema.new("io.github.sergarsilla.Atrium.Account", Secret.SchemaFlags.NONE,
                           {"account": Secret.SchemaAttributeType.STRING}) if Secret else None


def supported() -> bool:
    return Secret is not None


def find_token(text: str) -> str | None:
    """The token in setup-token's output (VTE keeps soft-wrapped lines joined)."""
    match = TOKEN.search(text or "")
    return match.group(0) if match else None


def listed(settings) -> list[dict]:
    return [a for a in settings["accounts"] if isinstance(a, dict) and isinstance(a.get("id"), str)
            and a["id"] and isinstance(a.get("name"), str)]


def name_of(settings, account_id: str) -> str:
    if account_id == MAIN:
        return "Main account"
    return next((a["name"] for a in listed(settings) if a["id"] == account_id), "Unknown account")


def all_ids(settings) -> list[str]:
    return [MAIN] + [a["id"] for a in listed(settings)]


def lookup_token(account_id: str) -> str | None:
    if not Secret:
        return None
    try:
        return Secret.password_lookup_sync(SCHEMA, {"account": account_id}, None)
    except GLib.Error:
        return None


def add(settings, name: str, token: str) -> str:
    """Store the token first, so an account is never listed without one. Raises GLib.Error."""
    if not Secret:
        raise GLib.Error("The keyring library (libsecret) is not installed.")
    account_id = uuid.uuid4().hex
    Secret.password_store_sync(SCHEMA, {"account": account_id}, Secret.COLLECTION_DEFAULT,
                               f"Atrium: Claude account {name}", token, None)
    settings["accounts"] = listed(settings) + [{"id": account_id, "name": name}]
    return account_id


def remove(settings, account_id: str) -> None:
    if Secret:
        try:
            Secret.password_clear_sync(SCHEMA, {"account": account_id}, None)
        except GLib.Error:
            pass
    settings["accounts"] = [a for a in listed(settings) if a["id"] != account_id]
    if settings["active_account"] == account_id:
        settings["active_account"] = MAIN


def environment(base: dict[str, str], account_id: str) -> dict[str, str] | None:
    """The environment for a session on this account; None when its token is gone."""
    env = dict(base)
    if account_id == MAIN:
        return env
    token = lookup_token(account_id)
    if not token:
        return None
    env[TOKEN_VAR] = token
    return env


class Limits:
    """When each account may be used again, learnt from the CLI's rate-limit events."""

    def __init__(self):
        self.until: dict[str, float] = {}

    def hit(self, account_id: str, resets_at) -> None:
        until = float(resets_at) if isinstance(resets_at, (int, float)) and resets_at > 0 else time.time() + 3600
        self.until[account_id] = until

    def clear(self, account_id: str) -> None:
        self.until.pop(account_id, None)

    def available(self, account_id: str) -> bool:
        return self.until.get(account_id, 0) <= time.time()

    def next_after(self, settings, current: str) -> str | None:
        ids = all_ids(settings)
        start = ids.index(current) + 1 if current in ids else 0
        for account_id in ids[start:] + ids[:start]:
            if account_id != current and self.available(account_id):
                return account_id
        return None
