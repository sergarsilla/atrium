"""Session list: recents or projects, starred and archived, plus plan usage."""

from __future__ import annotations

import os
import time
from collections import OrderedDict
from datetime import datetime

from gi.repository import Gdk, GLib, GObject, Gtk, Pango

from .home import avatar
from .sessions import Session

COLLAPSED_LIMIT = 5
DEFAULT_EXPANDED = 4
RECENT_PAGE = 60


def relative_time(timestamp: float) -> str:
    """Compact age for dense lists: 'now', '12m', '3h', '2d', '5w'."""
    delta = max(0, time.time() - timestamp)
    if delta < 60:
        return "now"
    for size, unit in ((86400 * 7, "w"), (86400, "d"), (3600, "h"), (60, "m")):
        if delta >= size:
            return f"{int(delta // size)}{unit}"
    return ""


def display_path(path: str) -> str:
    home = os.path.expanduser("~")
    if path == home:
        return "~"
    if path.startswith(home + os.sep):
        return "~" + path[len(home):]
    return path


def project_name(cwd: str) -> str:
    return os.path.basename(cwd.rstrip(os.sep)) or cwd


class HeaderRow(Gtk.ListBoxRow):
    """A section caption; activatable only when it toggles something."""

    def __init__(self, text: str, key: str | None = None, expanded: bool | None = None):
        super().__init__(selectable=False, activatable=key is not None)
        self.key = key
        self.add_css_class("section-row")
        box = Gtk.Box(spacing=6, margin_start=6)
        if expanded is not None:
            chevron = Gtk.Image.new_from_icon_name("pan-down-symbolic" if expanded else "pan-end-symbolic")
            chevron.add_css_class("dim-label")
            box.append(chevron)
        label = Gtk.Label(label=text, xalign=0)
        label.add_css_class("section-caption")
        box.append(label)
        self.set_child(box)


class ProjectRow(Gtk.ListBoxRow):
    def __init__(self, cwd: str, expanded: bool, count: int, on_new, label: str):
        super().__init__(selectable=False, activatable=True)
        self.cwd = cwd
        self.add_css_class("project-row")
        box = Gtk.Box(spacing=6, margin_start=4)
        chevron = Gtk.Image.new_from_icon_name("pan-down-symbolic" if expanded else "pan-end-symbolic")
        chevron.add_css_class("dim-label")
        name = Gtk.Label(label=label, xalign=0, hexpand=True, ellipsize=Pango.EllipsizeMode.END)
        name.add_css_class("heading")
        badge = Gtk.Label(label=str(count))
        badge.add_css_class("meta")
        new = Gtk.Button(icon_name="list-add-symbolic", tooltip_text=f"New session in {display_path(cwd)}")
        new.update_property([Gtk.AccessibleProperty.LABEL], [f"New session in {display_path(cwd)}"])
        new.add_css_class("flat")
        new.add_css_class("circular")
        new.connect("clicked", lambda *_: on_new(cwd))
        for child in (chevron, avatar(label, 22), name, badge, new):
            box.append(child)
        self.set_child(box)
        self.set_tooltip_text(display_path(cwd))
        self.update_property([Gtk.AccessibleProperty.LABEL], [f"Project {label}, {count} sessions, {'expanded' if expanded else 'collapsed'}"])


