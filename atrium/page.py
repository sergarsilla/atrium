"""One tab: a real `claude` process inside a VTE terminal."""

from __future__ import annotations

import logging
import os
import shlex
import signal

from gi.repository import Adw, Gdk, Gio, GLib, GObject, Gtk, Pango, Vte

from . import accounts
from .markdown import is_safe_link
from .palette import palette_for
from .sessions import find_transcript

PCRE2_MULTILINE = 0x00000400
URL_PATTERN = r"https?://[^\s<>\"'`]+[^\s<>\"'`.,;:!?)\]]"

# Claude Code prefixes the terminal title with an animated glyph while it works
# and with a static one when it waits for input.
IDLE_GLYPHS = ("✳",)

log = logging.getLogger(__name__)


def clean_title(text: str) -> str:
    printable = "".join(ch for ch in text if ch.isprintable()).strip()
    return printable[:120]


class TerminalView(Gtk.Box):
    __gsignals__ = {
        "changed": (GObject.SignalFlags.RUN_FIRST, None, ()),
        "finished-turn": (GObject.SignalFlags.RUN_FIRST, None, (str, str)),
        "request": (GObject.SignalFlags.RUN_FIRST, None, (str, str)),
    }

    kind = "terminal"

    def __init__(self, app, session_id: str, cwd: str, title: str, mode: str, source_id: str | None = None):
        super().__init__(orientation=Gtk.Orientation.VERTICAL)
        self.app = app
        self.session_id = session_id
        self.source_id = source_id  # the session a fork was branched from
        self.cwd = cwd
        self.title = title
        self.mode = mode  # "new", "resume" or "fork"
        self.pid: int | None = None
        self.initial_input = ""  # typed into the CLI once it is ready, e.g. a /command from the chat
        active = app.settings["active_account"]
        self.account_id = active if active in accounts.all_ids(app.settings) else accounts.MAIN
        self.effort: str | None = None  # carried over from the chat view
        self.fork_at: str | None = None
        self.running = False
        self.busy = False
        self.started = False

        self.banner = Adw.Banner()
        self.banner.connect("button-clicked", lambda *_: self.restart())
        self.append(self.banner)

        self.terminal = Vte.Terminal(hexpand=True, vexpand=True)
        self._setup_terminal()
        scroller = Gtk.ScrolledWindow(hscrollbar_policy=Gtk.PolicyType.NEVER, child=self.terminal)
        self.append(scroller)

    # ---- terminal setup -------------------------------------------------

    def _setup_terminal(self) -> None:
        term = self.terminal
        term.set_scrollback_lines(self.app.settings["scrollback"])
        term.set_mouse_autohide(True)
        term.set_audible_bell(False)
        term.set_allow_hyperlink(True)
        term.set_cursor_blink_mode(Vte.CursorBlinkMode.OFF)
        regex = Vte.Regex.new_for_match(URL_PATTERN, -1, PCRE2_MULTILINE)
        tag = term.match_add_regex(regex, 0)
        term.match_set_cursor_name(tag, "pointer")
        self.apply_appearance()

        term.connect("child-exited", self._on_child_exited)
        term.connect("bell", lambda *_: self.emit("finished-turn", "attention", ""))
        if hasattr(Vte, "TERMPROP_XTERM_TITLE"):
            term.connect("termprop-changed", self._on_termprop)
        else:
            term.connect("notify::window-title", lambda *_: self._on_title(term.get_window_title()))

        actions = Gio.SimpleActionGroup()
        for name, callback in (
            ("copy", lambda *_: self.copy()),
            ("paste", lambda *_: self.paste()),
            ("select-all", lambda *_: term.select_all()),
            ("open-link", lambda *_: self._open_uri(self._menu_link)),
            ("copy-link", lambda *_: self._copy_text(self._menu_link)),
        ):
            action = Gio.SimpleAction.new(name, None)
            action.connect("activate", callback)
            actions.add_action(action)
        self.insert_action_group("term", actions)
        self._actions = actions
        self._menu_link: str | None = None

        click = Gtk.GestureClick(button=0)
        click.connect("pressed", self._on_click_pressed)
        click.connect("released", self._on_click_released)
        term.add_controller(click)

        drop = Gtk.DropTarget.new(Gdk.FileList, Gdk.DragAction.COPY)
        drop.connect("drop", self._on_drop)
        term.add_controller(drop)

    def apply_appearance(self) -> None:
        settings = self.app.settings
        font = settings["font"] or self.app.monospace_font()
        self.terminal.set_font(Pango.FontDescription.from_string(font))
        self.terminal.set_font_scale(settings["font_scale"])
        dark = Adw.StyleManager.get_default().get_dark()
        fg, bg, colors = palette_for(dark)
        self.terminal.set_colors(fg, bg, colors)

    # ---- process lifecycle ---------------------------------------------

    def start(self) -> None:
        if self.started:
            return
        self.started = True
        self.app.environment.when_ready(self._spawn)

    def _argv(self, claude: str) -> list[str]:
        argv = [claude]
        if self.mode == "new":
            argv += ["--session-id", self.session_id]
        elif self.mode == "fork":
            argv += ["--resume", self.source_id, "--fork-session", "--session-id", self.session_id]
            if self.fork_at:
                argv += ["--resume-session-at", self.fork_at]
        else:
            argv += ["--resume", self.session_id]
        extra = self.app.settings["extra_args"].strip()
        if extra:
            argv += shlex.split(extra)  # ValueError is handled by the caller
        if self.effort and "--effort" not in argv:
            argv += ["--effort", self.effort]
        return argv

    def _spawn(self) -> None:
        claude = self.app.environment.claude
        if not claude:
            self._show_error("Claude Code was not found on PATH. Set its location in Preferences.", "Retry")
            return
        if not os.path.isdir(self.cwd):
            self._show_error(f"Folder no longer exists: {self.cwd}", None)
            return
        try:
            argv = self._argv(claude)
        except ValueError:
            self._show_error("The extra arguments in Preferences have unbalanced quotes.", "Retry")
            return
        env = accounts.environment(self.app.environment.env, self.account_id)
        if env is None:  # the account's token is gone from the keyring
            self.account_id = accounts.MAIN
            env = accounts.environment(self.app.environment.env, self.account_id)
        self.banner.set_revealed(False)
        self.terminal.spawn_async(
            Vte.PtyFlags.DEFAULT,
            self.cwd,
            argv,
            [f"{key}={value}" for key, value in env.items()],
            GLib.SpawnFlags.DEFAULT,
            None,
            None,
            -1,
            None,
            self._on_spawned,
            None,
        )

    def _on_spawned(self, _terminal, pid, error, *_):
        if error:
            self._show_error(f"Could not start Claude Code: {error.message}", "Retry")
            return
        self.pid = pid
        self.running = True
        if self.initial_input:
            text, self.initial_input = self.initial_input, ""
            GLib.timeout_add(1500, lambda: self.paste_text(text) or False)
        self.emit("changed")
        self.terminal.grab_focus()

    def _on_child_exited(self, _terminal, status):
        self.running = False
        if getattr(self, "_restart_pending", False):
            self._restart_pending = False
            self.busy = False
            self.restart()
            return
        self.busy = False
        self.pid = None
        code = os.waitstatus_to_exitcode(status) if status > 0 else status
        message = "Claude Code exited" if code == 0 else f"Claude Code exited with code {code}"
        self.banner.set_title(message)
        self.banner.set_button_label("Resume")
        self.banner.set_revealed(True)
        self.emit("changed")

    def restart(self) -> None:
        if self.running:
            return
        has_transcript = find_transcript(self.session_id, self.app.projects_root) is not None
        self.mode = "resume" if has_transcript else "new"
        self.terminal.reset(True, True)
        self.app.environment.set_override(self.app.settings["claude_path"])
        self._spawn()

    running_tasks = 0  # the TUI shows its own background tasks

    @property
    def needs_confirm(self) -> bool:
        return self.busy

    def focus(self) -> None:
        self.terminal.grab_focus()

    def set_title(self, title: str) -> None:
        pass  # the terminal title comes from Claude Code itself

    def restart_process(self) -> None:
        if not self.running:
            self.restart()
            return
        self.terminate()
        self._restart_pending = True

    def terminate(self) -> None:
        """SIGHUP like closing a terminal, then SIGTERM and SIGKILL if Claude Code hangs on."""
        self._restart_pending = False
        pid = self.pid
        if not pid:
            return
        self._signal(pid, signal.SIGHUP)

        def escalate(sig):
            if self.running and self.pid == pid:
                self._signal(pid, sig)
            return False

        GLib.timeout_add(3000, escalate, signal.SIGTERM)
        GLib.timeout_add(6000, escalate, signal.SIGKILL)

    @staticmethod
    def _signal(pid: int, sig) -> None:
        try:
            os.kill(pid, sig)
        except ProcessLookupError:
            pass

    def carry_state(self) -> dict:
        return {"account_id": self.account_id, "effort": self.effort}

    def prefill(self, text: str) -> None:
        self.initial_input = text

    def adopt_state(self, state: dict) -> None:
        if state.get("account_id") in accounts.all_ids(self.app.settings):
            self.account_id = state["account_id"]
        self.effort = state.get("effort") or None
        if state.get("draft") and not self.initial_input:
            self.initial_input = state["draft"]

    def _show_error(self, message: str, button: str | None) -> None:
        self.banner.set_title(message)
        self.banner.set_button_label(button)
        self.banner.set_revealed(True)

    # ---- title / activity ----------------------------------------------

    def _on_termprop(self, term, prop):
        if prop == Vte.TERMPROP_XTERM_TITLE:
            self._on_title(term.get_termprop_string(prop)[0])

    def _on_title(self, raw: str | None) -> None:
        log.debug("title %r", raw)
        if not raw:
            return
        text = raw.strip()
        glyph, _, rest = text.partition(" ")
        has_glyph = len(glyph) == 1 and not glyph.isalnum()
        if has_glyph and rest.strip():
            self.title = clean_title(rest)
        was_busy = self.busy
        self.busy = has_glyph and glyph not in IDLE_GLYPHS
        if was_busy and not self.busy:
            self.emit("finished-turn", "done", "")
        self.emit("changed")

    # ---- clipboard, links, drops ----------------------------------------

    def copy(self) -> None:
        if self.terminal.get_has_selection():
            self.terminal.copy_clipboard_format(Vte.Format.TEXT)

    def paste(self) -> None:
        self.terminal.paste_clipboard()

    def paste_text(self, text: str) -> None:
        if hasattr(self.terminal, "paste_text"):
            self.terminal.paste_text(text)
        else:
            self.terminal.feed_child(text.encode())

    def _link_at(self, x: float, y: float) -> str | None:
        link = self.terminal.check_hyperlink_at(x, y)
        if link:
            return link
        match = self.terminal.check_match_at(x, y)
        return match[0] if isinstance(match, tuple) else match

    def _on_click_pressed(self, gesture, n_press, x, y):
        if gesture.get_current_button() == Gdk.BUTTON_SECONDARY:
            gesture.set_state(Gtk.EventSequenceState.CLAIMED)
            self._menu_link = self._link_at(x, y)
            self._popup_menu(x, y)

    def _on_click_released(self, gesture, n_press, x, y):
        if gesture.get_current_button() != Gdk.BUTTON_PRIMARY or n_press != 1:
            return
        if gesture.get_current_event_state() & Gdk.ModifierType.CONTROL_MASK:
            link = self._link_at(x, y)
            if link:
                self._open_uri(link)

    def _popup_menu(self, x: float, y: float) -> None:
        menu = Gio.Menu()
        if self._menu_link:
            links = Gio.Menu()
            links.append("Open Link", "term.open-link")
            links.append("Copy Link", "term.copy-link")
            menu.append_section(None, links)
        edit = Gio.Menu()
        edit.append("Copy", "term.copy")
        edit.append("Paste", "term.paste")
        edit.append("Select All", "term.select-all")
        menu.append_section(None, edit)
        self._actions.lookup_action("copy").set_enabled(self.terminal.get_has_selection())
        popover = Gtk.PopoverMenu.new_from_model(menu)
        popover.set_parent(self.terminal)
        popover.set_has_arrow(False)
        rect = Gdk.Rectangle()
        rect.x, rect.y, rect.width, rect.height = int(x), int(y), 1, 1
        popover.set_pointing_to(rect)
        popover.connect("closed", lambda p: GLib.idle_add(p.unparent))
        popover.popup()

    def _open_uri(self, uri: str | None) -> None:
        # Terminal output is untrusted (OSC 8 links can point anywhere): web links only.
        if uri and is_safe_link(uri):
            Gtk.UriLauncher.new(uri).launch(self.get_root(), None, None, None)

    def _copy_text(self, text: str | None) -> None:
        if text:
            self.get_clipboard().set(text)

    def _on_drop(self, _target, value, _x, _y):
        paths = [f.get_path() for f in value.get_files() if f.get_path()]
        if not paths:
            return False
        self.paste_text(" ".join(shlex.quote(p) for p in paths) + " ")
        self.terminal.grab_focus()
        return True
