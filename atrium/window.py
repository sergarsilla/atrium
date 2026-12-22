"""Main window: session sidebar + tabbed Claude Code terminals."""

from __future__ import annotations

import os
import threading
import json
import uuid

from gi.repository import Adw, Gdk, Gio, GLib, GObject, Gtk

from . import markdown, sounds
from .home import HomePage
from .tab import SessionTab
from .sessions import find_transcript
from .sidebar import Sidebar, display_path

REFRESH_SECONDS = 3
SIDEBAR_MIN = 220
SIDEBAR_MAX = 560


class ResizableSplit(Gtk.Paned):
    """Sidebar + content with a draggable edge (Adw.OverlaySplitView cannot be resized by hand)."""

    show_sidebar = GObject.Property(type=bool, default=True)

    def __init__(self, sidebar: Gtk.Widget, content: Gtk.Widget, show: bool, width: int):
        super().__init__(orientation=Gtk.Orientation.HORIZONTAL, start_child=sidebar, end_child=content)
        self.set_resize_start_child(False)
        self.set_shrink_start_child(False)
        self.set_shrink_end_child(False)
        sidebar.set_size_request(SIDEBAR_MIN, -1)
        self.set_position(max(SIDEBAR_MIN, min(SIDEBAR_MAX, width)))
        self.connect("notify::position", self._clamp)
        self.connect("notify::show-sidebar", lambda *_: sidebar.set_visible(self.show_sidebar))
        self.show_sidebar = show
        sidebar.set_visible(show)

    def _clamp(self, *_):
        if self.get_position() > SIDEBAR_MAX:
            self.set_position(SIDEBAR_MAX)

    def get_show_sidebar(self) -> bool:
        return self.show_sidebar

    def set_show_sidebar(self, show: bool) -> None:
        self.show_sidebar = show


