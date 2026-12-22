"""Capture the user's login-shell environment so Claude Code runs exactly as in their terminal."""

from __future__ import annotations

import os
import pwd
import re
import shutil
import subprocess
import threading

from gi.repository import GLib

MARKER = b"\0__ATRIUM_ENV__\0"
DROPPED = {"SHLVL", "_", "OLDPWD", "PWD", "TERM", "COLORTERM", "VTE_VERSION"}


def _login_shell() -> str:
    return os.environ.get("SHELL") or pwd.getpwuid(os.getuid()).pw_shell or "/bin/sh"


def capture(timeout: float = 10.0) -> dict[str, str]:
    """Run an interactive login shell once and read its environment.

    Desktop launchers do not source ~/.zshrc / ~/.bashrc, where version managers
    such as mise, asdf or nvm usually put `claude` on PATH.
    """
    env = dict(os.environ)
    command = "printf '\\000__ATRIUM_ENV__\\000'; env -0"
    try:
        result = subprocess.run(
            [_login_shell(), "-lic", command],
            stdin=subprocess.DEVNULL,
            capture_output=True,
            timeout=timeout,
            start_new_session=True,
        )
    except (OSError, subprocess.TimeoutExpired):
        return env
    _, found, payload = result.stdout.partition(MARKER)
    if not found:
        return env
    for item in payload.split(b"\0"):
        key, sep, value = item.partition(b"=")
        if sep and key:
            env[key.decode(errors="replace")] = value.decode(errors="replace")
    for key in DROPPED:
        env.pop(key, None)
    return env


def cli_flags(claude: str | None, env: dict[str, str]) -> set[str]:
    """Newer options are only passed when the installed Claude Code knows them."""
    if not claude:
        return set()
    try:
        out = subprocess.run([claude, "--help"], env=env, capture_output=True, text=True, timeout=15,
                             stdin=subprocess.DEVNULL).stdout
    except (OSError, subprocess.SubprocessError):
        return set()
    return set(re.findall(r"(--[a-z][a-z0-9-]+)", out))


class Environment:
    """Loads the environment in the background; callers queue work until it is ready."""

    def __init__(self, claude_override: str = ""):
        self.env: dict[str, str] = dict(os.environ)
        self.claude: str | None = None
        self.cli_flags: set[str] = set()  # options the installed CLI lists in --help
        self._override = claude_override
        self._ready = False
        self._waiting: list = []
        threading.Thread(target=self._load, daemon=True).start()

    def _load(self) -> None:
        env = capture()
        self.env = env
        flags = cli_flags(self.resolve_claude(self._override), env)
        GLib.idle_add(self._finish, env, flags)

    def _finish(self, env: dict[str, str], flags: set[str]) -> bool:
        self.env = env
        self.cli_flags = flags
        self.claude = self.resolve_claude(self._override)
        self._ready = True
        callbacks, self._waiting = self._waiting, []
        for callback in callbacks:
            callback()
        return GLib.SOURCE_REMOVE

    def resolve_claude(self, override: str = "") -> str | None:
        if override:
            return shutil.which(os.path.expanduser(override), path=self.env.get("PATH"))
        return shutil.which("claude", path=self.env.get("PATH"))

    def set_override(self, override: str) -> None:
        self._override = override
        if self._ready:
            self.claude = self.resolve_claude(override)

    def when_ready(self, callback) -> None:
        if self._ready:
            callback()
        else:
            self._waiting.append(callback)

    def supports(self, flag: str) -> bool:
        return flag in self.cli_flags

    def envv(self) -> list[str]:
        return [f"{key}={value}" for key, value in self.env.items()]
