"""Atrium's own notification sounds, from the freedesktop sound theme. Nothing else in the app makes noise."""

from __future__ import annotations

import os

from gi.repository import GLib, Gtk

# Setting value -> (label, freedesktop sound name)
CHOICES = {
    "none": ("No sound", None),
    "complete": ("Complete", "complete"),
    "message": ("Message", "message-new-instant"),
    "bell": ("Bell", "bell"),
    "information": ("Soft chime", "dialog-information"),
}

_playing: set = set()  # keep media objects alive until they finish


def _find(name: str) -> str | None:
    dirs = [GLib.get_user_data_dir(), *GLib.get_system_data_dirs()]
    for base in dirs:
        for theme in ("freedesktop",):
            for ext in ("oga", "ogg", "wav"):
                path = os.path.join(base, "sounds", theme, "stereo", f"{name}.{ext}")
                if os.path.isfile(path):
                    return path
    return None


def play(choice: str) -> None:
    sound = CHOICES.get(choice, (None, None))[1]
    path = _find(sound) if sound else None
    if not path:
        return
    media = Gtk.MediaFile.new_for_filename(path)
    _playing.add(media)
    media.connect("notify::ended", lambda m, _p: _playing.discard(m))
    media.play()
