"""Start page shown when no tab is open: recent sessions and projects, nothing else."""

from __future__ import annotations

import hashlib
import os
from collections import OrderedDict

from gi.repository import Adw, GObject, Gtk, Pango

from . import APP_ID

AVATAR_COLORS = 9
RECENT_SESSIONS = 6
PROJECTS = 8


def avatar(name: str, size: int = 28) -> Gtk.Label:
    """A coloured initial that identifies a project consistently everywhere."""
    initial = next((c for c in name if c.isalnum()), "?").upper()
    label = Gtk.Label(label=initial, width_request=size, height_request=size, valign=Gtk.Align.CENTER, halign=Gtk.Align.START)
    label.add_css_class("avatar")
    color = int(hashlib.blake2s(name.encode(), digest_size=2).hexdigest(), 16) % AVATAR_COLORS
    label.add_css_class(f"avatar-{color}")
    if size <= 22:
        label.add_css_class("avatar-small")
    elif size >= 48:
        label.add_css_class("avatar-large")
    return label


def _row(lead: Gtk.Widget, title: str, meta: list[str], trail_icon: str) -> Gtk.ListBoxRow:
    row = Gtk.ListBoxRow(activatable=True)
    box = Gtk.Box(spacing=12, margin_top=9, margin_bottom=9, margin_start=12, margin_end=12)
    box.append(lead)
    text = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=2, hexpand=True, valign=Gtk.Align.CENTER)
    heading = Gtk.Label(label=title, xalign=0, ellipsize=Pango.EllipsizeMode.END)
    text.append(heading)
    details = Gtk.Box(spacing=14)
    for part in meta:
        label = Gtk.Label(label=part, xalign=0, ellipsize=Pango.EllipsizeMode.MIDDLE)
        label.add_css_class("meta")
        details.append(label)
    text.append(details)
    box.append(text)
    icon = Gtk.Image(icon_name=trail_icon)
    icon.add_css_class("dim-label")
    box.append(icon)
    row.set_child(box)
    return row


class HomePage(Gtk.ScrolledWindow):
    __gsignals__ = {
        "open-session": (GObject.SignalFlags.RUN_FIRST, None, (str,)),
        "new-in-folder": (GObject.SignalFlags.RUN_FIRST, None, (str,)),
    }

    def __init__(self, relative_time, display_path):
        super().__init__(hscrollbar_policy=Gtk.PolicyType.NEVER)
        self._relative_time = relative_time
        self._display_path = display_path
        self._signature = None

        column = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=32, margin_top=40, margin_bottom=40, margin_start=24, margin_end=24)
        self.set_child(Adw.Clamp(maximum_size=720, child=column))

        top = Gtk.Box(spacing=14)
        top.append(Gtk.Image(icon_name=APP_ID, pixel_size=48))
        title = Gtk.Label(label="Atrium", xalign=0, hexpand=True, valign=Gtk.Align.CENTER)
        title.add_css_class("home-title")
        top.append(title)
        start = Gtk.Button(label="New Session", valign=Gtk.Align.CENTER, tooltip_text="Start Claude Code in a folder (Ctrl+Shift+O)")
        start.add_css_class("suggested-action")
        start.set_action_name("win.new-in-folder")
        top.append(start)
        column.append(top)

        self.recent = self._list(lambda row: self.emit("open-session", row.session_id))
        self.recent_section = self._section("Continue", self.recent)
        column.append(self.recent_section)

        self.projects = self._list(lambda row: self.emit("new-in-folder", row.cwd))
        self.projects_section = self._section("Start in a project", self.projects)
        column.append(self.projects_section)

    @staticmethod
    def _list(on_activate) -> Gtk.ListBox:
        listbox = Gtk.ListBox(selection_mode=Gtk.SelectionMode.NONE)
        listbox.add_css_class("boxed-list")
        listbox.connect("row-activated", lambda _l, row: on_activate(row))
        return listbox

    @staticmethod
    def _section(title: str, body: Gtk.Widget) -> Gtk.Box:
        box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=10)
        label = Gtk.Label(label=title, xalign=0)
        label.add_css_class("section-title")
        box.append(label)
        box.append(body)
        return box

    @staticmethod
    def _clear(listbox: Gtk.ListBox) -> None:
        while row := listbox.get_row_at_index(0):
            listbox.remove(row)

    def set_sessions(self, sessions) -> None:
        signature = tuple((s.id, s.title, int(s.mtime // 60)) for s in sessions[:60])
        if signature == self._signature:
            return
        self._signature = signature

        self._clear(self.recent)
        for session in sessions[:RECENT_SESSIONS]:
            name = os.path.basename(session.cwd.rstrip(os.sep)) or session.cwd
            row = _row(avatar(name, 30), session.title, [name, self._relative_time(session.mtime)], "go-next-symbolic")
            row.session_id = session.id
            row.update_property([Gtk.AccessibleProperty.LABEL], [f"Continue {session.title} in {name}"])
            self.recent.append(row)
        self.recent_section.set_visible(bool(sessions))

        self._clear(self.projects)
        groups: OrderedDict[str, list] = OrderedDict()
        for session in sessions:
            groups.setdefault(session.cwd, []).append(session)
        shown = 0
        for cwd, items in groups.items():
            if shown >= PROJECTS:
                break
            if not os.path.isdir(cwd):
                continue
            name = os.path.basename(cwd.rstrip(os.sep)) or cwd
            count = "1 session" if len(items) == 1 else f"{len(items)} sessions"
            row = _row(avatar(name, 30), name, [self._display_path(cwd), count], "list-add-symbolic")
            row.cwd = cwd
            row.set_tooltip_text(f"New session in {self._display_path(cwd)}")
            row.update_property([Gtk.AccessibleProperty.LABEL], [f"New session in {name}"])
            self.projects.append(row)
            shown += 1
        self.projects_section.set_visible(shown > 0)
