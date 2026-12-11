"""Start page shown when no tab is open: continue recent work or start in a project."""

from __future__ import annotations

import hashlib
import os
from collections import OrderedDict

from gi.repository import Adw, GObject, Gtk, Pango

from . import APP_ID

AVATAR_COLORS = 9
RECENT_SESSIONS = 4
PROJECT_CARDS = 6


def avatar(name: str, size: int = 28) -> Gtk.Label:
    """A coloured initial that identifies a project consistently everywhere."""
    initial = next((c for c in name if c.isalnum()), "?").upper()
    label = Gtk.Label(label=initial, width_request=size, height_request=size, valign=Gtk.Align.CENTER, halign=Gtk.Align.START)
    label.add_css_class("avatar")
    color = int(hashlib.blake2s(name.encode(), digest_size=2).hexdigest(), 16) % AVATAR_COLORS
    label.add_css_class(f"avatar-{color}")
    if size <= 22:
        label.add_css_class("avatar-small")
    return label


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

        column = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=28, margin_top=48, margin_bottom=48, margin_start=24, margin_end=24)
        self.set_child(Adw.Clamp(maximum_size=680, child=column))

        hero = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=10, halign=Gtk.Align.CENTER)
        hero.append(Gtk.Image(icon_name=APP_ID, pixel_size=112))
        title = Gtk.Label(label="Atrium")
        title.add_css_class("title-1")
        hero.append(title)
        subtitle = Gtk.Label(label="Every Claude Code session, in one place.")
        subtitle.add_css_class("dim-label")
        hero.append(subtitle)
        start = Gtk.Button(label="New Session…", halign=Gtk.Align.CENTER, margin_top=8)
        start.add_css_class("pill")
        start.add_css_class("suggested-action")
        start.set_action_name("win.new-in-folder")
        hero.append(start)
        column.append(hero)

        self.recent_title = self._heading("Continue")
        self.recent = Gtk.ListBox(selection_mode=Gtk.SelectionMode.NONE)
        self.recent.add_css_class("boxed-list")
        self.recent.connect("row-activated", lambda _l, row: self.emit("open-session", row.session_id))
        column.append(self._section(self.recent_title, self.recent))

        self.projects_title = self._heading("Start in a project")
        self.projects = Gtk.FlowBox(
            selection_mode=Gtk.SelectionMode.NONE,
            max_children_per_line=3,
            min_children_per_line=1,
            column_spacing=12,
            row_spacing=12,
            homogeneous=True,
        )
        self.projects.connect("child-activated", lambda _f, child: self.emit("new-in-folder", child.cwd))
        column.append(self._section(self.projects_title, self.projects))

    @staticmethod
    def _heading(text: str) -> Gtk.Label:
        label = Gtk.Label(label=text, xalign=0)
        label.add_css_class("heading")
        return label

    @staticmethod
    def _section(title: Gtk.Widget, body: Gtk.Widget) -> Gtk.Box:
        box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=10)
        box.append(title)
        box.append(body)
        return box

    def set_sessions(self, sessions) -> None:
        signature = tuple((s.id, s.title, int(s.mtime // 60)) for s in sessions[:40])
        if signature == self._signature:
            return
        self._signature = signature

        while row := self.recent.get_row_at_index(0):
            self.recent.remove(row)
        for session in sessions[:RECENT_SESSIONS]:
            row = Gtk.ListBoxRow(activatable=True)
            row.session_id = session.id
            name = os.path.basename(session.cwd.rstrip(os.sep)) or session.cwd
            box = Gtk.Box(spacing=12, margin_top=10, margin_bottom=10, margin_start=12, margin_end=12)
            box.append(avatar(name, 32))
            text = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, hexpand=True, valign=Gtk.Align.CENTER)
            title = Gtk.Label(label=session.title, xalign=0, ellipsize=Pango.EllipsizeMode.END)
            meta = Gtk.Label(label=f"{name} · {self._relative_time(session.mtime)}", xalign=0, ellipsize=Pango.EllipsizeMode.END)
            meta.add_css_class("dim-label")
            meta.add_css_class("caption")
            text.append(title)
            text.append(meta)
            box.append(text)
            box.append(Gtk.Image(icon_name="go-next-symbolic"))
            row.set_child(box)
            row.update_property([Gtk.AccessibleProperty.LABEL], [f"Continue {session.title} in {name}"])
            self.recent.append(row)
        self.recent_title.set_visible(bool(sessions))
        self.recent.set_visible(bool(sessions))

        while child := self.projects.get_child_at_index(0):
            self.projects.remove(child)
        groups: OrderedDict[str, list] = OrderedDict()
        for session in sessions:
            groups.setdefault(session.cwd, []).append(session)
        for cwd, items in list(groups.items())[:PROJECT_CARDS]:
            if not os.path.isdir(cwd):
                continue
            name = os.path.basename(cwd.rstrip(os.sep)) or cwd
            card = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=8)
            card.add_css_class("project-card")
            card.append(avatar(name, 36))
            title = Gtk.Label(label=name, xalign=0, ellipsize=Pango.EllipsizeMode.END)
            title.add_css_class("heading")
            card.append(title)
            path = Gtk.Label(label=self._display_path(cwd), xalign=0, ellipsize=Pango.EllipsizeMode.MIDDLE)
            path.add_css_class("dim-label")
            path.add_css_class("caption")
            card.append(path)
            child = Gtk.FlowBoxChild(child=card)
            child.cwd = cwd
            child.set_tooltip_text(f"New session in {self._display_path(cwd)}")
            child.update_property([Gtk.AccessibleProperty.LABEL], [f"New session in {name}"])
            self.projects.append(child)
        self.projects_title.set_visible(bool(groups))
