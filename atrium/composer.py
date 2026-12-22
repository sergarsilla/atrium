"""Message input: multi-line text, attachments, slash commands, @-mentions, mode and model pickers."""

from __future__ import annotations

import os
import subprocess
import threading

from gi.repository import Adw, Gdk, GdkPixbuf, Gio, GLib, GObject, Gtk, Pango

from . import images
from .widgets import thumbnail

PERMISSION_MODES = [
    ("default", "Ask before edits"),
    ("acceptEdits", "Edit automatically"),
    ("plan", "Plan mode"),
    ("auto", "Auto mode"),
    ("bypassPermissions", "Bypass permissions"),
]
MAX_INPUT_HEIGHT = 240
MAX_SUGGESTIONS = 8
FILE_SCAN_LIMIT = 20000
SKIP_DIRS = {".git", "node_modules", ".venv", "venv", "__pycache__", "dist", "build", "target", ".next", ".cache"}


def project_files(root: str) -> list[str]:
    """Prefer git's view of the project (respects .gitignore), fall back to a bounded walk."""
    try:
        out = subprocess.run(
            # Repo-local config must not be able to run anything (fsmonitor, hooks).
            ["git", "--no-optional-locks", "-c", "core.fsmonitor=false", "-c", "core.hooksPath=/dev/null", "-C", root,
             "ls-files", "--cached", "--others", "--exclude-standard"],
            capture_output=True, timeout=5, check=True,
        ).stdout.decode(errors="replace")
        files = [line for line in out.splitlines() if line]
        if files:
            return files[:FILE_SCAN_LIMIT]
    except (OSError, subprocess.SubprocessError):
        pass
    found: list[str] = []
    for current, dirs, names in os.walk(root):
        dirs[:] = [d for d in dirs if d not in SKIP_DIRS and not d.startswith(".")]
        for name in names:
            found.append(os.path.relpath(os.path.join(current, name), root))
            if len(found) >= FILE_SCAN_LIMIT:
                return found
    return found


def _base(value: str) -> str:
    return value.split("[", 1)[0]


EFFORT_LABELS = {"low": "Low effort", "medium": "Medium effort", "high": "High effort",
                 "xhigh": "Extra high effort", "max": "Max effort"}


def compact(drop: Gtk.DropDown, max_chars: int) -> Gtk.DropDown:
    """The button shows an ellipsized label so the composer bar can shrink; the popup list keeps
    the full text."""
    def setup(_factory, item):
        item.set_child(Gtk.Label(xalign=0, ellipsize=Pango.EllipsizeMode.END, max_width_chars=max_chars, width_chars=3))

    def bind(_factory, item):
        text = item.get_item().get_string()
        item.get_child().set_label(text)
        item.get_child().set_tooltip_text(text)

    factory = Gtk.SignalListItemFactory()
    factory.connect("setup", setup)
    factory.connect("bind", bind)
    full = Gtk.SignalListItemFactory()
    full.connect("setup", lambda _f, item: item.set_child(Gtk.Label(xalign=0)))
    full.connect("bind", lambda _f, item: item.get_child().set_label(item.get_item().get_string()))
    drop.set_factory(factory)
    drop.set_list_factory(full)
    return drop


def pick_models(models: list[dict], current: str | None) -> list[dict]:
    """The CLI's model list, plus the configured value when it is a variant such as
    'opus[1m]' that the list lacks, so choosing it again keeps the variant."""
    models = [m for m in models if isinstance(m, dict)]
    if current and "[" in current and not any(m.get("value") == current for m in models):
        base = next((m for m in models if m.get("value") == _base(current)), None)
        if base:
            suffix = current[len(_base(current)):].strip("[]")
            label = f"{base.get('displayName') or base.get('value')} ({suffix.upper()} context)" if suffix.lower().endswith("m") else f"{base.get('displayName')} [{suffix}]"
            models = [{**base, "value": current, "displayName": label}] + models
    return models


def model_index(models: list[dict], current: str | None) -> int:
    """Exact value first, then the resolved model id, never preferring the 'default' alias."""
    if not current:
        return 0
    for i, m in enumerate(models):
        if m.get("value") == current:
            return i
    matches = [i for i, m in enumerate(models) if m.get("resolvedModel") == current or m.get("value") == _base(current)]
    preferred = [i for i in matches if models[i].get("value") != "default"]
    return (preferred or matches or [0])[0]