class SessionRow(Gtk.ListBoxRow):
    def __init__(self, session: Session, title: str, status: str, show_project: bool, starred: bool):
        super().__init__()
        self.session = session
        self.title = title
        self.add_css_class("session-row")
        box = Gtk.Box(spacing=8, margin_start=6 if show_project else 22)
        self.dot = Gtk.Box(valign=Gtk.Align.CENTER)
        self.dot.add_css_class("status-mark")
        self.status = ""
        box.append(self.dot)
        if show_project:
            box.append(avatar(project_name(session.cwd), 18))
        label = Gtk.Label(label=title, xalign=0, ellipsize=Pango.EllipsizeMode.END, hexpand=True)
        box.append(label)
        if starred:
            star = Gtk.Image.new_from_icon_name("starred-symbolic")
            star.add_css_class("star-mark")
            box.append(star)
        self.when = Gtk.Label(label=relative_time(session.mtime), xalign=1)
        self.when.add_css_class("meta")
        box.append(self.when)
        self.set_child(box)
        self.set_tooltip_text(f"{title}\n{display_path(session.cwd)}")
        self.set_status(status)

    def set_status(self, status: str) -> None:
        if self.status:
            self.dot.remove_css_class(self.status)
        self.status = status
        if status:
            self.dot.add_css_class(status)
        self.update_property([Gtk.AccessibleProperty.LABEL], [f"{self.title}{', ' + status if status else ''}"])

    def refresh_time(self) -> None:
        self.when.set_label(relative_time(self.session.mtime))


class MoreRow(Gtk.ListBoxRow):
    def __init__(self, key: str, hidden: int):
        super().__init__(selectable=False)
        self.key = key
        label = Gtk.Label(label=f"Show {hidden} more", xalign=0, margin_start=22)
        label.add_css_class("dim-label")
        label.add_css_class("caption")
        self.set_child(label)


class UsageMeter(Gtk.Box):
    """The plan's rolling limits as reported by the CLI (5-hour and weekly)."""

    WARN_AT = 85

    WINDOWS = (("five_hour", "5-hour limit"), ("seven_day", "Weekly limit"))

    def __init__(self):
        super().__init__(orientation=Gtk.Orientation.VERTICAL, spacing=10, visible=False, width_request=260)
        self.add_css_class("usage-meter")
        self.peak = 0.0
        self.rows = {}
        self.account = Gtk.Label(xalign=0, visible=False)
        self.account.add_css_class("caption-heading")
        self.append(self.account)
        for key, label in self.WINDOWS:
            box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=4)
            head = Gtk.Box(spacing=6)
            name = Gtk.Label(label=label, xalign=0, hexpand=True)
            name.add_css_class("caption")
            value = Gtk.Label(xalign=1)
            value.add_css_class("meta")
            head.append(name)
            head.append(value)
            bar = Gtk.LevelBar(min_value=0, max_value=100)
            bar.add_offset_value("low", 60)
            bar.add_offset_value("high", 85)
            bar.add_offset_value("full", 100)
            box.append(head)
            box.append(bar)
            self.append(box)
            self.rows[key] = (box, value, bar)

    def update(self, data: dict, account: str = "") -> None:
        self.account.set_label(account)
        self.account.set_visible(bool(account))
        limits = data.get("rate_limits") if isinstance(data, dict) else None
        if not isinstance(limits, dict):
            self.set_visible(False)
            return
        shown = False
        self.peak = 0.0
        for key, _label in self.WINDOWS:
            box, value, bar = self.rows[key]
            window = limits.get(key)
            if not isinstance(window, dict) or window.get("utilization") is None:
                box.set_visible(False)
                continue
            try:
                used = float(window.get("utilization_precise") or window.get("utilization") or 0)
            except (TypeError, ValueError):
                box.set_visible(False)
                continue
            bar.set_value(min(100.0, used))
            self.peak = max(self.peak, used)
            value.set_label(f"{used:.0f}%")
            resets = window.get("resets_at")
            when = ""
            if resets:
                try:
                    when = datetime.fromisoformat(resets).astimezone().strftime("%a %H:%M")
                except ValueError:
                    when = ""
            box.set_tooltip_text(f"Resets {when}" if when else None)
            box.set_visible(True)
            shown = True
        self.set_visible(shown)


