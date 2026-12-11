"""Small JSON-backed settings and UI state, stored under the XDG config/state dirs."""

from __future__ import annotations

import json
import os
from pathlib import Path

from gi.repository import GLib

APP_DIR = "atrium"

DEFAULT_SETTINGS = {
    "font": "",
    "font_scale": 1.0,
    "extra_args": "",
    "claude_path": "",
    "restore_tabs": True,
    "notifications": True,
    "scrollback": 20000,
    "default_view": "chat",
}

DEFAULT_STATE = {
    "width": 1280,
    "height": 820,
    "maximized": False,
    "sidebar": True,
    "tabs": [],
    "active": None,
    "expanded": [],
    "last_folder": "",
}


class Store:
    def __init__(self, path: Path, defaults: dict):
        self.path = path
        self.data = dict(defaults)
        try:
            loaded = json.loads(path.read_text())
            if isinstance(loaded, dict):
                self.data.update({k: v for k, v in loaded.items() if k in defaults})
        except (OSError, ValueError):
            pass

    def __getitem__(self, key):
        return self.data[key]

    def __setitem__(self, key, value):
        self.data[key] = value

    def save(self) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.path.with_suffix(".tmp")
        tmp.write_text(json.dumps(self.data, indent=2))
        os.replace(tmp, self.path)


def settings() -> Store:
    return Store(Path(GLib.get_user_config_dir()) / APP_DIR / "settings.json", DEFAULT_SETTINGS)


def state() -> Store:
    return Store(Path(GLib.get_user_state_dir()) / APP_DIR / "state.json", DEFAULT_STATE)
