"""A plain shell docked under a session, opened in the session's folder."""

from __future__ import annotations

import os
import pwd
import signal

from gi.repository import Adw, Gdk, GLib, Gtk, Pango, Vte

from .palette import palette_for
from .sidebar import display_path


def login_shell(env: dict[str, str]) -> str:
    return env.get("SHELL") or pwd.getpwuid(os.getuid()).pw_shell or "/bin/sh"


class ShellPanel(Gtk.Box):
    def __init__(self, app, cwd: str, on_close, on_exit):
        super().__init__(orientation=Gtk.Orientation.VERTICAL)
        self.add_css_class("shell-panel")
        self.app = app
        self.cwd = cwd
        self.pid: int | None = None
        self._on_exit = on_exit
        self._pending: list[str] = []  # commands sent before the shell finished starting

        bar = Gtk.Box(spacing=8, margin_start=10, margin_end=4, margin_top=2, margin_bottom=2)
        title = Gtk.Label(label="Shell", xalign=0)
        title.add_css_class("caption-heading")
        where = Gtk.Label(label=display_path(cwd), xalign=0, hexpand=True, ellipsize=Pango.EllipsizeMode.MIDDLE)
        where.add_css_class("meta")
        hide = Gtk.Button(icon_name="window-close-symbolic", tooltip_text="Hide (Ctrl+`). Ctrl+D ends the shell")
        hide.add_css_class("flat")
        hide.update_property([Gtk.AccessibleProperty.LABEL], ["Hide shell"])
        hide.connect("clicked", lambda *_: on_close())
        for widget in (title, where, hide):
            bar.append(widget)
        self.append(bar)

        self.terminal = Vte.Terminal(vexpand=True, hexpand=True)
        self.terminal.set_scrollback_lines(self.app.settings["scrollback"])
        self.terminal.set_audible_bell(False)
        self.terminal.set_mouse_autohide(True)
        self.terminal.connect("child-exited", self._on_exited)
        # The terminal would otherwise swallow Ctrl+` before the window's shortcut sees it.
        keys = Gtk.EventControllerKey(propagation_phase=Gtk.PropagationPhase.CAPTURE)
        keys.connect("key-pressed", self._on_key)
        self.terminal.add_controller(keys)
        self._on_close = on_close
        self.apply_appearance()
        scroller = Gtk.ScrolledWindow(child=self.terminal, vexpand=True)
        scroller.set_policy(Gtk.PolicyType.NEVER, Gtk.PolicyType.AUTOMATIC)
        self.append(scroller)
        self.spawn()

    def apply_appearance(self) -> None:
        settings = self.app.settings
        self.terminal.set_font(Pango.FontDescription.from_string(settings["font"] or self.app.monospace_font()))
        self.terminal.set_font_scale(settings["font_scale"])
        fg, bg, colors = palette_for(Adw.StyleManager.get_default().get_dark())
        self.terminal.set_colors(fg, bg, colors)

    def _on_key(self, _controller, keyval, _code, state) -> bool:
        ctrl = bool(state & Gdk.ModifierType.CONTROL_MASK)
        if keyval == Gdk.KEY_grave and ctrl:
            self._on_close()
            return True
        # Ctrl+V pastes like in the user's desktop terminal (Ctrl+Shift+V arrives via the window).
        if ctrl and keyval in (Gdk.KEY_v, Gdk.KEY_V):
            self.paste()
            return True
        return False

    def copy(self) -> None:
        if self.terminal.get_has_selection():
            self.terminal.copy_clipboard_format(Vte.Format.TEXT)

    def paste(self) -> None:
        self.terminal.paste_clipboard()
        self.terminal.grab_focus()

    def spawn(self) -> None:
        env = self.app.environment.env
        cwd = self.cwd if os.path.isdir(self.cwd) else os.path.expanduser("~")
        self.terminal.spawn_async(
            Vte.PtyFlags.DEFAULT, cwd, [login_shell(env)], self.app.environment.envv(),
            GLib.SpawnFlags.DEFAULT, None, None, -1, None, self._on_spawned, None,
        )

    def _on_spawned(self, _terminal, pid, error, *_):
        if error:
            self.terminal.feed(f"Could not start the shell: {error.message}\r\n".encode())
            return
        self.pid = pid
        if self._pending:
            commands, self._pending = self._pending, []
            # Give the shell a moment to draw its prompt before typing into it.
            GLib.timeout_add(400, lambda: [self.run(c) for c in commands] and False)

    def run(self, command: str) -> None:
        if not self.pid:
            self._pending.append(command)
            return
        if hasattr(self.terminal, "paste_text"):
            self.terminal.paste_text(command)
        else:
            self.terminal.feed_child(command.encode())
        self.terminal.feed_child(b"\r")
        self.terminal.grab_focus()

    def _on_exited(self, *_):
        # Ctrl+D or `exit` closes the panel; the next open starts a fresh shell.
        self.pid = None
        self._on_exit()

    def focus(self) -> None:
        self.terminal.grab_focus()

    def terminate(self) -> None:
        if self.pid:
            try:
                os.kill(self.pid, signal.SIGHUP)
            except ProcessLookupError:
                pass