class Sidebar(Gtk.Box):
    __gsignals__ = {
        "open-session": (GObject.SignalFlags.RUN_FIRST, None, (str, str)),
        "new-in-folder": (GObject.SignalFlags.RUN_FIRST, None, (str,)),
        "session-menu": (GObject.SignalFlags.RUN_FIRST, None, (str, Gtk.Widget, float, float)),
        "changed": (GObject.SignalFlags.RUN_FIRST, None, ()),
    }

    def __init__(self, state):
        super().__init__(orientation=Gtk.Orientation.VERTICAL)
        self.state = state
        self.sessions: list[Session] = []
        self.status: dict[str, str] = {}
        # state.json is user-editable: keep only well-typed entries.
        strings = lambda items: {x for x in items if isinstance(x, str)}
        self.expanded = strings(state["expanded"])
        self.starred = strings(state["starred"])
        self.archived = strings(state["archived"])
        self.titles: dict[str, str] = {k: v for k, v in state["titles"].items() if isinstance(k, str) and isinstance(v, str)}
        self.mode = state["sidebar_mode"] if state["sidebar_mode"] in ("recent", "projects") else "recent"
        self.show_all: set[str] = set()
        self.show_archived = False
        self.active_id: str | None = None
        self._first_load = not self.expanded
        self._signature = None

        new = Gtk.Button(margin_start=8, margin_end=8, margin_bottom=6, tooltip_text="Start Claude Code in a folder (Ctrl+Shift+O)")
        new_box = Gtk.Box(spacing=10)
        new_box.append(Gtk.Image.new_from_icon_name("list-add-symbolic"))
        new_box.append(Gtk.Label(label="New session", xalign=0, hexpand=True))
        new.set_child(new_box)
        new.add_css_class("flat")
        new.add_css_class("new-session")
        new.set_action_name("win.new-in-folder")
        self.append(new)

        switch = Gtk.Box(halign=Gtk.Align.FILL, margin_start=8, margin_end=8, margin_bottom=6, homogeneous=True)
        switch.add_css_class("linked")
        self.recent_toggle = Gtk.ToggleButton(label="Recents", active=self.mode == "recent")
        self.projects_toggle = Gtk.ToggleButton(label="Projects", group=self.recent_toggle, active=self.mode == "projects")
        self.recent_toggle.connect("toggled", self._on_mode)
        switch.append(self.recent_toggle)
        switch.append(self.projects_toggle)
        self.append(switch)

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
        middle = Gtk.GestureClick(button=2)
        middle.connect("pressed", self._on_middle_click)
        self.list.add_controller(middle)
        keys = Gtk.EventControllerKey()
        keys.connect("key-pressed", self._on_key)
        self.list.add_controller(keys)
        GLib.timeout_add_seconds(60, self._refresh_times)

        self.placeholder = Gtk.Label(label="No sessions yet", margin_top=24)
        self.placeholder.add_css_class("dim-label")
        self.list.set_placeholder(self.placeholder)

        scroller = Gtk.ScrolledWindow(vexpand=True, hscrollbar_policy=Gtk.PolicyType.NEVER, child=self.list)
        self.append(scroller)

        self.usage = UsageMeter()

    # ---- persistence ----------------------------------------------------

    def _persist(self) -> None:
        self.state["expanded"] = sorted(self.expanded)
        self.state["starred"] = sorted(self.starred)
        self.state["archived"] = sorted(self.archived)
        self.state["titles"] = dict(self.titles)
        self.state["sidebar_mode"] = self.mode
        self.state.save()
        self.emit("changed")

    def title_of(self, session: Session) -> str:
        return self.titles.get(session.id) or session.title

    def toggle_star(self, session_id: str) -> None:
        self.starred.symmetric_difference_update({session_id})
        self.archived.discard(session_id)
        self._persist()
        self.rebuild(force=True)

    def toggle_archive(self, session_id: str) -> None:
        self.archived.symmetric_difference_update({session_id})
        self.starred.discard(session_id)
        self._persist()
        self.rebuild(force=True)

    def rename(self, session_id: str, title: str) -> None:
        title = " ".join("".join(c for c in title if c.isprintable() or c.isspace()).split())[:120]
        if title:
            self.titles[session_id] = title
        else:
            self.titles.pop(session_id, None)
        self._persist()
        self.rebuild(force=True)

    def forget(self, session_id: str) -> None:
        for collection in (self.starred, self.archived):
            collection.discard(session_id)
        self.titles.pop(session_id, None)
        self.sessions = [s for s in self.sessions if s.id != session_id]
        self._persist()
        self.rebuild(force=True)

    def set_usage(self, data: dict, account: str = "") -> None:
        self.usage.update(data, account)
        self.emit("changed")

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
        changed_active = active_id != self.active_id
        self.active_id = active_id
        active = self.session(active_id) if active_id else None
        if self.mode == "projects" and active and active.cwd not in self.expanded and active.id not in self.starred:
            self.expanded.add(active.cwd)
            self.rebuild()
            return
        # Status marks and selection change often: update rows in place to keep focus and scroll.
        for row in self._session_rows():
            row.set_status(status.get(row.session.id, ""))
            if changed_active and row.session.id == active_id:
                self.list.select_row(row)

    def _matches(self, session: Session, query: str) -> bool:
        return not query or query in self.title_of(session).lower() or query in session.cwd.lower()

    # ---- rendering ------------------------------------------------------

    def rebuild(self, force: bool = False) -> None:
        query = self.search.get_text().strip().lower()
        visible = [s for s in self.sessions if self._matches(s, query)]
        signature = (
            tuple((s.id, self.title_of(s)) for s in visible),
            self.mode,
            tuple(sorted(self.expanded)),
            tuple(sorted(self.show_all)),
            tuple(sorted(self.starred)),
            tuple(sorted(self.archived)),
            self.show_archived,
            bool(query),
        )
        if signature == self._signature and not force:
            for row in self._session_rows():
                fresh = self.session(row.session.id)
                if fresh:
                    row.session = fresh
                    row.refresh_time()
            return
        self._signature = signature
        self.placeholder.set_label("No matching sessions" if query else "No sessions yet")
        focused = self.list.get_focus_child()
        focused_key = focused.session.id if isinstance(focused, SessionRow) else getattr(focused, "cwd", None)

        adjustment = self.list.get_parent().get_vadjustment() if self.list.get_parent() else None
        scroll = adjustment.get_value() if adjustment else 0
        self.list.remove_all()
        self._selected = None

        starred = [s for s in visible if s.id in self.starred and s.id not in self.archived]
        archived = [s for s in visible if s.id in self.archived]
        regular = [s for s in visible if s.id not in self.starred and s.id not in self.archived]

        if starred:
            self.list.append(HeaderRow("Starred"))
            for session in starred:
                self._add_session(session, show_project=True)

        if self.mode == "recent":
            if regular:
                self.list.append(HeaderRow("Recents"))
            limit = len(regular) if (query or "recent" in self.show_all) else RECENT_PAGE
            for session in regular[:limit]:
                self._add_session(session, show_project=True)
            if len(regular) > limit:
                self.list.append(MoreRow("recent", len(regular) - limit))
        else:
            self._render_projects(regular, bool(query))

        if archived:
            self.list.append(HeaderRow(f"Archived  {len(archived)}", key="archived", expanded=self.show_archived or bool(query)))
            if self.show_archived or query:
                for session in archived:
                    self._add_session(session, show_project=True)

        self.list.select_row(self._selected)
        if focused_key:
            row = self.list.get_first_child()
            while row:
                key = row.session.id if isinstance(row, SessionRow) else getattr(row, "cwd", None)
                if key == focused_key:
                    row.grab_focus()
                    break
                row = row.get_next_sibling()
        if adjustment:
            GLib.idle_add(lambda: adjustment.set_value(scroll) or GLib.SOURCE_REMOVE)

    def _add_session(self, session: Session, show_project: bool) -> None:
        row = SessionRow(session, self.title_of(session), self.status.get(session.id, ""), show_project, session.id in self.starred)
        self.list.append(row)
        if session.id == self.active_id:
            self._selected = row

    def _render_projects(self, sessions: list[Session], searching: bool) -> None:
        groups: OrderedDict[str, list[Session]] = OrderedDict()
        for session in sessions:
            groups.setdefault(session.cwd, []).append(session)
        names = self._project_labels(groups.keys())
        for cwd, items in groups.items():
            expanded = searching or cwd in self.expanded
            self.list.append(ProjectRow(cwd, expanded, len(items), lambda c: self.emit("new-in-folder", c), names[cwd]))
            if not expanded:
                continue
            shown = items if (searching or cwd in self.show_all) else items[:COLLAPSED_LIMIT]
            for session in shown:
                self._add_session(session, show_project=False)
            if len(items) > len(shown):
                self.list.append(MoreRow(cwd, len(items) - len(shown)))

    # ---- events ---------------------------------------------------------

    def _on_mode(self, toggle) -> None:
        self.mode = "recent" if self.recent_toggle.get_active() else "projects"
        self._persist()
        self.rebuild(force=True)

    @staticmethod
    def _target() -> str:
        """Browser rules: plain = this tab, Ctrl = background tab, Ctrl+Shift = new tab in front."""
        seat = Gdk.Display.get_default().get_default_seat()
        keyboard = seat.get_keyboard() if seat else None
        state = keyboard.get_modifier_state() if keyboard else 0
        if state & Gdk.ModifierType.CONTROL_MASK:
            return "foreground" if state & Gdk.ModifierType.SHIFT_MASK else "background"
        return "current"

    def _on_middle_click(self, gesture, _n, _x, y) -> None:
        row = self.list.get_row_at_y(int(y))
        if isinstance(row, SessionRow):
            gesture.set_state(Gtk.EventSequenceState.CLAIMED)
            self.emit("open-session", row.session.id, "background")

    def _on_row_activated(self, _list, row) -> None:
        if isinstance(row, SessionRow):
            self.emit("open-session", row.session.id, self._target())
        elif isinstance(row, ProjectRow):
            self.expanded.symmetric_difference_update({row.cwd})
            self._persist()
            self.rebuild()
        elif isinstance(row, MoreRow):
            self.show_all.add(row.key)
            self.rebuild()
        elif isinstance(row, HeaderRow) and row.key == "archived":
            self.show_archived = not self.show_archived
            self.rebuild()

    def _session_rows(self):
        row = self.list.get_first_child()
        while row:
            if isinstance(row, SessionRow):
                yield row
            row = row.get_next_sibling()

    def _refresh_times(self) -> bool:
        for row in self._session_rows():
            row.refresh_time()
        return GLib.SOURCE_CONTINUE

    @staticmethod
    def _project_labels(cwds) -> dict[str, str]:
        """Folder names, with the parent added when two projects share a name."""
        cwds = list(cwds)
        base = {c: project_name(c) for c in cwds}
        counts: dict[str, int] = {}
        for name in base.values():
            counts[name] = counts.get(name, 0) + 1
        labels = {}
        for cwd, name in base.items():
            parent = os.path.basename(os.path.dirname(cwd.rstrip(os.sep)))
            labels[cwd] = f"{parent}/{name}" if counts[name] > 1 and parent else name
        return labels

    def _on_key(self, _controller, keyval, _code, state) -> bool:
        menu_key = keyval == Gdk.KEY_Menu or (keyval == Gdk.KEY_F10 and state & Gdk.ModifierType.SHIFT_MASK)
        row = self.list.get_focus_child() or self.list.get_selected_row()
        if menu_key and isinstance(row, SessionRow):
            bounds = row.compute_bounds(self.list)
            y = bounds[1].get_y() + bounds[1].get_height() / 2 if bounds[0] else 0
            self.emit("session-menu", row.session.id, self.list, 40.0, float(y))
            return True
        return False

    def _on_right_click(self, gesture, _n, x, y) -> None:
        row = self.list.get_row_at_y(int(y))
        if isinstance(row, SessionRow):
            gesture.set_state(Gtk.EventSequenceState.CLAIMED)
            self.emit("session-menu", row.session.id, self.list, x, y)

    def session(self, session_id: str) -> Session | None:
        return next((s for s in self.sessions if s.id == session_id), None)

    def focus_search(self) -> None:
        self.search.grab_focus()
