"""Small JSON-backed settings and UI state, stored under the XDG config/state dirs."""

from __future__ import annotations

import json
import logging
import os
import tempfile
from pathlib import Path

from gi.repository import GLib

APP_DIR = "atrium"

log = logging.getLogger(__name__)

DEFAULT_SETTINGS = {
    "font": "",
    "font_scale": 1.0,
    "extra_args": "",
    "claude_path": "",
    "restore_tabs": True,
    "notifications": True,
    "notify_done": True,
    "notify_attention": True,
    "notify_background_only": True,
    "sound_done": "complete",
    "sound_attention": "message",
    "scrollback": 20000,
    "default_view": "chat",
    "chrome": "auto",
    "prune_screenshots": True,
    "accounts": [],
    "main_account_name": "",
    "active_account": "",
    "auto_switch_account": False,
}

DEFAULT_STATE = {
    "width": 1280,
    "height": 820,
    "maximized": False,
    "sidebar": True,
    "sidebar_width": 300,
    "tabs": [],
    "active": None,
    "expanded": [],
    "last_folder": "",
    "trusted": [],
    "starred": [],
    "archived": [],
    "titles": {},
    "sidebar_mode": "recent",
}


class Store:
    def __init__(self, path: Path, defaults: dict):
        self.path = path
        self.data = dict(defaults)
        try:
            loaded = json.loads(path.read_text())
            if isinstance(loaded, dict):
                # Keep only known keys whose type matches the default (ints may stand in for floats).
                for key, value in loaded.items():
                    default = defaults.get(key)
                    if key in defaults and (default is None or isinstance(value, type(default))
                                            or (isinstance(default, float) and isinstance(value, int) and not isinstance(value, bool))):
                        self.data[key] = value
        except (OSError, ValueError):
            pass

    def __getitem__(self, key):
        return self.data[key]

    def __setitem__(self, key, value):
        self.data[key] = value

    def save(self) -> None:
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
            fd, tmp = tempfile.mkstemp(dir=self.path.parent, prefix=".", suffix=".tmp")  # created 0600
            try:
                with os.fdopen(fd, "w") as handle:
                    json.dump(self.data, handle, indent=2)
                    handle.flush()
                    os.fsync(handle.fileno())
                os.replace(tmp, self.path)
            except BaseException:
                os.unlink(tmp)
                raise
        except OSError as error:
            log.warning("could not save %s: %s", self.path, error)


def settings() -> Store:
    return Store(Path(GLib.get_user_config_dir()) / APP_DIR / "settings.json", DEFAULT_SETTINGS)


def state() -> Store:
    return Store(Path(GLib.get_user_state_dir()) / APP_DIR / "state.json", DEFAULT_STATE)
