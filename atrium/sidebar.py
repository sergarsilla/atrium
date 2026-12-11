"""Project-grouped session list with search."""

from __future__ import annotations

import os
import time
from collections import OrderedDict

from gi.repository import GLib, GObject, Gtk, Pango

from .sessions import Session

COLLAPSED_LIMIT = 5
DEFAULT_EXPANDED = 4


def relative_time(timestamp: float) -> str:
    delta = max(0, time.time() - timestamp)
    if delta < 60:
        return "just now"
    for size, unit in ((86400 * 7, "w"), (86400, "d"), (3600, "h"), (60, "min")):
        if delta >= size:
            return f"{int(delta // size)} {unit} ago"
    return ""


def display_path(path: str) -> str:
    home = os.path.expanduser("~")
    if path == home:
        return "~"
    if path.startswith(home + os.sep):
        return "~" + path[len(home):]
    return path


class ProjectRow(Gtk.ListBoxRow):
    def __init__(self, cwd: str, expanded: bool, count: int, on_new):
        super().__init__(selectable=False, activatable=True)
        self.cwd = cwd
        self.add_css_class("project-row")
        box = Gtk.Box(spacing=6, margin_start=4)
        chevron = Gtk.Image.new_from_icon_name("pan-down-symbolic" if expanded else "pan-end-symbolic")
        chevron.add_css_class("dim-label")
        name = Gtk.Label(
            label=os.path.basename(cwd.rstrip(os.sep)) or cwd,
            xalign=0,
            hexpand=True,
            ellipsize=Pango.EllipsizeMode.END,
        )
        name.add_css_class("heading")
        badge = Gtk.Label(label=str(count))
        badge.add_css_class("dim-label")
        badge.add_css_class("caption")
        new = Gtk.Button(icon_name="list-add-symbolic", tooltip_text=f"New session in {display_path(cwd)}")
        new.add_css_class("flat")
        new.add_css_class("circular")
        new.connect("clicked", lambda *_: on_new(cwd))
        for child in (chevron, name, badge, new):
            box.append(child)
        self.set_child(box)
        self.set_tooltip_text(display_path(cwd))


class SessionRow(Gtk.ListBoxRow):
    def __init__(self, session: Session, status: str):
        super().__init__()
        self.session = session
        self.add_css_class("session-row")
        box = Gtk.Box(spacing=8, margin_start=22)
        dot = Gtk.Box(valign=Gtk.Align.CENTER)
        dot.add_css_class("status-dot")
        if status:
            dot.add_css_class(status)
        title = Gtk.Label(label=session.title, xalign=0, ellipsize=Pango.EllipsizeMode.END, hexpand=True)
        when = Gtk.Label(label=relative_time(session.mtime), xalign=1)
        when.add_css_class("dim-label")
        when.add_css_class("caption")
        for child in (dot, title, when):
            box.append(child)
        self.set_child(box)
        self.set_tooltip_text(session.title)


class MoreRow(Gtk.ListBoxRow):
    def __init__(self, cwd: str, hidden: int):
        super().__init__(selectable=False)
        self.cwd = cwd
        label = Gtk.Label(label=f"Show {hidden} more", xalign=0, margin_start=38)
        label.add_css_class("dim-label")
        label.add_css_class("caption")
        self.set_child(label)