class Window(Adw.ApplicationWindow):
    def __init__(self, app):
        super().__init__(application=app, title="Atrium")
        self.app = app
        self.state = app.state
        self.pages: dict[str, Adw.TabPage] = {}
        self._scanning = False
        self._closing = False
        self._restoring = False
        self._closed: list[dict] = []          # reopen with Ctrl+Shift+T, newest last
        self._history: dict[str, tuple[list[str], list[str]]] = {}  # per tab: (back, forward)
        self._replacing: set[str] = set()       # tabs being swapped in place, not "closed"

        self.set_default_size(self.state["width"], self.state["height"])
        if self.state["maximized"]:
            self.maximize()

        self._build()
        self._install_actions()
        self.connect("close-request", self._on_close_request)
        self.connect("notify::is-active", self._on_active_changed)
        Adw.StyleManager.get_default().connect("notify::dark", lambda *_: (self.apply_appearance(), markdown.refresh_schemes()))

        self.refresh()
        GLib.timeout_add_seconds(REFRESH_SECONDS, self._tick)
        if app.settings["restore_tabs"]:
            self._restore_tabs()

    # ---- layout ---------------------------------------------------------

    def _build(self) -> None:
        self.sidebar = Sidebar(self.state)
        self.sidebar.connect("changed", lambda *_: (self._apply_titles(), self._sync_usage()))
        self.sidebar.connect("open-session", lambda _s, sid, where: self.open_session(sid, where))
        self.sidebar.connect("new-in-folder", lambda _s, cwd: self.new_session(cwd))
        self.sidebar.connect("session-menu", self._on_session_menu)

        side_header = Adw.HeaderBar()
        side_header.set_title_widget(Adw.WindowTitle(title="Atrium"))
        new_button = Gtk.Button(icon_name="tab-new-symbolic", tooltip_text="New Session (Ctrl+Shift+O)")
        new_button.update_property([Gtk.AccessibleProperty.LABEL], ["New session"])
        new_button.set_action_name("win.new-in-folder")
        side_header.pack_start(new_button)
        menu = Gio.Menu()
        menu.append("Preferences", "app.preferences")
        menu.append("Keyboard Shortcuts", "app.shortcuts")
        menu.append("About Atrium", "app.about")
        side_header.pack_end(Gtk.MenuButton(icon_name="open-menu-symbolic", menu_model=menu, tooltip_text="Main Menu"))
        usage_popover = Gtk.Popover(child=self.sidebar.usage)
        self.usage_button = Gtk.MenuButton(icon_name="atrium-usage-symbolic", popover=usage_popover, tooltip_text="Plan usage", visible=False)
        self.usage_button.update_property([Gtk.AccessibleProperty.LABEL], ["Plan usage"])
        side_header.pack_end(self.usage_button)

        side_view = Adw.ToolbarView(content=self.sidebar)
        side_view.add_top_bar(side_header)

        self.tab_view = Adw.TabView()
        self.tab_view.connect("notify::selected-page", self._on_selected_page)
        self.tab_view.connect("close-page", self._on_close_page)
        self.tab_view.connect("page-detached", self._on_page_detached)
        self.tab_bar = Adw.TabBar(view=self.tab_view, autohide=True)
        self._setup_tab_menu()
        self._setup_browser_keys()

        self.content_title = Adw.WindowTitle(title="Atrium")
        content_header = Adw.HeaderBar()
        content_header.set_title_widget(self.content_title)
        toggle = Gtk.ToggleButton(icon_name="sidebar-show-symbolic", tooltip_text="Toggle Sidebar (F9)")
        content_header.pack_start(toggle)
        folder_button = Gtk.Button(icon_name="folder-open-symbolic", tooltip_text="Open Project Folder")
        folder_button.set_action_name("win.open-project-folder")
        content_header.pack_end(folder_button)
        self.restart_button = Gtk.Button(icon_name="view-refresh-symbolic", tooltip_text="Restart Claude Code (Ctrl+Shift+R): reloads MCP, plugins, Chrome and settings")
        self.restart_button.update_property([Gtk.AccessibleProperty.LABEL], ["Restart Claude Code"])
        self.restart_button.set_action_name("win.restart-claude")
        content_header.pack_end(self.restart_button)
        self.shell_button = Gtk.ToggleButton(icon_name="utilities-terminal-symbolic", tooltip_text="Shell in this folder (Ctrl+`)")
        self.shell_button.update_property([Gtk.AccessibleProperty.LABEL], ["Shell in this folder"])
        self.shell_button.connect("toggled", self._on_shell_toggled)
        content_header.pack_end(self.shell_button)

        # Chat | CLI: the same session as Atrium's chat or as Claude Code's own terminal UI.
        self.view_switch = Gtk.Box(valign=Gtk.Align.CENTER)
        self.view_switch.add_css_class("linked")
        self.chat_toggle = Gtk.ToggleButton(label="Chat", tooltip_text="Chat view (Ctrl+Shift+E)")
        self.cli_toggle = Gtk.ToggleButton(label="CLI", group=self.chat_toggle, tooltip_text="Claude Code's terminal UI (Ctrl+Shift+E)")
        for button in (self.chat_toggle, self.cli_toggle):
            button.add_css_class("view-toggle")
            self.view_switch.append(button)
        self.chat_toggle.connect("toggled", self._on_view_toggled)
        self._syncing_chrome = False
        content_header.pack_end(self.view_switch)

        empty = HomePage(display_path)
        empty.connect("new-in-folder", lambda _h, cwd: self.new_session(cwd))
        self.home = empty

        self.stack = Gtk.Stack(transition_type=Gtk.StackTransitionType.CROSSFADE)
        self.stack.add_named(empty, "empty")
        self.stack.add_named(self.tab_view, "tabs")

        content_view = Adw.ToolbarView(content=self.stack)
        content_view.add_top_bar(content_header)
        content_view.add_top_bar(self.tab_bar)
        content_view.set_top_bar_style(Adw.ToolbarStyle.RAISED)

        self.split = ResizableSplit(side_view, content_view, self.state["sidebar"], self.state["sidebar_width"])
        self.split.bind_property("show-sidebar", toggle, "active", GObject.BindingFlags.BIDIRECTIONAL | GObject.BindingFlags.SYNC_CREATE)

        self.set_content(self.split)
        self._update_empty()

    def _install_actions(self) -> None:
        simple = {
            "new-session": lambda *_: self.new_session(self._current_cwd()),
            "reopen-closed": lambda *_: self.reopen_closed(),
            "back": lambda *_: self._go_history(back=True),
            "forward": lambda *_: self._go_history(back=False),
            "new-in-folder": lambda *_: self.choose_folder(),
            "close-tab": lambda *_: self._close_current(),
            "copy": lambda *_: self._with_page(lambda p: p.copy()),
            "paste": lambda *_: self._with_page(lambda p: p.paste()),
            "search": lambda *_: self._focus_search(),
            "toggle-sidebar": lambda *_: self.split.set_show_sidebar(not self.split.get_show_sidebar()),
            "zoom-in": lambda *_: self._zoom(0.1),
            "zoom-out": lambda *_: self._zoom(-0.1),
            "zoom-reset": lambda *_: self._zoom(None),
            "open-project-folder": lambda *_: self._open_folder(self._current_cwd()),
            "toggle-view": lambda *_: self._with_page(lambda p: self.switch_view(p)),
            "toggle-shell": lambda *_: self._with_page(lambda p: p.toggle_shell()),
            "restart-claude": lambda *_: self._with_page(self.restart_claude),
        }
        for name, callback in simple.items():
            action = Gio.SimpleAction.new(name, None)
            action.connect("activate", callback)
            self.add_action(action)
        targeted = {
            "resume-session": lambda sid: self.open_session(sid),
            "fork-session": lambda sid: self.fork_session(sid),
            "new-like-session": lambda sid: self.new_session(self._session_cwd(sid)),
            "reveal-session": lambda sid: self._open_folder(self._session_cwd(sid)),
            "copy-session-id": lambda sid: self.get_clipboard().set(sid),
            "copy-resume-command": lambda sid: self._copy_resume(sid),
            "run-in-shell": lambda command: self._with_page(lambda p: p.run_in_shell(command)),
            "star-session": lambda sid: self.sidebar.toggle_star(sid),
            "archive-session": lambda sid: self.sidebar.toggle_archive(sid),
            "rename-session": lambda sid: self._rename_session(sid),
            "trash-session": lambda sid: self._trash_session(sid),
        }
        for name, callback in targeted.items():
            action = Gio.SimpleAction.new(name, GLib.VariantType.new("s"))
            action.connect("activate", lambda _a, value, cb=callback: cb(value.get_string()))
            self.add_action(action)

    # ---- browser-style tabs ---------------------------------------------

    def _setup_tab_menu(self) -> None:
        menu = Gio.Menu()
        first = Gio.Menu()
        first.append("Pin Tab", "tab.pin")
        first.append("Unpin Tab", "tab.unpin")
        menu.append_section(None, first)
        second = Gio.Menu()
        second.append("Close Other Tabs", "tab.close-others")
        second.append("Close Tabs to the Right", "tab.close-right")
        second.append("Reopen Closed Tab", "win.reopen-closed")
        second.append("Restart Claude Code", "tab.restart")
        menu.append_section(None, second)
        third = Gio.Menu()
        third.append("Close Tab", "tab.close")
        menu.append_section(None, third)
        self.tab_view.set_menu_model(menu)

        group = Gio.SimpleActionGroup()
        self._menu_tab = None

        def act(name, fn):
            action = Gio.SimpleAction.new(name, None)
            action.connect("activate", lambda *_: self._menu_tab and fn(self._menu_tab))
            group.add_action(action)
            return action

        pin = act("pin", lambda t: self.tab_view.set_page_pinned(t, True))
        unpin = act("unpin", lambda t: self.tab_view.set_page_pinned(t, False))
        act("close", lambda t: self.tab_view.close_page(t))
        act("restart", lambda t: self.restart_claude(t.get_child()))
        act("close-others", lambda t: self.tab_view.close_other_pages(t))
        act("close-right", lambda t: self.tab_view.close_pages_after(t))
        self.insert_action_group("tab", group)

        def setup(_view, tab):
            self._menu_tab = tab
            if tab is not None:
                pin.set_enabled(not tab.get_pinned())
                unpin.set_enabled(tab.get_pinned())

        self.tab_view.connect("setup-menu", setup)

    def _setup_browser_keys(self) -> None:
        """Firefox keys whose combos terminals also use (delete word, transpose,
        kill line, word jumps): handled in the bubble phase, so a focused terminal
        (Claude Code's TUI or the shell) consumes them first."""
        controller = Gtk.ShortcutController(propagation_phase=Gtk.PropagationPhase.BUBBLE)
        for accel, action in (
            ("<Control>w", "win.close-tab"),
            ("<Control>t", "win.new-session"),
            ("<Control>k", "win.search"),
            ("<Alt>Left", "win.back"),
            ("<Alt>Right", "win.forward"),
        ):
            controller.add_shortcut(Gtk.Shortcut(trigger=Gtk.ShortcutTrigger.parse_string(accel), action=Gtk.NamedAction.new(action)))
        self.add_controller(controller)
        # Mouse side buttons, as in browsers.
        mouse = Gtk.GestureClick(button=0)
        mouse.connect("pressed", self._on_mouse_button)
        self.add_controller(mouse)

    def _on_mouse_button(self, gesture, *_):
        button = gesture.get_current_button()
        if button in (8, 9):
            self._go_history(back=button == 8)

    # ---- sessions -------------------------------------------------------

    def _make_page(self, session_id: str, cwd: str, title: str, mode: str, source_id: str | None = None, select=True, view=None, position=None):
        page_widget = SessionTab(self.app, session_id, cwd, title, mode, source_id, view or self.app.settings["default_view"])
        page_widget.connect("changed", self._on_page_changed)
        page_widget.connect("finished-turn", self._on_finished_turn)
        page_widget.connect("request", self._on_page_request)
        tab = self.tab_view.append(page_widget) if position is None else self.tab_view.insert(page_widget, position)
        tab.set_title(title)
        tab.set_tooltip(f"{title}\n{display_path(cwd)}")
        tab.set_indicator_activatable(False)
        self.pages[session_id] = tab
        self._update_empty()
        if select:
            self.tab_view.set_selected_page(tab)
            page_widget.start()
        self._save_tabs()
        return tab

    def open_session(self, session_id: str, where: str = "current") -> None:
        """Open like a browser link: in this tab, a background tab or a new front tab."""
        if session_id in self.pages:
            # One conversation never runs twice: an open session is always just shown.
            self.tab_view.set_selected_page(self.pages[session_id])
            return
        session = self.sidebar.session(session_id)
        if not session:
            return
        current = self.tab_view.get_selected_page()
        title = self.sidebar.title_of(session)
        if where == "current" and current is not None:
            self._replace(current, session.id, session.cwd, title)
        else:
            self._make_page(session.id, session.cwd, title, "resume", select=where != "background")

    def _replace(self, tab, session_id: str, cwd: str, title: str, push_history: bool = True) -> None:
        old = tab.get_child()

        def swap():
            back, forward = self._history.pop(old.session_id, ([], []))
            if push_history:
                back, forward = back + [old.session_id], []
            self._history[session_id] = (back[-50:], forward)
            position = self.tab_view.get_page_position(tab)
            self._make_page(session_id, cwd, title, "resume", position=position)
            self._replacing.add(old.session_id)
            old.terminate()
            self.tab_view.close_page(tab)

        if old.needs_confirm:
            self._confirm("Leave this session?", "Claude is still working or waiting for you in this tab. Opening another chat here stops it; the conversation is saved.", "Open Here", swap)
        else:
            swap()

    def _go_history(self, back: bool) -> None:
        tab = self.tab_view.get_selected_page()
        if not tab:
            return
        sid = tab.get_child().session_id
        past, future = self._history.get(sid, ([], []))
        stack = past if back else future
        while stack:
            target = stack.pop()
            session = self.sidebar.session(target)
            if not session or target in self.pages:
                continue
            if back:
                future.append(sid)
            else:
                past.append(sid)
            self._history[sid] = (past, future)
            self._replace(tab, target, session.cwd, self.sidebar.title_of(session), push_history=False)
            # _replace moved this tab's history to the new id; keep the stacks we just edited.
            self._history[target] = (past, future)
            return

    def reopen_closed(self) -> None:
        while self._closed:
            entry = self._closed.pop()
            if entry["id"] in self.pages:
                continue
            mode = "resume" if find_transcript(entry["id"], self.app.projects_root) else "new"
            position = min(entry["position"], self.tab_view.get_n_pages())
            tab = self._make_page(entry["id"], entry["cwd"], entry["title"], mode, view=entry["view"], position=position)
            self._history[entry["id"]] = entry["history"]
            if entry["pinned"]:
                self.tab_view.set_page_pinned(tab, True)
            return

    def fork_session(self, session_id: str) -> None:
        session = self.sidebar.session(session_id)
        if session:
            self._make_page(str(uuid.uuid4()), session.cwd, f"Fork of {session.title}", "fork", session.id)

    def new_session(self, cwd: str | None) -> None:
        if not cwd:
            self.choose_folder()
            return
        self.state["last_folder"] = cwd
        self._make_page(str(uuid.uuid4()), cwd, "New session", "new")

    def choose_folder(self) -> None:
        dialog = Gtk.FileDialog(title="Start Claude Code in…", modal=True)
        start = self._current_cwd() or self.state["last_folder"] or os.path.expanduser("~")
        if os.path.isdir(start):
            dialog.set_initial_folder(Gio.File.new_for_path(start))

        def done(dlg, result):
            try:
                folder = dlg.select_folder_finish(result)
            except GLib.Error:
                return
            if folder and folder.get_path():
                self.new_session(folder.get_path())

        dialog.select_folder(self, None, done)

    def _restore_tabs(self) -> None:
        # Appending the first tab selects it; only the tab that ends up active may start a process.
        self._restoring = True
        saved = self.state["tabs"]
        active = self.state["active"]
        root = self.app.projects_root
        for entry in saved:
            sid, cwd, title = entry.get("id"), entry.get("cwd"), entry.get("title", "Session")
            if not sid or not cwd or sid in self.pages:
                continue
            mode = "resume" if find_transcript(sid, root) else "new"
            restored = self._make_page(sid, cwd, title, mode, select=False, view=entry.get("view"))
            if entry.get("pinned") is True:
                self.tab_view.set_page_pinned(restored, True)
        self._restoring = False
        target = self.pages.get(active) or (self.tab_view.get_nth_page(0) if self.tab_view.get_n_pages() else None)
        if target:
            self.tab_view.set_selected_page(target)
            target.get_child().start()

    # ---- page state -----------------------------------------------------

    def _on_selected_page(self, *_):
        tab = self.tab_view.get_selected_page()
        if self._restoring:
            return
        if tab:
            page = tab.get_child()
            page.start()
            tab.set_needs_attention(False)
            self.app.withdraw_notification(page.session_id)
            GLib.idle_add(lambda: page.focus() or False)
        self._sync_chrome()
        self._save_tabs()

    def _on_view_toggled(self, _button) -> None:
        if self._syncing_chrome:
            return
        tab = self.tab_view.get_selected_page()
        if tab and (tab.get_child().kind == "chat") != self.chat_toggle.get_active():
            self.switch_view(tab.get_child())
            GLib.idle_add(lambda: self._sync_chrome() or False)  # snap back if the switch was cancelled

    def _on_shell_toggled(self, button) -> None:
        if self._syncing_chrome:
            return
        tab = self.tab_view.get_selected_page()
        if tab and tab.get_child().shell_visible != button.get_active():
            tab.get_child().toggle_shell()

    def _sync_usage(self) -> None:
        meter = self.sidebar.usage
        self.usage_button.set_visible(meter.get_visible())
        warn = meter.peak >= meter.WARN_AT
        (self.usage_button.add_css_class if warn else self.usage_button.remove_css_class)("usage-warn")

    def _on_page_request(self, page: SessionTab, what: str, arg: str) -> None:
        if what == "new-session":
            self.new_session(page.cwd)
        elif what == "open-session":
            self.open_session(arg)
        elif what == "restart-claude":
            self.restart_claude(page)
        elif what == "close-tab":
            tab = self.pages.get(page.session_id)
            if tab:
                self.tab_view.close_page(tab)
        elif what == "terminal":
            self.switch_view(page, arg)
        elif what == "fork-at":
            self.fork_at(page, json.loads(arg))

    def fork_at(self, page: SessionTab, request: dict) -> None:
        """A new tab whose chat holds the conversation up to a message, with that message waiting
        in the composer. Forking from the first message is simply a new chat in the same folder."""
        at = request.get("at") or None
        title = f"Fork of {page.title}"
        tab = self._make_page(str(uuid.uuid4()), page.cwd, title, "fork" if at else "new",
                              request.get("source") if at else None, select=False)
        widget = tab.get_child()
        widget.view.fork_at = at
        widget.view.prefill(request.get("prefill") or "")
        self.tab_view.set_selected_page(tab)
        widget.start()

    def restart_claude(self, page: SessionTab) -> None:
        if not page.needs_confirm:
            page.restart_claude()
            return
        self._confirm(
            "Restart Claude Code?",
            "Claude is still working or waiting for you in this tab. Restarting stops the turn; the conversation is resumed.",
            "Restart",
            page.restart_claude,
        )

    def switch_view(self, page: SessionTab, initial_input: str = "") -> None:
        tasks = page.view.running_tasks if page.view else 0
        if not page.needs_confirm and not tasks:
            page.switch_view(initial_input)
            return
        body = "Claude is still working in this tab. Switching views stops the turn; the conversation is kept."
        if tasks:
            body = (f"{tasks} background task{'s' if tasks != 1 else ''} (shells or agents) "
                    f"{'are' if tasks != 1 else 'is'} running in this tab. Switching views restarts Claude Code "
                    "and stops them; the conversation is kept.")
        self._confirm("Stop and switch views?", body, "Stop and Switch", lambda: page.switch_view(initial_input))

    def _confirm(self, heading: str, body: str, action: str, callback) -> None:
        dialog = Adw.AlertDialog(heading=heading, body=body)
        dialog.add_response("cancel", "Cancel")
        dialog.add_response("go", action)
        dialog.set_response_appearance("go", Adw.ResponseAppearance.DESTRUCTIVE)
        dialog.set_default_response("cancel")
        dialog.set_close_response("cancel")
        dialog.connect("response", lambda _d, response: response == "go" and callback())
        dialog.present(self)

    def _on_page_changed(self, page: SessionTab) -> None:
        tab = self.pages.get(page.session_id)
        if not tab:
            return
        tab.set_title(page.title)
        tab.set_tooltip(f"{page.title}\n{display_path(page.cwd)}")
        tab.set_loading(page.busy)
        tasks = page.running_tasks
        tab.set_indicator_icon(Gio.ThemedIcon.new("atrium-tasks-symbolic") if tasks else None)
        tab.set_indicator_tooltip(f"{tasks} running in the background" if tasks else "")
        self._sync_chrome()

    def _on_finished_turn(self, page: SessionTab, kind: str, detail: str) -> None:
        tab = self.pages.get(page.session_id)
        if not tab:
            return
        settings = self.app.settings
        visible = self.is_active() and self.tab_view.get_selected_page() == tab
        if not visible:
            tab.set_needs_attention(True)
            self._sync_chrome()
        wanted = settings["notify_attention"] if kind == "attention" else settings["notify_done"]
        if not wanted or (visible and settings["notify_background_only"]):
            return
        sounds.play(settings["sound_attention"] if kind == "attention" else settings["sound_done"])
        if settings["notifications"] and not self.is_active():
            heading = {"attention": "Claude needs you", "error": "Claude stopped with an error"}.get(kind, "Claude finished")
            note = Gio.Notification.new(f"{heading}: {page.title}")
            note.set_body(detail or display_path(page.cwd))
            note.set_default_action_and_target("app.focus-session", GLib.Variant.new_string(page.session_id))
            self.app.send_notification(page.session_id, note)

    def _on_active_changed(self, *_):
        if self.is_active():
            tab = self.tab_view.get_selected_page()
            if tab:
                tab.set_needs_attention(False)
                self.app.withdraw_notification(tab.get_child().session_id)
                self._sync_chrome()

    def _sync_chrome(self) -> None:
        tab = self.tab_view.get_selected_page()
        if tab:
            page = tab.get_child()
            self.content_title.set_title(page.title)
            self._syncing_chrome = True
            (self.chat_toggle if page.kind == "chat" else self.cli_toggle).set_active(True)
            self.shell_button.set_active(page.shell_visible)
            self._syncing_chrome = False
            self.view_switch.set_visible(True)
            self.shell_button.set_visible(True)
            self.restart_button.set_visible(True)
            self.content_title.set_subtitle(display_path(page.cwd))
            self.set_title(f"{page.title} — Atrium")
        else:
            self.content_title.set_title("Atrium")
            self.content_title.set_subtitle("")
            self.view_switch.set_visible(False)
            self.shell_button.set_visible(False)
            self.restart_button.set_visible(False)
            self.set_title("Atrium")
        status = {}
        for sid, page_tab in self.pages.items():
            page = page_tab.get_child()
            if page_tab.get_needs_attention():
                status[sid] = "attention"
            elif page.busy:
                status[sid] = "busy"
            elif page.running:
                status[sid] = "running"
            else:
                status[sid] = "open"
        self.sidebar.set_status(status, tab.get_child().session_id if tab else None)

    def _update_empty(self) -> None:
        has_tabs = self.tab_view.get_n_pages() > 0
        self.stack.set_visible_child_name("tabs" if has_tabs else "empty")

    # ---- closing --------------------------------------------------------

    def _remember_closed(self, tab) -> None:
        page = tab.get_child()
        if page.session_id in self._replacing:
            return
        self._closed.append({
            "id": page.session_id, "cwd": page.cwd, "title": page.title, "view": page.kind,
            "position": self.tab_view.get_page_position(tab), "pinned": tab.get_pinned(),
            "history": self._history.pop(page.session_id, ([], [])),
        })
        del self._closed[:-25]

    def _on_close_page(self, view, tab):
        page = tab.get_child()
        if page.session_id in self._replacing or not page.needs_confirm:
            self._remember_closed(tab)
            self._replacing.discard(page.session_id)
            page.terminate()
            view.close_page_finish(tab, True)
            return True

        dialog = Adw.AlertDialog(
            heading="Stop this session?",
            body="Claude is still working or waiting for your answer in this tab. The conversation is saved and can be resumed later.",
        )
        dialog.add_response("cancel", "Cancel")
        dialog.add_response("close", "Stop and Close")
        dialog.set_response_appearance("close", Adw.ResponseAppearance.DESTRUCTIVE)
        dialog.set_default_response("cancel")

        def on_response(_dialog, response):
            confirm = response == "close"
            if confirm:
                self._remember_closed(tab)
                page.terminate()
            view.close_page_finish(tab, confirm)

        dialog.connect("response", on_response)
        dialog.present(self)
        return True

    def _on_page_detached(self, _view, tab, _position):
        page = tab.get_child()
        self.pages.pop(page.session_id, None)
        self._update_empty()
        self._sync_chrome()
        self._save_tabs()
        GLib.timeout_add(400, self._tick_once)

    def _close_current(self) -> None:
        tab = self.tab_view.get_selected_page()
        if tab:
            self.tab_view.close_page(tab)

    def _on_close_request(self, *_):
        if self._closing:
            return False
        self._save_window()
        running = [t.get_child() for t in self.pages.values() if t.get_child().running]
        if not any(page.needs_confirm for page in running):
            for page in running:
                page.terminate()
            return False
        dialog = Adw.AlertDialog(
            heading="Quit Atrium?",
            body="Claude is still working in at least one tab. Sessions are saved and will reopen next time.",
        )
        dialog.add_response("cancel", "Cancel")
        dialog.add_response("quit", "Quit")
        dialog.set_response_appearance("quit", Adw.ResponseAppearance.DESTRUCTIVE)
        dialog.set_default_response("cancel")

        def on_response(_dialog, response):
            if response == "quit":
                for page in running:
                    page.terminate()
                self._closing = True
                self.close()

        dialog.connect("response", on_response)
        dialog.present(self)
        return True

    # ---- persistence ----------------------------------------------------

    def _save_tabs(self) -> None:
        tabs = []
        for i in range(self.tab_view.get_n_pages()):
            page = self.tab_view.get_nth_page(i).get_child()
            tabs.append({"id": page.session_id, "cwd": page.cwd, "title": page.title, "view": page.kind,
                         "pinned": self.tab_view.get_nth_page(i).get_pinned()})
        selected = self.tab_view.get_selected_page()
        self.state["tabs"] = tabs
        self.state["active"] = selected.get_child().session_id if selected else None
        self.state.save()

    def _save_window(self) -> None:
        self.state["maximized"] = self.is_maximized()
        if not self.is_maximized():
            self.state["width"], self.state["height"] = self.get_default_size()
        self.state["sidebar"] = self.split.get_show_sidebar()
        if self.split.get_show_sidebar():
            self.state["sidebar_width"] = self.split.get_position()
        self._save_tabs()

    # ---- refresh --------------------------------------------------------

    def refresh(self) -> None:
        if self._scanning:
            return
        self._scanning = True

        def work():
            sessions = self.app.index.scan()
            GLib.idle_add(self._apply_scan, sessions)

        threading.Thread(target=work, daemon=True).start()

    def _apply_scan(self, sessions):
        self._scanning = False
        self.sidebar.set_sessions(sessions)
        self._apply_titles()
        return GLib.SOURCE_REMOVE

    def _apply_titles(self) -> None:
        sessions = self.sidebar.sessions
        archived = self.sidebar.archived
        self.home.set_sessions([s for s in sessions if s.id not in archived])
        titles = {s.id: self.sidebar.title_of(s) for s in sessions}
        for sid, tab in self.pages.items():
            page = tab.get_child()
            if page.kind == "chat" and titles.get(sid):
                page.set_title(titles[sid])

    def _tick(self) -> bool:
        self.refresh()
        return GLib.SOURCE_CONTINUE

    def _tick_once(self) -> bool:
        self.refresh()
        return GLib.SOURCE_REMOVE

    # ---- helpers --------------------------------------------------------

    def _with_page(self, fn) -> None:
        tab = self.tab_view.get_selected_page()
        if tab:
            fn(tab.get_child())

    def _current_cwd(self) -> str | None:
        tab = self.tab_view.get_selected_page()
        return tab.get_child().cwd if tab else None

    def _session_cwd(self, session_id: str) -> str | None:
        session = self.sidebar.session(session_id)
        return session.cwd if session else None

    def _focus_search(self) -> None:
        self.split.set_show_sidebar(True)
        self.sidebar.focus_search()

    def _zoom(self, delta: float | None) -> None:
        scale = 1.0 if delta is None else min(3.0, max(0.5, self.app.settings["font_scale"] + delta))
        self.app.settings["font_scale"] = round(scale, 2)
        self.app.settings.save()
        self.app.apply_zoom()
        self.apply_appearance()

    def apply_appearance(self) -> None:
        for tab in self.pages.values():
            tab.get_child().apply_appearance()

    def _open_folder(self, path: str | None) -> None:
        if path and os.path.isdir(path):
            Gtk.FileLauncher.new(Gio.File.new_for_path(path)).launch(self, None, None, None)

    def _copy_resume(self, session_id: str) -> None:
        cwd = self._session_cwd(session_id) or "."
        self.get_clipboard().set(f"cd {GLib.shell_quote(cwd)} && claude --resume {session_id}")

    def _on_session_menu(self, _sidebar, session_id, widget, x, y) -> None:
        menu = Gio.Menu()
        target = GLib.Variant.new_string(session_id)
        main = Gio.Menu()
        for label, action in (("Open", "resume-session"), ("Fork Conversation", "fork-session"), ("New Session Here", "new-like-session")):
            item = Gio.MenuItem.new(label, None)
            item.set_action_and_target_value(f"win.{action}", target)
            main.append_item(item)
        menu.append_section(None, main)
        organise = Gio.Menu()
        starred = session_id in self.sidebar.starred
        archived = session_id in self.sidebar.archived
        for label, action in (
            ("Unstar" if starred else "Star", "star-session"),
            ("Rename…", "rename-session"),
            ("Unarchive" if archived else "Archive", "archive-session"),
        ):
            item = Gio.MenuItem.new(label, None)
            item.set_action_and_target_value(f"win.{action}", target)
            organise.append_item(item)
        menu.append_section(None, organise)
        extra = Gio.Menu()
        for label, action in (("Open Folder", "reveal-session"), ("Copy Resume Command", "copy-resume-command"), ("Copy Session ID", "copy-session-id")):
            item = Gio.MenuItem.new(label, None)
            item.set_action_and_target_value(f"win.{action}", target)
            extra.append_item(item)
        menu.append_section(None, extra)
        danger = Gio.Menu()
        item = Gio.MenuItem.new("Move to Trash…", None)
        item.set_action_and_target_value("win.trash-session", target)
        danger.append_item(item)
        menu.append_section(None, danger)
        popover = Gtk.PopoverMenu.new_from_model(menu)
        popover.set_parent(widget)
        popover.set_has_arrow(False)
        rect = Gdk.Rectangle()
        rect.x, rect.y, rect.width, rect.height = int(x), int(y), 1, 1
        popover.set_pointing_to(rect)
        popover.connect("closed", lambda p: GLib.idle_add(p.unparent))
        popover.popup()

    def _rename_session(self, session_id: str) -> None:
        session = self.sidebar.session(session_id)
        if not session:
            return
        entry = Gtk.Entry(text=self.sidebar.title_of(session), activates_default=True)
        dialog = Adw.AlertDialog(heading="Rename Session", body="Leave it empty to go back to Claude's title.")
        dialog.set_extra_child(entry)
        dialog.add_response("cancel", "Cancel")
        dialog.add_response("rename", "Rename")
        dialog.set_response_appearance("rename", Adw.ResponseAppearance.SUGGESTED)
        dialog.set_default_response("rename")
        dialog.set_close_response("cancel")

        def done(_d, response):
            if response != "rename":
                return
            title = entry.get_text().strip()
            self.sidebar.rename(session_id, title)
            tab = self.pages.get(session_id)
            agent = getattr(tab.get_child().view, "agent", None) if tab else None
            if title and agent and agent.running:
                # Persist it in Claude Code too, so the terminal and other tools show it.
                agent.request("rename_session", {"title": title, "source": "host", "session_id": session_id})

        dialog.connect("response", done)
        dialog.present(self)
        entry.grab_focus()

    def _trash_session(self, session_id: str) -> None:
        session = self.sidebar.session(session_id)
        if not session:
            return
        if session_id in self.pages:
            toast = Adw.AlertDialog(heading="Close the tab first", body="This session is open. Close its tab, then move it to the trash.")
            toast.add_response("ok", "OK")
            toast.present(self)
            return

        def trash():
            transcript = Gio.File.new_for_path(session.path)
            folder = Gio.File.new_for_path(os.path.join(os.path.dirname(session.path), session_id))
            try:
                if folder.query_exists(None):
                    folder.trash(None)
                transcript.trash(None)
            except GLib.Error as error:
                failed = Adw.AlertDialog(heading="Could not move to trash", body=error.message)
                failed.add_response("ok", "OK")
                failed.present(self)
            finally:
                if not transcript.query_exists(None):
                    self.sidebar.forget(session_id)
                self.refresh()

        self._confirm(
            "Move this session to the trash?",
            f"“{self.sidebar.title_of(session)}” is moved to your desktop trash, where you can still restore it.",
            "Move to Trash",
            trash,
        )

    def focus_session(self, session_id: str) -> None:
        tab = self.pages.get(session_id)
        if tab:
            self.tab_view.set_selected_page(tab)
        self.present()
