"""The top of a new chat: who/where you are working, from the repository's real state."""

from __future__ import annotations

import os
import subprocess
import threading

from gi.repository import GLib, GObject, Gtk, Pango

from .home import avatar
from .sidebar import display_path

GIT_SAFE = ["git", "-c", "core.fsmonitor=false", "-c", "core.hooksPath=/dev/null"]


def repo_state(cwd: str) -> dict:
    """Branch and number of changed files, or {} outside a git repository."""
    try:
        out = subprocess.run(
            [*GIT_SAFE, "-C", cwd, "status", "--porcelain=v1", "--branch"],
            capture_output=True, timeout=4, check=True,
        ).stdout.decode(errors="replace").splitlines()
    except (OSError, subprocess.SubprocessError):
        return {}
    branch = ""
    if out and out[0].startswith("## "):
        head = out[0][3:]
        branch = head.split("...")[0].replace("No commits yet on ", "")
    return {"branch": branch, "changes": sum(1 for line in out[1:] if line.strip())}


class ProjectStart(Gtk.Box):
    """Signals carry text for the composer, or a session id to open."""

    __gsignals__ = {
        "insert": (GObject.SignalFlags.RUN_FIRST, None, (str,)),
        "open-session": (GObject.SignalFlags.RUN_FIRST, None, (str,)),
    }

    def __init__(self, cwd: str, previous=None):
        super().__init__(orientation=Gtk.Orientation.VERTICAL, spacing=14, margin_top=72, halign=Gtk.Align.START)
        self.cwd = cwd
        name = os.path.basename(cwd.rstrip(os.sep)) or cwd

        header = Gtk.Box(spacing=14)
        header.append(avatar(name, 52))
        text = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=3, valign=Gtk.Align.CENTER)
        title = Gtk.Label(label=name, xalign=0, ellipsize=Pango.EllipsizeMode.END)
        title.add_css_class("home-title")
        text.append(title)
        self.facts = Gtk.Box(spacing=14)
        path = Gtk.Label(label=display_path(cwd), xalign=0, ellipsize=Pango.EllipsizeMode.MIDDLE)
        path.add_css_class("meta")
        self.facts.append(path)
        text.append(self.facts)
        header.append(text)
        self.append(header)

        self.actions = Gtk.Box(spacing=8, margin_top=6)
        self.append(self.actions)
        self._previous = previous
        threading.Thread(target=lambda: GLib.idle_add(self._show_state, repo_state(cwd)), daemon=True).start()

    def _fact(self, text: str) -> None:
        label = Gtk.Label(label=text, xalign=0)
        label.add_css_class("meta")
        self.facts.append(label)

    def _action(self, label: str, on_click) -> None:
        button = Gtk.Button(label=label)
        button.add_css_class("context-action")
        button.connect("clicked", lambda *_: on_click())
        self.actions.append(button)

    def _show_state(self, state: dict) -> bool:
        if state.get("branch"):
            self._fact(state["branch"])
        changes = state.get("changes", 0)
        if state:
            self._fact("clean" if not changes else ("1 changed file" if changes == 1 else f"{changes} changed files"))
        if changes:
            self._action("Review the uncommitted changes", lambda: self.emit("insert", "Review my uncommitted changes"))
        if not os.path.exists(os.path.join(self.cwd, "CLAUDE.md")):
            self._action("Create CLAUDE.md", lambda: self.emit("insert", "/init"))
        if self._previous:
            title = self._previous.title if len(self._previous.title) <= 40 else self._previous.title[:39].rstrip() + "…"
            sid = self._previous.id
            self._action(f"Continue “{title}”", lambda: self.emit("open-session", sid))
        self.actions.set_visible(self.actions.get_first_child() is not None)
        return GLib.SOURCE_REMOVE
