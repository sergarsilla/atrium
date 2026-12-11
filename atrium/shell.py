"""A plain shell docked under a session, opened in the session's folder."""

from __future__ import annotations

import os
import pwd
import signal

from gi.repository import Adw, GLib, Gtk, Pango, Vte

from .palette import palette_for
from .sidebar import display_path


def login_shell(env: dict[str, str]) -> str:
    return env.get("SHELL") or pwd.getpwuid(os.getuid()).pw_shell or "/bin/sh"


class ShellPanel(Gtk.Box):
    def __init__(self, app, cwd: str, on_close):
        super().__init__(orientation=Gtk.Orientation.VERTICAL)
        self.add_css_class("shell-panel")
        self.app = app
        self.cwd = cwd
        self.pid: int | None = None

        bar = Gtk.Box(spacing=8, margin_start=10, margin_end=4, margin_top=2, margin_bottom=2)
        title = Gtk.Label(label="Shell", xalign=0)
        title.add_css_class("caption-heading")
        where = Gtk.Label(label=display_path(cwd), xalign=0, hexpand=True, ellipsize=Pango.EllipsizeMode.MIDDLE)
        where.add_css_class("meta")
        self.restart_button = Gtk.Button(icon_name="view-refresh-symbolic", tooltip_text="Start a new shell", visible=False)
        self.restart_button.add_css_class("flat")
        self.restart_button.connect("clicked", lambda *_: self.spawn())
        hide = Gtk.Button(icon_name="window-close-symbolic", tooltip_text="Hide (Ctrl+`)")
        hide.add_css_class("flat")
        hide.update_property([Gtk.AccessibleProperty.LABEL], ["Hide shell"])
        hide.connect("clicked", lambda *_: on_close())
        for widget in (title, where, self.restart_button, hide):
            bar.append(widget)
        self.append(bar)

        self.terminal = Vte.Terminal(vexpand=True, hexpand=True)
        self.terminal.set_scrollback_lines(self.app.settings["scrollback"])
        self.terminal.set_audible_bell(False)
        self.terminal.set_mouse_autohide(True)
        self.terminal.connect("child-exited", self._on_exited)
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

    def spawn(self) -> None:
        env = self.app.environment.env
        cwd = self.cwd if os.path.isdir(self.cwd) else os.path.expanduser("~")
        self.restart_button.set_visible(False)
        self.terminal.reset(True, True)
        self.terminal.spawn_async(
            Vte.PtyFlags.DEFAULT, cwd, [login_shell(env)], self.app.environment.envv(),
            GLib.SpawnFlags.DEFAULT, None, None, -1, None, self._on_spawned, None,
        )

    def _on_spawned(self, _terminal, pid, error, *_):
        if error:
            self.terminal.feed(f"Could not start the shell: {error.message}\r\n".encode())
            self.restart_button.set_visible(True)
            return
        self.pid = pid

    def _on_exited(self, *_):
        self.pid = None
        self.restart_button.set_visible(True)

    def focus(self) -> None:
        self.terminal.grab_focus()

    def terminate(self) -> None:
        if self.pid:
            try:
                os.kill(self.pid, signal.SIGHUP)
            except ProcessLookupError:
                pass