class Sidebar(Gtk.Box):
    __gsignals__ = {
        "open-session": (GObject.SignalFlags.RUN_FIRST, None, (str,)),
        "new-in-folder": (GObject.SignalFlags.RUN_FIRST, None, (str,)),
        "session-menu": (GObject.SignalFlags.RUN_FIRST, None, (str, Gtk.Widget, float, float)),
    }

    def __init__(self, expanded: list[str]):
        super().__init__(orientation=Gtk.Orientation.VERTICAL)
        self.sessions: list[Session] = []
        self.status: dict[str, str] = {}
        self.expanded = set(expanded)
        self.show_all: set[str] = set()
        self.active_id: str | None = None
        self._first_load = not expanded
        self._signature = None

        self.search = Gtk.SearchEntry(placeholder_text="Search sessions", margin_start=8, margin_end=8, margin_bottom=6)
        self.search.connect("search-changed", lambda *_: self.rebuild(force=True))
        self.search.connect("stop-search", lambda *_: self.search.set_text(""))
        self.append(self.search)

        self.list = Gtk.ListBox(selection_mode=Gtk.SelectionMode.SINGLE)
        self.list.add_css_class("navigation-sidebar")
        self.list.connect("row-activated", self._on_row_activated)
        click = Gtk.GestureClick(button=3)
        click.connect("pressed", self._on_right_click)
        self.list.add_controller(click)

        self.placeholder = Gtk.Label(label="No sessions yet", margin_top=24)
        self.placeholder.add_css_class("dim-label")
        self.list.set_placeholder(self.placeholder)

        scroller = Gtk.ScrolledWindow(vexpand=True, hscrollbar_policy=Gtk.PolicyType.NEVER, child=self.list)
        self.append(scroller)

    # ---- data -----------------------------------------------------------

    def set_sessions(self, sessions: list[Session]) -> None:
        self.sessions = sessions
        if self._first_load and sessions:
            self._first_load = False
            for cwd in list(OrderedDict.fromkeys(s.cwd for s in sessions))[:DEFAULT_EXPANDED]:
                self.expanded.add(cwd)
        self.rebuild()

    def set_status(self, status: dict[str, str], active_id: str | None) -> None:
        self.status = status
        self.active_id = active_id
        self.rebuild()

    def _groups(self) -> OrderedDict[str, list[Session]]:
        query = self.search.get_text().strip().lower()
        groups: OrderedDict[str, list[Session]] = OrderedDict()
        for session in self.sessions:
            if query and query not in session.title.lower() and query not in session.cwd.lower():
                continue
            groups.setdefault(session.cwd, []).append(session)
        return groups

    # ---- rendering ------------------------------------------------------

    def rebuild(self, force: bool = False) -> None:
        searching = bool(self.search.get_text().strip())
        groups = self._groups()
        signature = (
            tuple((s.id, s.title, int(s.mtime // 60)) for items in groups.values() for s in items),
            tuple(sorted(self.status.items())),
            self.active_id,
            tuple(sorted(self.expanded)),
            tuple(sorted(self.show_all)),
            searching,
            int(time.time() // 60),
        )
        if signature == self._signature and not force:
            return
        self._signature = signature

        adjustment = self.list.get_parent().get_vadjustment() if self.list.get_parent() else None
        scroll = adjustment.get_value() if adjustment else 0
        self.list.remove_all()
        selected = None
        for cwd, items in groups.items():
            expanded = searching or cwd in self.expanded
            self.list.append(ProjectRow(cwd, expanded, len(items), lambda c: self.emit("new-in-folder", c)))
            if not expanded:
                continue
            visible = items if (searching or cwd in self.show_all) else items[:COLLAPSED_LIMIT]
            for session in visible:
                row = SessionRow(session, self.status.get(session.id, ""))
                self.list.append(row)
                if session.id == self.active_id:
                    selected = row
            hidden = len(items) - len(visible)
            if hidden > 0:
                self.list.append(MoreRow(cwd, hidden))
        self.list.select_row(selected)
        if adjustment:
            GLib.idle_add(lambda: adjustment.set_value(scroll) or GLib.SOURCE_REMOVE)

    # ---- events ---------------------------------------------------------

    def _on_row_activated(self, _list, row) -> None:
        if isinstance(row, SessionRow):
            self.emit("open-session", row.session.id)
        elif isinstance(row, ProjectRow):
            self.expanded.symmetric_difference_update({row.cwd})
            self.rebuild()
        elif isinstance(row, MoreRow):
            self.show_all.add(row.cwd)
            self.rebuild()

    def _on_right_click(self, gesture, _n, x, y) -> None:
        row = self.list.get_row_at_y(int(y))
        if isinstance(row, SessionRow):
            gesture.set_state(Gtk.EventSequenceState.CLAIMED)
            self.emit("session-menu", row.session.id, self.list, x, y)

    def session(self, session_id: str) -> Session | None:
        return next((s for s in self.sessions if s.id == session_id), None)

    def focus_search(self) -> None:
        self.search.grab_focus()