def tokens_short(count: int) -> str:
    if count >= 1_000_000:
        return f"{count / 1_000_000:.1f}M"
    if count >= 1000:
        return f"{round(count / 1000)}k"
    return str(count)


class Attachment(GObject.Object):
    """An image ready to send: encoded data plus a small preview for the UI."""

    def __init__(self, prepared: images.PreparedImage):
        super().__init__()
        self.data = prepared.data
        self.media_type = prepared.media_type
        self.texture = images.texture(prepared.preview)
        self.order = 0


class Composer(Gtk.Box):
    __gsignals__ = {
        "submit": (GObject.SignalFlags.RUN_FIRST, None, (str, object)),
        "stop": (GObject.SignalFlags.RUN_FIRST, None, ()),
        "mode-changed": (GObject.SignalFlags.RUN_FIRST, None, (str,)),
        "model-changed": (GObject.SignalFlags.RUN_FIRST, None, (str,)),
        "mcp-opened": (GObject.SignalFlags.RUN_FIRST, None, (object,)),
        "remote-stop": (GObject.SignalFlags.RUN_FIRST, None, ()),
        "account-changed": (GObject.SignalFlags.RUN_FIRST, None, (str,)),
        "effort-changed": (GObject.SignalFlags.RUN_FIRST, None, (str,)),
        "rewind-requested": (GObject.SignalFlags.RUN_FIRST, None, ()),
    }

    def __init__(self, cwd: str):
        super().__init__(orientation=Gtk.Orientation.VERTICAL, spacing=6)
        self.add_css_class("composer")
        self.cwd = cwd
        self.busy = False
        self.commands: list[dict] = []
        self.models: list[dict] = []
        self.attachments: list[Attachment] = []
        self._preparing = 0
        self._files: list[str] | None = None
        self._suggest_kind: str | None = None
        self._syncing = False

        self.thumbs = Gtk.Box(spacing=6, visible=False)
        self.append(self.thumbs)
        self.error_label = Gtk.Label(xalign=0, wrap=True, visible=False)
        self.error_label.add_css_class("error")
        self.error_label.add_css_class("caption")
        self.append(self.error_label)
        self._submit_when_ready = False
        self.history: list[str] = []
        self._history_index: int | None = None  # None: editing the draft, not a recalled prompt
        self._draft = ""
        self._recalling = False
        self._last_escape = 0

        overlay = Gtk.Overlay()
        self.buffer = Gtk.TextBuffer()
        self.buffer.connect("changed", self._on_changed)
        self.text = Gtk.TextView(
            buffer=self.buffer,
            wrap_mode=Gtk.WrapMode.WORD_CHAR,
            accepts_tab=False,
            top_margin=4,
            bottom_margin=4,
            left_margin=2,
            right_margin=2,
        )
        self.text.add_css_class("composer-text")
        scroller = Gtk.ScrolledWindow(
            child=self.text,
            hscrollbar_policy=Gtk.PolicyType.NEVER,
            propagate_natural_height=True,
            max_content_height=MAX_INPUT_HEIGHT,
        )
        overlay.set_child(scroller)
        self.placeholder = Gtk.Label(label="Message Claude", xalign=0, valign=Gtk.Align.START, margin_top=4, margin_start=4, can_target=False)
        self.placeholder.add_css_class("dim-label")
        overlay.add_overlay(self.placeholder)
        self.append(overlay)

        keys = Gtk.EventControllerKey(propagation_phase=Gtk.PropagationPhase.CAPTURE)
        keys.connect("key-pressed", self._on_key)
        self.text.add_controller(keys)

        # Capture phase on the composer: the text view's built-in drop target would otherwise
        # take a file manager's drag as plain text and insert its path.
        drop = Gtk.DropTarget.new(Gdk.FileList, Gdk.DragAction.COPY)
        drop.set_propagation_phase(Gtk.PropagationPhase.CAPTURE)
        drop.connect("drop", self._on_drop)
        self.add_controller(drop)

        bar = Gtk.Box(spacing=4)
        attach = Gtk.Button(icon_name="mail-attachment-symbolic", tooltip_text="Attach images")
        attach.add_css_class("flat")
        attach.add_css_class("circular")
        attach.update_property([Gtk.AccessibleProperty.LABEL], ["Attach images"])
        attach.connect("clicked", lambda *_: self._pick_images())
        bar.append(attach)

        self.mode_list = Gtk.StringList.new([label for _, label in PERMISSION_MODES])
        self.mode_drop = Gtk.DropDown(model=self.mode_list, tooltip_text="Permission mode (Shift+Tab)")
        self.mode_drop.add_css_class("flat")
        self.mode_drop.connect("notify::selected", self._on_mode_selected)
        bar.append(compact(self.mode_drop, 14))

        bar.append(Gtk.Box(hexpand=True))

        # Context window in use, filled after each turn from the CLI's own accounting.
        self.context = Gtk.Box(spacing=6, visible=False, valign=Gtk.Align.CENTER)
        self.context_bar = Gtk.LevelBar(min_value=0, max_value=1, valign=Gtk.Align.CENTER, width_request=36)
        self.context_bar.add_css_class("context-meter")
        self.context_bar.add_offset_value("low", 0.6)
        self.context_bar.add_offset_value("high", 0.85)
        self.context_bar.add_offset_value("full", 1.0)
        self.context_label = Gtk.Label()
        self.context_label.add_css_class("meta")
        self.context.append(self.context_bar)
        self.context.append(self.context_label)
        self.cache_label = Gtk.Label(visible=False)
        self.cache_label.add_css_class("meta")
        self.context.append(self.cache_label)
        self.context_used = 0
        bar.append(self.context)

        # Shown while Remote Control is on: the link, copy/open, and stop.
        self.remote_popover = Gtk.Popover()
        remote_box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=8, margin_top=10, margin_bottom=10, margin_start=10, margin_end=10)
        remote_title = Gtk.Label(label="Remote Control is on", xalign=0)
        remote_title.add_css_class("heading")
        remote_box.append(remote_title)
        remote_hint = Gtk.Label(label="Continue this session from claude.ai/code or the Claude app.", xalign=0, wrap=True, max_width_chars=40)
        remote_hint.add_css_class("dim-label")
        remote_box.append(remote_hint)
        self.remote_link = Gtk.Label(xalign=0, selectable=True, ellipsize=Pango.EllipsizeMode.MIDDLE, max_width_chars=40)
        self.remote_link.add_css_class("meta")
        remote_box.append(self.remote_link)
        remote_actions = Gtk.Box(spacing=6, halign=Gtk.Align.END)
        copy_link = Gtk.Button(label="Copy Link")
        copy_link.connect("clicked", lambda b: self.remote_url and b.get_clipboard().set(self.remote_url))
        open_link = Gtk.Button(label="Open")
        open_link.connect("clicked", lambda *_: self.remote_url and Gtk.UriLauncher.new(self.remote_url).launch(self.get_root(), None, None, None))
        stop = Gtk.Button(label="Stop")
        stop.add_css_class("destructive-action")
        stop.connect("clicked", lambda *_: (self.remote_popover.popdown(), self.emit("remote-stop")))
        for widget in (copy_link, open_link, stop):
            remote_actions.append(widget)
        remote_box.append(remote_actions)
        self.remote_popover.set_child(remote_box)
        self.remote_url: str | None = None
        self.remote_button = Gtk.MenuButton(icon_name="atrium-remote-symbolic", popover=self.remote_popover,
                                            tooltip_text="Remote Control is on", visible=False)
        self.remote_button.add_css_class("flat")
        self.remote_button.add_css_class("remote-on")
        self.remote_button.update_property([Gtk.AccessibleProperty.LABEL], ["Remote Control is on"])

        self.mcp_popover = Gtk.Popover()
        self.mcp_button = Gtk.MenuButton(icon_name="network-server-symbolic", tooltip_text="MCP servers", popover=self.mcp_popover)
        self.mcp_button.add_css_class("flat")
        self.mcp_button.update_property([Gtk.AccessibleProperty.LABEL], ["MCP servers"])
        self.mcp_popover.connect("show", lambda p: self.emit("mcp-opened", p))
        bar.append(self.remote_button)
        bar.append(self.mcp_button)

        # Only shown when there is more than one account.
        self.account_ids: list[str] = []
        self.account_list = Gtk.StringList.new([])
        self.account_drop = Gtk.DropDown(model=self.account_list, tooltip_text="Account for this chat", visible=False)
        self.account_drop.add_css_class("flat")
        self.account_drop.connect("notify::selected", self._on_account_selected)
        bar.append(compact(self.account_drop, 14))

        self.model_list = Gtk.StringList.new(["Model"])
        self.model_drop = Gtk.DropDown(model=self.model_list, tooltip_text="Model")
        self.model_drop.add_css_class("flat")
        self.model_drop.set_sensitive(False)
        self.model_drop.connect("notify::selected", self._on_model_selected)
        bar.append(compact(self.model_drop, 20))

        # Reasoning effort for this session; "" follows the configured level.
        self.effort_values: list[str] = []
        self.effort_list = Gtk.StringList.new([])
        self.effort_drop = Gtk.DropDown(model=self.effort_list, tooltip_text="Effort: how hard Claude thinks (/effort)", visible=False)
        self.effort_drop.add_css_class("flat")
        self.effort_drop.connect("notify::selected", self._on_effort_selected)
        bar.append(compact(self.effort_drop, 18))

        self.send = Gtk.Button(icon_name="go-up-symbolic", tooltip_text="Send (Enter)")
        self.send.add_css_class("suggested-action")
        self.send.add_css_class("send-button")
        self.send.connect("clicked", lambda *_: self._on_send_clicked())
        bar.append(self.send)
        self.append(bar)

        self.popover = Gtk.Popover(has_arrow=False, autohide=False, position=Gtk.PositionType.TOP, halign=Gtk.Align.START)
        self.popover.add_css_class("menu")
        self.suggestions = Gtk.ListBox(selection_mode=Gtk.SelectionMode.BROWSE)
        self.suggestions.connect("row-activated", lambda _l, row: self._apply_suggestion(row))
        self.popover.set_child(self.suggestions)
        self.popover.set_parent(self)

        self._update_placeholder()
        self._sync_send()

    # ---- state from the agent ------------------------------------------

    def set_busy(self, busy: bool) -> None:
        self.busy = busy
        self._sync_send()

    def set_commands(self, commands: list[dict]) -> None:
        self.commands = sorted(commands, key=lambda c: c.get("name", ""))

    def set_models(self, models: list[dict], current: str | None) -> None:
        self.models = pick_models(models, current)
        self._syncing = True
        self.model_list.splice(0, self.model_list.get_n_items(), [m.get("displayName") or m.get("value", "") for m in self.models] or ["Model"])
        self.model_drop.set_selected(model_index(self.models, current))
        self.model_drop.set_sensitive(bool(self.models))
        self._syncing = False

    def show_running_model(self, resolved: str) -> None:
        """The CLI names the model it actually runs; keep the selection unless it disagrees."""
        index = self.model_drop.get_selected()
        if 0 <= index < len(self.models) and self.models[index].get("resolvedModel") == resolved:
            return
        self.set_models(self.models, resolved)

    def set_accounts(self, items: list[tuple[str, str]], current: str) -> None:
        self._syncing = True
        self.account_ids = [i for i, _ in items]
        self.account_list.splice(0, self.account_list.get_n_items(), [name for _, name in items])
        if current in self.account_ids:
            self.account_drop.set_selected(self.account_ids.index(current))
        self.account_drop.set_visible(len(items) > 1)
        self._syncing = False

    def _on_account_selected(self, *_):
        index = self.account_drop.get_selected()
        if not self._syncing and 0 <= index < len(self.account_ids):
            self.emit("account-changed", self.account_ids[index])

    def set_mode(self, mode: str) -> None:
        index = next((i for i, (value, _) in enumerate(PERMISSION_MODES) if value == mode), None)
        if index is not None and index != self.mode_drop.get_selected():
            self._syncing = True
            self.mode_drop.set_selected(index)
            self._syncing = False

    def set_remote(self, url: str | None) -> None:
        self.remote_url = url
        self.remote_link.set_label(url or "")
        self.remote_button.set_visible(bool(url))

    def set_context(self, used: int, total: int) -> None:
        if total <= 0:
            self.context.set_visible(False)
            return
        share = min(1.0, used / total)
        self.context_used = used
        self.context_bar.set_value(share)
        self.context_label.set_label(f"{tokens_short(used)} · {round(share * 100)}%")
        self.context_bar.set_tooltip_text(f"Context in use: {used:,} of {total:,} tokens. Every call rereads all of it.")
        self.context.update_property([Gtk.AccessibleProperty.LABEL], [f"Context {round(share * 100)} percent used"])
        self.context.set_visible(True)

    def set_cache(self, minutes_left: int | None) -> None:
        """Show whether the prompt cache is still warm; None means the next call rebuilds it."""
        size = tokens_short(self.context_used) if self.context_used else "the context"
        if minutes_left is None:
            self.cache_label.set_label("cold")
            self.cache_label.add_css_class("warning")
            self.cache_label.set_tooltip_text(
                f"Prompt cache expired or not built yet: the next message rewrites {size} at twice the input "
                "price. Restarting or switching account now costs nothing extra.")
        else:
            self.cache_label.set_label(f"warm {minutes_left}m")
            self.cache_label.remove_css_class("warning")
            self.cache_label.set_tooltip_text(
                f"Prompt cache warm for about {minutes_left} more minutes (each reply resets the hour). "
                f"Restarting, switching account or model now rewrites {size} at twice the input price. "
                "Past the plan limit, on usage credits, the cache lasts only 5 minutes.")
        self.cache_label.set_visible(True)

    def focus(self) -> None:
        self.text.grab_focus()

    def insert_text(self, text: str) -> None:
        self.buffer.insert_at_cursor(text)
        self.text.grab_focus()

    # ---- sending --------------------------------------------------------

    def _text(self) -> str:
        return self.buffer.get_text(self.buffer.get_start_iter(), self.buffer.get_end_iter(), False)

    def _on_send_clicked(self) -> None:
        if self.busy and not self._text().strip() and not self.attachments:
            self.emit("stop")
        else:
            self._submit()

    def _submit(self) -> None:
        if self._preparing:
            self._submit_when_ready = True  # sent as soon as the images are ready
            return
        text = self._text().strip()
        if not text and not self.attachments:
            return
        attachments = list(self.attachments)
        self.buffer.set_text("")
        self.attachments.clear()
        self._render_thumbs()
        self.popover.popdown()
        self.emit("submit", text, attachments)

    def _sync_send(self) -> None:
        stop = self.busy and not self._text().strip() and not self.attachments
        self.send.set_icon_name("media-playback-stop-symbolic" if stop else "go-up-symbolic")
        self.send.set_tooltip_text("Stop (Esc)" if stop else "Send (Enter)")
        self.send.update_property([Gtk.AccessibleProperty.LABEL], ["Stop" if stop else "Send"])
        if stop:
            self.send.remove_css_class("suggested-action")
            self.send.add_css_class("destructive-action")
        else:
            self.send.remove_css_class("destructive-action")
            self.send.add_css_class("suggested-action")

    def _on_mode_selected(self, *_):
        if not self._syncing:
            self.emit("mode-changed", PERMISSION_MODES[self.mode_drop.get_selected()][0])

    def set_effort(self, levels: list[str], configured: str | None, override: str | None) -> None:
        """levels: what the model supports; configured: the settings' level; override: this session's."""
        self._syncing = True
        default = f"Default · {EFFORT_LABELS.get(configured, configured)}" if configured else "Default effort"
        self.effort_values = [""] + list(levels)
        self.effort_list.splice(0, self.effort_list.get_n_items(), [default] + [EFFORT_LABELS.get(l, l) for l in levels])
        self.effort_drop.set_selected(self.effort_values.index(override) if override in self.effort_values else 0)
        self.effort_drop.set_visible(bool(levels))
        self._syncing = False

    def _on_effort_selected(self, *_):
        index = self.effort_drop.get_selected()
        if not self._syncing and 0 <= index < len(self.effort_values):
            self.emit("effort-changed", self.effort_values[index])

    def _on_model_selected(self, *_):
        index = self.model_drop.get_selected()
        if not self._syncing and 0 <= index < len(self.models):
            self.emit("model-changed", self.models[index].get("value", ""))

    def cycle_mode(self) -> None:
        """Shift+Tab walks the everyday modes; bypass is only ever chosen explicitly."""
        current = self.mode_drop.get_selected()
        cycle = len(PERMISSION_MODES) - 1
        self.mode_drop.set_selected(0 if current >= cycle - 1 else current + 1)

    # ---- keyboard -------------------------------------------------------

    def _on_key(self, _controller, keyval, _code, state) -> bool:
        shift = bool(state & Gdk.ModifierType.SHIFT_MASK)
        ctrl = bool(state & Gdk.ModifierType.CONTROL_MASK)
        if self.popover.get_visible():
            if keyval in (Gdk.KEY_Down, Gdk.KEY_Up):
                self._move_selection(1 if keyval == Gdk.KEY_Down else -1)
                return True
            if keyval in (Gdk.KEY_Tab, Gdk.KEY_Return, Gdk.KEY_KP_Enter):
                row = self.suggestions.get_selected_row()
                if row:
                    self._apply_suggestion(row)
                    return True
            if keyval == Gdk.KEY_Escape:
                self.popover.popdown()
                return True
        if keyval in (Gdk.KEY_Return, Gdk.KEY_KP_Enter) and not shift:
            self._submit()
            return True
        if keyval == Gdk.KEY_Escape and self.busy:
            self.emit("stop")
            return True
        if keyval == Gdk.KEY_Escape and not self._text().strip():
            # Esc Esc in an empty composer opens Rewind, as in the CLI.
            now = GLib.get_monotonic_time()
            if now - self._last_escape < 800_000:
                self._last_escape = 0
                self.emit("rewind-requested")
            else:
                self._last_escape = now
            return True
        if keyval == Gdk.KEY_ISO_Left_Tab or (keyval == Gdk.KEY_Tab and shift):
            self.cycle_mode()
            return True
        if ctrl and not shift and keyval in (Gdk.KEY_v, Gdk.KEY_V):
            return self.paste_image_if_any()
        if keyval in (Gdk.KEY_Up, Gdk.KEY_Down) and not (shift or ctrl or state & Gdk.ModifierType.ALT_MASK):
            return self._recall(-1 if keyval == Gdk.KEY_Up else 1)
        return False

    # ---- prompt history -------------------------------------------------

    def set_history(self, prompts: list[str]) -> None:
        """Earlier prompts loaded from disk go before any sent while they were loading."""
        self.history = list(prompts) + [p for p in self.history if p not in prompts[-len(self.history):]] if self.history else list(prompts)
        self._history_index = None

    def remember(self, text: str) -> None:
        if text.strip() and (not self.history or self.history[-1] != text):
            self.history.append(text)
        self._history_index = None

    def _recall(self, step: int) -> bool:
        """Up on the first line goes back through earlier prompts, Down on the last line
        forward and finally back to the unsent draft, like the CLI."""
        cursor = self.buffer.get_iter_at_mark(self.buffer.get_insert())
        if step < 0 and (cursor.get_line() != 0 or not self.history):
            return False
        if step > 0 and (cursor.get_line() != self.buffer.get_line_count() - 1 or self._history_index is None):
            return False
        if self._history_index is None:
            self._draft = self._text()
            index = len(self.history) - 1
        else:
            index = self._history_index + step
        if index < 0:
            return True  # already at the oldest prompt
        if index >= len(self.history):
            self._history_index, text = None, self._draft
        else:
            self._history_index, text = index, self.history[index]
        self._recalling = True
        try:
            self.buffer.set_text(text)
        finally:
            self._recalling = False
        self.buffer.place_cursor(self.buffer.get_end_iter())
        self.text.scroll_mark_onscreen(self.buffer.get_insert())
        return True

    # ---- images ---------------------------------------------------------

    def paste(self) -> None:
        if not self.paste_image_if_any():
            self.text.emit("paste-clipboard")

    def paste_image_if_any(self) -> bool:
        """A copied picture, or image files copied in a file manager, become attachments."""
        clipboard = self.get_clipboard()
        formats = clipboard.get_formats()
        if formats.contain_gtype(Gdk.Texture):
            def done(cb, result):
                try:
                    texture = cb.read_texture_finish(result)
                except GLib.Error:
                    return
                if texture:
                    self.add_image(texture)

            clipboard.read_texture_async(None, done)
            return True
        if formats.contain_gtype(Gdk.FileList):
            def files_read(cb, result):
                try:
                    value = cb.read_value_finish(result)
                except GLib.Error:
                    value = None
                files = [f for f in (value.get_files() if value else []) if f.get_path()]
                if not files:
                    self.text.emit("paste-clipboard")  # e.g. web links: paste them as text
                    return
                mentions = self._attach_files(files)
                if mentions:
                    self.insert_text(" ".join(mentions) + " ")

            clipboard.read_value_async(Gdk.FileList, GLib.PRIORITY_DEFAULT, None, files_read)
            return True
        return False

    def add_image(self, texture: Gdk.Texture) -> None:
        pixbuf = images.pixbuf_from_texture(texture)
        self._prepare(lambda: images.prepare_pixbuf(pixbuf, keep_png=True), "the pasted image")

    def _prepare(self, work, label: str) -> None:
        self._preparing += 1
        self._render_thumbs()
        self._sync_send()
        self._prepare_seq = getattr(self, "_prepare_seq", 0) + 1
        order = self._prepare_seq

        def done(prepared, error):
            self._preparing -= 1
            if prepared:
                attachment = Attachment(prepared)
                attachment.order = order  # images finish in any order; keep the order they were added in
                self.attachments.append(attachment)
                self.attachments.sort(key=lambda a: a.order)
            else:
                self.show_error(f"Could not attach {label}: {error}")
            self._render_thumbs()
            self._sync_send()
            if not self._preparing and self._submit_when_ready:
                self._submit_when_ready = False
                self._submit()

        images.run_async(work, done)

    def show_error(self, text: str) -> None:
        self.error_label.set_label(text)
        self.error_label.set_visible(True)
        GLib.timeout_add_seconds(6, lambda: self.error_label.set_visible(False) and False)

    @property
    def preparing(self) -> bool:
        return self._preparing > 0

    def _render_thumbs(self) -> None:
        while child := self.thumbs.get_first_child():
            self.thumbs.remove(child)
        for attachment in self.attachments:
            overlay = Gtk.Overlay()
            overlay.set_child(thumbnail(attachment.texture, 64))
            remove = Gtk.Button(icon_name="window-close-symbolic", halign=Gtk.Align.END, valign=Gtk.Align.START, tooltip_text="Remove")
            remove.add_css_class("circular")
            remove.add_css_class("osd")
            remove.add_css_class("thumb-remove")
            remove.connect("clicked", lambda _b, a=attachment: self._remove_attachment(a))
            overlay.add_overlay(remove)
            self.thumbs.append(overlay)
        for _ in range(self._preparing):
            slot = Gtk.Box(width_request=64, height_request=64, valign=Gtk.Align.START)
            slot.add_css_class("thumb")
            slot.add_css_class("thumb-loading")
            spin = Adw.Spinner(halign=Gtk.Align.CENTER, valign=Gtk.Align.CENTER, hexpand=True)
            slot.append(spin)
            slot.set_tooltip_text("Preparing image")
            self.thumbs.append(slot)
        self.thumbs.set_visible(bool(self.attachments) or self._preparing > 0)

    def _remove_attachment(self, attachment: Attachment) -> None:
        self.attachments.remove(attachment)
        self._render_thumbs()
        self._sync_send()

    def _pick_images(self) -> None:
        dialog = Gtk.FileDialog(title="Attach Images")
        image_filter = Gtk.FileFilter(name="Images")
        image_filter.add_mime_type("image/*")
        filters = Gio.ListStore.new(Gtk.FileFilter)
        filters.append(image_filter)
        dialog.set_filters(filters)

        def done(dlg, result):
            try:
                files = dlg.open_multiple_finish(result)
            except GLib.Error:
                return
            self._attach_files([files.get_item(i) for i in range(files.get_n_items())])

        dialog.open_multiple(self.get_root(), None, done)

    def _attach_files(self, files) -> list[str]:
        """Attach the images among `files`; returns @-mentions for the rest."""
        mentions = []
        for gfile in files:
            path = gfile.get_path()
            if not path:
                continue
            try:
                kind = gfile.query_info("standard::content-type", Gio.FileQueryInfoFlags.NONE, None).get_content_type()
            except GLib.Error:
                kind = ""
            if kind.startswith("image/") and GdkPixbuf.Pixbuf.get_file_info(path)[0] is not None:
                self._prepare(lambda p=path: images.prepare_file(p), os.path.basename(path))
            else:
                mentions.append(self._mention(path))
        return mentions

    def _on_drop(self, _target, value, _x, _y) -> bool:
        mentions = self._attach_files(value.get_files())
        if mentions:
            self.insert_text(" ".join(mentions) + " ")
        self.text.grab_focus()
        return True

    def _mention(self, path: str) -> str:
        rel = os.path.relpath(path, self.cwd)
        target = rel if not rel.startswith("..") else path
        return f"@{target}" if " " not in target else f'"{target}"'

    # ---- suggestions ----------------------------------------------------

    def _on_changed(self, *_):
        self._update_placeholder()
        self._sync_send()
        self._update_suggestions()

    def _update_placeholder(self) -> None:
        self.placeholder.set_visible(self.buffer.get_char_count() == 0)

    def _current_token(self) -> tuple[str, Gtk.TextIter, Gtk.TextIter] | None:
        cursor = self.buffer.get_iter_at_mark(self.buffer.get_insert())
        start = cursor.copy()
        while not start.starts_line():
            prev = start.copy()
            prev.backward_char()
            if prev.get_char().isspace():
                break
            start = prev
        token = self.buffer.get_text(start, cursor, False)
        return (token, start, cursor) if token else None

    def _update_suggestions(self) -> None:
        if self._recalling:
            self.popover.popdown()
            return
        current = self._current_token()
        items: list[tuple[str, str, str]] = []
        if current:
            token, start, _ = current
            if token.startswith("/") and start.starts_line() and start.get_line() == 0:
                query = token[1:].lower()
                def matches(c):
                    names = [c.get("name", "")] + list(c.get("aliases") or [])
                    return any(query in n.lower() for n in names)

                def rank(c):
                    names = [c.get("name", "")] + list(c.get("aliases") or [])
                    exact = any(n.lower() == query for n in names)
                    prefix = any(n.lower().startswith(query) for n in names)
                    return (not exact, not prefix, c.get("name", ""))

                items = [
                    ("/" + c["name"], c.get("description", ""), "command", c.get("tag", ""), c.get("aliases") or [])
                    for c in sorted((c for c in self.commands if matches(c)), key=rank)
                ][:MAX_SUGGESTIONS]
            elif token.startswith("@"):
                query = token[1:].lower()
                files = self._project_files()
                if files is not None:
                    ranked = [f for f in files if query in f.lower()]
                    ranked.sort(key=lambda f: (not os.path.basename(f).lower().startswith(query), len(f)))
                    items = [("@" + f, "", "file", "", []) for f in ranked[:MAX_SUGGESTIONS]]
        if not items:
            self.popover.popdown()
            return
        while row := self.suggestions.get_row_at_index(0):
            self.suggestions.remove(row)
        for value, description, kind, tag, aliases in items:
            row = Gtk.ListBoxRow()
            row.value = value
            box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, margin_top=4, margin_bottom=4, margin_start=6, margin_end=6)
            head = Gtk.Box(spacing=8)
            name = Gtk.Label(label=value, xalign=0, ellipsize=Pango.EllipsizeMode.MIDDLE)
            name.add_css_class("monospace")
            head.append(name)
            if aliases:
                alias = Gtk.Label(label=" ".join("/" + a for a in aliases), xalign=0)
                alias.add_css_class("meta")
                head.append(alias)
            if tag:
                badge = Gtk.Label(label=tag, xalign=1, hexpand=True)
                badge.add_css_class("command-tag")
                head.append(badge)
            box.append(head)
            if description:
                desc = Gtk.Label(label=description, xalign=0, ellipsize=Pango.EllipsizeMode.END, max_width_chars=70)
                desc.add_css_class("caption")
                desc.add_css_class("dim-label")
                box.append(desc)
            row.set_child(box)
            self.suggestions.append(row)
        self.suggestions.select_row(self.suggestions.get_row_at_index(0))
        self._suggest_kind = items[0][2]
        self.popover.popup()

    def _project_files(self) -> list[str] | None:
        if self._files is None:
            self._files = []

            def scan():
                files = project_files(self.cwd)
                GLib.idle_add(self._files_ready, files)

            threading.Thread(target=scan, daemon=True).start()
            return None
        return self._files

    def _files_ready(self, files: list[str]) -> bool:
        self._files = files
        self._update_suggestions()
        return GLib.SOURCE_REMOVE

    def _move_selection(self, step: int) -> None:
        row = self.suggestions.get_selected_row()
        index = (row.get_index() if row else -1) + step
        target = self.suggestions.get_row_at_index(max(0, index))
        if target:
            self.suggestions.select_row(target)
            target.grab_focus()
            self.text.grab_focus()

    def _apply_suggestion(self, row) -> None:
        current = self._current_token()
        if not current:
            return
        _, start, end = current
        self.buffer.delete(start, end)
        self.buffer.insert_at_cursor(row.value + " ")
        self.popover.popdown()
        self.text.grab_focus()
