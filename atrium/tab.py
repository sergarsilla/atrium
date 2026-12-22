"""A session tab that can show the same conversation as a chat or as the real terminal UI."""

from __future__ import annotations

from gi.repository import GObject, Gtk

from .chat import ChatView
from .page import TerminalView
from .sessions import find_transcript
from .shell import ShellPanel

VIEWS = {"chat": ChatView, "terminal": TerminalView}


class SessionTab(Gtk.Box):
    __gsignals__ = {
        "changed": (GObject.SignalFlags.RUN_FIRST, None, ()),
        "finished-turn": (GObject.SignalFlags.RUN_FIRST, None, (str, str)),
        "request": (GObject.SignalFlags.RUN_FIRST, None, (str, str)),
    }

    def __init__(self, app, session_id: str, cwd: str, title: str, mode: str, source_id: str | None, view: str):
        super().__init__(orientation=Gtk.Orientation.VERTICAL)
        self.app = app
        self.view = None
        self.shell: ShellPanel | None = None
        self._handlers: list[int] = []
        self._switching = False
        # The session view on top, an optional shell in the same folder underneath.
        self.view_slot = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, vexpand=True)
        self.paned = Gtk.Paned(orientation=Gtk.Orientation.VERTICAL, start_child=self.view_slot, vexpand=True)
        self.paned.set_resize_start_child(True)
        # Never squeeze either side below its minimum height (GTK warns and clips otherwise).
        self.paned.set_shrink_start_child(False)
        self.paned.set_shrink_end_child(False)
        self.append(self.paned)
        self._build(view if view in VIEWS else "chat", session_id, cwd, title, mode, source_id)

    def _build(self, kind, session_id, cwd, title, mode, source_id) -> None:
        if self.view:
            for handler in self._handlers:
                self.view.disconnect(handler)
            self.view_slot.remove(self.view)
        self.view = VIEWS[kind](self.app, session_id, cwd, title, mode, source_id)
        self.view.set_vexpand(True)
        self._handlers = [
            self.view.connect("changed", lambda *_: self.emit("changed")),
            self.view.connect("finished-turn", lambda _v, kind, detail: self.emit("finished-turn", kind, detail)),
            self.view.connect("request", lambda _v, what, arg: self.emit("request", what, arg)),
        ]
        self.view_slot.append(self.view)

    # ---- shell ----------------------------------------------------------

    @property
    def shell_visible(self) -> bool:
        return bool(self.shell and self.shell.get_visible())

    def toggle_shell(self) -> None:
        if self.shell is None:
            self.shell = ShellPanel(self.app, self.view.cwd, self.toggle_shell, self._shell_exited)
            self.paned.set_end_child(self.shell)
            height = self.get_height() or 700
            self.paned.set_position(int(height * 0.62))
        elif self.shell.get_visible():
            self.shell.set_visible(False)
            self.view.focus()
            self.emit("changed")
            return
        self.shell.set_visible(True)
        self.shell.focus()
        self.emit("changed")

    def run_in_shell(self, command: str) -> None:
        if not self.shell_visible:
            self.toggle_shell()
        self.shell.run(command)

    def _shell_exited(self) -> None:
        if self.shell is None:
            return
        self.paned.set_end_child(None)
        self.shell = None
        self.view.focus()
        self.emit("changed")

    # Delegated state, read by the window and sidebar.
    session_id = property(lambda self: self.view.session_id)
    cwd = property(lambda self: self.view.cwd)
    title = property(lambda self: self.view.title)
    running = property(lambda self: self.view.running)
    busy = property(lambda self: self.view.busy)
    kind = property(lambda self: self.view.kind)
    needs_confirm = property(lambda self: self.view.needs_confirm)
    running_tasks = property(lambda self: self.view.running_tasks)

    def start(self) -> None:
        self.view.start()

    def restart_claude(self) -> None:
        self.view.restart_process()

    def terminate(self) -> None:
        self.view.terminate()
        if self.shell:
            self.shell.terminate()

    def _shell_focused(self) -> bool:
        root = self.get_root()
        focus = root.get_focus() if root else None
        return bool(self.shell and focus and focus.is_ancestor(self.shell))

    def copy(self) -> None:
        (self.shell if self._shell_focused() else self.view).copy()

    def paste(self) -> None:
        (self.shell if self._shell_focused() else self.view).paste()

    def focus(self) -> None:
        self.view.focus()

    def apply_appearance(self) -> None:
        self.view.apply_appearance()
        if self.shell:
            self.shell.apply_appearance()

    def set_title(self, title: str) -> None:
        self.view.set_title(title)

    def switch_view(self, initial_input: str = "") -> None:
        """Stop the current process, then resume the same session in the other view."""
        if self._switching:
            return
        target = "terminal" if self.view.kind == "chat" else "chat"
        sid, cwd, title = self.view.session_id, self.view.cwd, self.view.title
        state = self.view.carry_state()  # account, effort and an unsent draft go along

        def rebuild():
            mode = "resume" if find_transcript(sid, self.app.projects_root) else "new"
            self._build(target, sid, cwd, title, mode, None)
            if initial_input and target == "terminal":
                self.view.initial_input = initial_input
            self.view.adopt_state(state)
            self._switching = False
            self.view.start()
            self.view.focus()
            self.emit("changed")

        if not self.view.running:
            rebuild()
            return
        self._switching = True
        view = self.view
        view.set_sensitive(False)  # nothing typed now could reach the dying process

        def on_changed(*_):
            if not view.running:
                view.disconnect(handler)
                rebuild()

        handler = view.connect("changed", on_changed)
        view.terminate()
