"""Chat view: a rich conversation UI over a live `claude` stream-json process."""

from __future__ import annotations

import base64
import logging
import os
import shlex
import threading
import time

from gi.repository import Adw, GLib, GObject, Gtk

from .agent import ClaudeAgent
from .composer import Composer
from .sessions import find_transcript
from .transcript import load_history
from .trust import is_trusted, project_config
from .widgets import (
    Divider,
    MarkdownBlock,
    Notice,
    PermissionPrompt,
    PlanPrompt,
    QuestionPrompt,
    ThinkingBlock,
    TodoPanel,
    ToolCard,
    TurnFooter,
    UserBubble,
    result_text,
    spinner,
)

log = logging.getLogger(__name__)

HISTORY_BATCH = 30
STICK_THRESHOLD = 80
PROMPT_NOISE = ("<command-", "<local-command", "<system-reminder", "<bash-", "<task-notification", "Caveat:")

STARTERS = (
    "Explain how this project is organised",
    "Review my uncommitted changes",
    "Find and fix a bug",
    "Write tests for the code I changed",
)

# Interactive TUI screens that have no stream-json equivalent.
TERMINAL_ONLY = {
    "config", "settings", "mcp", "plugin", "plugins", "permissions", "agents", "hooks", "login",
    "logout", "doctor", "memory", "resume", "status", "ide", "theme", "vim", "terminal-setup",
    "statusline", "privacy-settings", "export", "model", "output-style", "install-github-app",
    "rewind", "upgrade", "usage", "bashes", "tasks", "add-dir", "feedback", "bug",
}


def _clean_user_text(content) -> str | None:
    if isinstance(content, list):
        if any(isinstance(b, dict) and b.get("type") == "tool_result" for b in content):
            return None
        content = "\n".join(b.get("text", "") for b in content if isinstance(b, dict) and b.get("type") == "text")
    if not isinstance(content, str):
        return None
    text = content.strip()
    if not text or text.startswith(PROMPT_NOISE):
        return None
    return text


class ChatView(Gtk.Box):
    __gsignals__ = {
        "changed": (GObject.SignalFlags.RUN_FIRST, None, ()),
        "finished-turn": (GObject.SignalFlags.RUN_FIRST, None, ()),
        "request": (GObject.SignalFlags.RUN_FIRST, None, (str, str)),
    }

    kind = "chat"

    def __init__(self, app, session_id: str, cwd: str, title: str, mode: str, source_id: str | None = None):
        super().__init__(orientation=Gtk.Orientation.VERTICAL)
        self.add_css_class("chat-view")
        self.app = app
        self.session_id = session_id
        self.cwd = cwd
        self.title = title
        self.mode = mode
        self.source_id = source_id
        self.agent: ClaudeAgent | None = None
        self.running = False
        self.busy = False
        self.started = False
        self.permission_mode = None
        self._turn_started = 0.0
        self._texts: dict[str, MarkdownBlock] = {}
        self._thinking: dict[str, ThinkingBlock] = {}
        self._tools: dict[str, ToolCard] = {}
        self._stream_blocks: dict[int, object] = {}
        self._stream_message: str | None = None
        self._prompt = None
        self._prompt_queue: list[dict] = []
        self._stick = True
        self._tick_source = 0
        self._turn_texts: list[MarkdownBlock] = []

        self.banner = Adw.Banner()
        self.banner.connect("button-clicked", lambda *_: self.restart())
        self.append(self.banner)

        self.feed = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=16)
        self.feed.add_css_class("feed")
        clamp = Adw.Clamp(maximum_size=820, tightening_threshold=640, child=self.feed)
        self.scroller = Gtk.ScrolledWindow(vexpand=True, hscrollbar_policy=Gtk.PolicyType.NEVER, child=clamp)
        adjustment = self.scroller.get_vadjustment()
        adjustment.connect("value-changed", self._on_scrolled)
        adjustment.connect("notify::upper", self._on_content_grew)
        self.append(self.scroller)

        self.empty = Adw.StatusPage(
            icon_name="io.github.sergarsilla.Atrium",
            title="What are we working on?",
            description=f"Claude Code in {os.path.basename(cwd.rstrip('/')) or cwd}",
            vexpand=True,
        )
        self.empty.add_css_class("compact")
        chips = Gtk.FlowBox(selection_mode=Gtk.SelectionMode.NONE, max_children_per_line=2, column_spacing=8, row_spacing=8, halign=Gtk.Align.CENTER, homogeneous=True)
        for text in STARTERS:
            chip = Gtk.Button(label=text)
            chip.add_css_class("starter")
            chip.connect("clicked", lambda _b, t=text: self.composer.insert_text(t))
            chips.append(chip)
        self.empty.set_child(chips)

        bottom = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=6)
        bottom.add_css_class("chat-bottom")
        self.todos = TodoPanel()
        bottom.append(self.todos)

        self.status = Gtk.Box(spacing=8, visible=False)
        self.status.add_css_class("status-line")
        self.status.append(spinner())
        self.status_label = Gtk.Label(xalign=0, hexpand=True)
        self.status_label.add_css_class("dim-label")
        self.status.append(self.status_label)
        bottom.append(self.status)

        self.prompt_slot = Gtk.Box(orientation=Gtk.Orientation.VERTICAL)
        # Tall prompts (many questions, long plans) scroll instead of pushing buttons off-screen.
        self.prompt_scroller = Gtk.ScrolledWindow(child=self.prompt_slot, propagate_natural_height=True)
        self.prompt_scroller.set_policy(Gtk.PolicyType.NEVER, Gtk.PolicyType.AUTOMATIC)
        bottom.append(self.prompt_scroller)

        self.composer = Composer(cwd)
        self.composer.connect("submit", self._on_submit)
        self.composer.connect("stop", lambda *_: self.interrupt())
        self.composer.connect("mode-changed", lambda _c, mode: self._set_mode(mode))
        self.composer.connect("model-changed", lambda _c, model: self.agent and self.agent.set_model(None if model == "default" else model))
        bottom.append(self.composer)

        self.append(Adw.Clamp(maximum_size=860, tightening_threshold=640, child=bottom))

    # ---- view interface -------------------------------------------------

    def start(self) -> None:
        if self.started:
            return
        self.started = True
        self._load_history()
        self.app.environment.when_ready(self._spawn)

    def terminate(self) -> None:
        if self.agent:
            self.agent.stop()

    @property
    def needs_confirm(self) -> bool:
        return self.busy or self._prompt is not None

    def copy(self) -> None:
        widget = self.get_root().get_focus() if self.get_root() else None
        if isinstance(widget, Gtk.Label):
            bounds = widget.get_selection_bounds()
            if bounds and bounds[0]:
                _, start, end = bounds
                widget.get_clipboard().set(widget.get_text()[start:end])

    def paste(self) -> None:
        self.composer.paste()

    def apply_appearance(self) -> None:
        pass

    def focus(self) -> None:
        if self._prompt:
            self._prompt.focus()
        else:
            self.composer.focus()

    def set_title(self, title: str) -> None:
        if title and title != self.title:
            self.title = title
            self.emit("changed")

    # ---- process --------------------------------------------------------

    def _session_args(self) -> list[str]:
        if self.mode == "new":
            return ["--session-id", self.session_id]
        if self.mode == "fork":
            return ["--resume", self.source_id, "--fork-session", "--session-id", self.session_id]
        return ["--resume", self.session_id]

    def _spawn(self) -> None:
        claude = self.app.environment.claude
        if not claude:
            self._show_banner("Claude Code was not found on PATH. Set its location in Preferences.", "Retry")
            return
        if not os.path.isdir(self.cwd):
            self._show_banner(f"Folder no longer exists: {self.cwd}", None)
            return
        if not is_trusted(self.cwd, self.app.environment.env, self.app.state["trusted"]):
            self._ask_trust()
            return
        try:
            extra = shlex.split(self.app.settings["extra_args"])
        except ValueError:
            self._show_banner("The extra arguments in Preferences have unbalanced quotes.", "Retry")
            return
        self.agent = ClaudeAgent(claude, self.cwd, self.app.environment.envv(), self._session_args(), extra)
        self.agent.connect("ready", self._on_ready)
        self.agent.connect("event", self._on_event)
        self.agent.connect("permission", self._on_permission)
        self.agent.connect("permission-cancelled", self._on_permission_cancelled)
        self.agent.connect("exited", self._on_exited)
        try:
            self.agent.start()
        except GLib.Error as error:
            self._show_banner(f"Could not start Claude Code: {error.message}", "Retry")
            return
        if self.mode == "fork":
            self.mode = "resume"
        self.running = True
        self.banner.set_revealed(False)
        self.emit("changed")

    def _ask_trust(self) -> None:
        card = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=10)
        card.add_css_class("prompt-card")
        title = Gtk.Label(label="Do you trust this folder?", xalign=0)
        title.add_css_class("heading")
        card.append(title)
        found = project_config(self.cwd)
        text = (f"{self.cwd}\n\nClaude Code will read files here and may run hooks and MCP servers "
                "that the folder defines. Only continue if you trust its contents.")
        if found:
            text += "\n\nProject configuration found: " + ", ".join(found)
        body = Gtk.Label(label=text, xalign=0, wrap=True, selectable=True)
        card.append(body)
        buttons = Gtk.Box(spacing=8, halign=Gtk.Align.END)
        terminal = Gtk.Button(label="Open in Terminal Instead")
        terminal.connect("clicked", lambda *_: self.emit("request", "terminal", ""))
        trust = Gtk.Button(label="Trust Folder")
        trust.add_css_class("suggested-action")

        def accept(*_):
            trusted = list(self.app.state["trusted"])
            trusted.append(os.path.realpath(self.cwd))
            self.app.state["trusted"] = trusted
            self.app.state.save()
            self._prompt = None
            self.prompt_slot.remove(card)
            self.composer.set_visible(True)
            self._spawn()

        trust.connect("clicked", accept)
        buttons.append(terminal)
        buttons.append(trust)
        card.append(buttons)
        self._clear_prompt()
        card.request_id = ""
        card.focus = lambda: None
        self._fit_prompt_area()
        self._prompt = card
        self.prompt_slot.append(card)
        self.composer.set_visible(False)

    def restart(self) -> None:
        if self.running:
            return
        self.mode = "resume" if find_transcript(self.session_id, self.app.projects_root) else "new"
        self.app.environment.set_override(self.app.settings["claude_path"])
        self._spawn()

    def _on_ready(self, _agent, info: dict) -> None:
        commands = [c for c in info.get("commands", []) if isinstance(c, dict)]
        commands += [{"name": "clear", "description": "Start a new conversation in this folder"},
                     {"name": "terminal", "description": "Switch this session to the terminal view"}]
        self.composer.set_commands(commands)
        self.composer.set_models([m for m in info.get("models", []) if isinstance(m, dict)], self._model_arg())
        mode = info.get("current_permission_mode")
        if mode:
            self.permission_mode = mode
            self.composer.set_mode(mode)

    def _model_arg(self) -> str | None:
        """The model forced through extra arguments, so the picker never shows the wrong one."""
        try:
            args = shlex.split(self.app.settings["extra_args"])
        except ValueError:
            return None
        for i, arg in enumerate(args):
            if arg == "--model" and i + 1 < len(args):
                return args[i + 1]
            if arg.startswith("--model="):
                return arg.split("=", 1)[1]
        return None

    def _on_exited(self, _agent, code: int, stderr: str) -> None:
        self.running = False
        self._set_busy(False)
        self._prompt_queue.clear()
        self._clear_prompt()
        if code != 0:
            self.feed.append(Notice(f"Claude Code stopped (exit code {code}).", "error", stderr.strip() or None))
        self._show_banner("Claude Code is not running", "Resume")
        self.emit("changed")

    def _show_banner(self, text: str, button: str | None) -> None:
        self.banner.set_title(text)
        self.banner.set_button_label(button)
        self.banner.set_revealed(True)

    # ---- history --------------------------------------------------------

    def _load_history(self) -> None:
        source = self.source_id if self.mode == "fork" else self.session_id
        path = find_transcript(source, self.app.projects_root) if source and self.mode != "new" else None
        if not path:
            self._show_empty(True)
            return

        def work():
            records, truncated = load_history(path)
            GLib.idle_add(self._render_history, records, truncated)

        threading.Thread(target=work, daemon=True).start()

    def _render_history(self, records: list[dict], truncated: bool) -> bool:
        if truncated:
            self.feed.append(Divider("Earlier messages are hidden — open the terminal view to see everything"))
        if not records:
            self._show_empty(True)
            return GLib.SOURCE_REMOVE
        queue = list(records)

        def batch():
            for record in queue[:HISTORY_BATCH]:
                self._render_record(record)
            del queue[:HISTORY_BATCH]
            self._scroll_to_end()
            return GLib.SOURCE_CONTINUE if queue else GLib.SOURCE_REMOVE

        GLib.idle_add(batch)
        return GLib.SOURCE_REMOVE

    def _render_record(self, record: dict) -> None:
        kind = record.get("type")
        if kind == "system":
            if record.get("subtype") == "compact_boundary":
                self.feed.append(Divider("Conversation compacted"))
            return
        message = record.get("message") or {}
        if kind == "user":
            if record.get("isCompactSummary"):
                return
            text = _clean_user_text(message.get("content"))
            if text:
                self.feed.append(UserBubble(text))
            else:
                self._apply_tool_results(message.get("content"), None)
        elif kind == "assistant":
            self._render_assistant_blocks(message, None, final=True)

    def _show_empty(self, show: bool) -> None:
        parent = self.empty.get_parent()
        if show and not parent:
            self.feed.append(self.empty)
        elif not show and parent:
            self.feed.remove(self.empty)

    # ---- live events ----------------------------------------------------

    def _on_event(self, _agent, message: dict) -> None:
        kind = message.get("type")
        parent = message.get("parent_tool_use_id")
        if kind == "stream_event":
            if not parent:
                self._on_stream(message.get("event") or {})
        elif kind == "assistant":
            if parent:
                self._subagent_step(parent, message)
            else:
                self._render_assistant_blocks(message.get("message") or {}, message, final=True)
        elif kind == "user":
            if not parent:
                self._apply_tool_results((message.get("message") or {}).get("content"), message)
        elif kind == "result":
            self._on_result(message)
        elif kind == "system":
            self._on_system(message)
        elif kind == "rate_limit_event":
            info = message.get("rate_limit_info") or {}
            if info.get("status") not in (None, "allowed"):
                self.feed.append(Notice(f"Usage limit reached ({info.get('rateLimitType', 'limit')}).", "warning"))

    def _on_system(self, message: dict) -> None:
        subtype = message.get("subtype")
        if subtype == "init":
            mode = message.get("permissionMode")
            if mode:
                self.permission_mode = mode
                self.composer.set_mode(mode)
            model = message.get("model")
            if model and self.composer.models:
                self.composer.set_models(self.composer.models, model)
        elif subtype == "status":
            status = message.get("status")
            if status == "compacting":
                self.status_label.set_label("Compacting conversation…")
        elif subtype == "compact_boundary":
            self.feed.append(Divider("Conversation compacted"))
        elif subtype == "api_retry" or subtype == "api_error":
            self.status_label.set_label("API error — retrying…")

    def _on_stream(self, event: dict) -> None:
        etype = event.get("type")
        if etype == "message_start":
            self._stream_message = (event.get("message") or {}).get("id")
            self._stream_blocks = {}
        elif etype == "content_block_start":
            block = event.get("content_block") or {}
            index = event.get("index", 0)
            btype = block.get("type")
            key = f"{self._stream_message}:{index}"
            if btype == "text":
                widget = MarkdownBlock(block.get("text", ""))
                self._texts[key] = widget
            elif btype == "thinking":
                widget = ThinkingBlock(block.get("thinking", ""))
                self._thinking[key] = widget
            elif btype in ("tool_use", "server_tool_use"):
                widget = self._tool_card(block.get("id", key), block.get("name", "tool"), block.get("input") or {})
            else:
                return
            self._stream_blocks[index] = widget
            if not widget.get_parent():
                self._append(widget)
        elif etype == "content_block_delta":
            widget = self._stream_blocks.get(event.get("index", 0))
            delta = event.get("delta") or {}
            if isinstance(widget, MarkdownBlock) and delta.get("type") == "text_delta":
                widget.append(delta.get("text", ""))
            elif isinstance(widget, ThinkingBlock) and delta.get("type") == "thinking_delta":
                widget.append_text(delta.get("thinking", ""))

    def _render_assistant_blocks(self, message: dict, _event, final: bool) -> None:
        msg_id = message.get("id") or ""
        content = message.get("content") or []
        if isinstance(content, str):
            content = [{"type": "text", "text": content}]
        for block in content:
            if not isinstance(block, dict):
                continue
            btype = block.get("type")
            if btype == "text":
                text = block.get("text", "")
                widget = self._pop_streaming(self._texts, msg_id, lambda w: isinstance(w, MarkdownBlock))
                if widget:
                    widget.set_text(text)
                elif text.strip():
                    self._append(MarkdownBlock(text))
            elif btype == "thinking":
                widget = self._pop_streaming(self._thinking, msg_id, lambda w: True)
                if widget:
                    widget.finish(block.get("thinking", ""))
                elif block.get("thinking", "").strip():
                    thinking = ThinkingBlock(block.get("thinking", ""))
                    thinking.finish()
                    self._append(thinking)
            elif btype in ("tool_use", "server_tool_use"):
                card = self._tool_card(block.get("id", ""), block.get("name", "tool"), block.get("input") or {})
                card.set_input(block.get("input") or {})
                if not card.get_parent():
                    self._append(card)
                if block.get("name") == "TodoWrite":
                    self.todos.update((block.get("input") or {}).get("todos") or [])

    def _pop_streaming(self, store: dict, msg_id: str, accept):
        for key in [k for k in store if k.startswith(f"{msg_id}:")]:
            widget = store.pop(key)
            if accept(widget):
                return widget
        return None

    def _tool_card(self, tool_id: str, name: str, data: dict) -> ToolCard:
        card = self._tools.get(tool_id)
        if not card:
            card = ToolCard(tool_id, name, data, self.cwd)
            self._tools[tool_id] = card
        return card

    def _apply_tool_results(self, content, _event) -> None:
        if not isinstance(content, list):
            return
        for block in content:
            if isinstance(block, dict) and block.get("type") == "tool_result":
                card = self._tools.get(block.get("tool_use_id", ""))
                if card:
                    card.set_result(block.get("content"), bool(block.get("is_error")))

    def _subagent_step(self, parent: str, message: dict) -> None:
        card = self._tools.get(parent)
        if not card:
            return
        for block in (message.get("message") or {}).get("content") or []:
            if isinstance(block, dict) and block.get("type") == "tool_use":
                card.subagent_progress(block.get("name", ""))

    def _on_result(self, message: dict) -> None:
        self._set_busy(False)
        seconds = (message.get("duration_ms") or 0) / 1000
        if message.get("is_error") or message.get("subtype", "success") != "success":
            errors = message.get("errors") or []
            detail = result_text(message.get("result")) or "\n".join(str(e) for e in errors)
            self._append(Notice("The turn ended with an error.", "error", detail or None))
        elif seconds:
            reply = "\n\n".join(block.text.strip() for block in self._turn_texts if block.text.strip())
            self._append(TurnFooter(f"Done in {seconds:.0f}s" if seconds >= 1 else "Done", reply))
        self._turn_texts = []
        for card in self._tools.values():
            if not card.done:
                card.status.set_visible_child_name("cancelled")
                card.done = True
        self.emit("finished-turn")
        self.emit("changed")

    # ---- user actions ---------------------------------------------------

    def _on_submit(self, _composer, text: str, attachments) -> None:
        if text.startswith("/"):
            name = text[1:].split(" ", 1)[0].lower()
            if name == "clear":
                self.emit("request", "new-session", "")
                return
            if name == "terminal":
                self.emit("request", "terminal", "")
                return
            if name in TERMINAL_ONLY:
                self.emit("request", "terminal", text)
                return
        if not self.agent or not self.running:
            self.restart()
            if not self.agent:
                return
        self._show_empty(False)
        images = [a.texture for a in attachments]
        self._append(UserBubble(text, images))
        content = [
            {"type": "image", "source": {"type": "base64", "media_type": "image/png", "data": base64.b64encode(a.png).decode()}}
            for a in attachments
        ]
        if text:
            content.append({"type": "text", "text": text})
        self.agent.send_prompt(content, self.session_id)
        self._stick = True
        self._set_busy(True)
        self._scroll_to_end()

    def interrupt(self) -> None:
        if self.agent and self.busy:
            self.agent.interrupt()
            self.status_label.set_label("Stopping…")

    def _set_mode(self, mode: str) -> None:
        self.permission_mode = mode
        if self.agent and self.running:
            self.agent.set_permission_mode(mode)

    def _set_busy(self, busy: bool) -> None:
        self.busy = busy
        self.composer.set_busy(busy)
        self.status.set_visible(busy)
        if busy:
            self._turn_started = time.monotonic()
            self._tick()
            if not self._tick_source:
                self._tick_source = GLib.timeout_add_seconds(1, self._tick)
        elif self._tick_source:
            GLib.source_remove(self._tick_source)
            self._tick_source = 0
        self.emit("changed")

    def _tick(self) -> bool:
        if not self.busy:
            self._tick_source = 0
            return GLib.SOURCE_REMOVE
        elapsed = int(time.monotonic() - self._turn_started)
        self.status_label.set_label(f"Working… {elapsed}s · Esc to stop")
        return GLib.SOURCE_CONTINUE

    # ---- permissions ----------------------------------------------------

    def _on_permission(self, _agent, request: dict) -> None:
        # Parallel tool calls can ask at once; answer them one at a time, never drop one.
        if self._prompt:
            self._prompt_queue.append(request)
            return
        self._show_permission(request)

    def _show_permission(self, request: dict) -> None:
        tool = (request.get("request") or {}).get("tool_name")
        if tool == "AskUserQuestion":
            prompt = QuestionPrompt(request)
        elif tool == "ExitPlanMode":
            prompt = PlanPrompt(request)
        else:
            prompt = PermissionPrompt(request, self.cwd)
        prompt.connect("decided", self._on_decided)
        self._fit_prompt_area()
        self._prompt = prompt
        self.prompt_slot.append(prompt)
        self.composer.set_visible(False)
        GLib.idle_add(lambda: prompt.focus() or False)
        self.emit("finished-turn")

    def _on_decided(self, prompt, behaviour: str, data: dict) -> None:
        if not self.agent:
            return
        if behaviour == "allow":
            self.agent.allow(prompt.request_id, data.get("input") or {}, data.get("permissions"))
            for permission in data.get("permissions") or []:
                if permission.get("type") == "setMode" and permission.get("mode"):
                    self.permission_mode = permission["mode"]
                    self.composer.set_mode(permission["mode"])
        else:
            self.agent.deny(prompt.request_id, data.get("message", "Denied"), bool(data.get("interrupt")))
        self._next_prompt()

    def _on_permission_cancelled(self, _agent, request_id: str) -> None:
        self._prompt_queue = [r for r in self._prompt_queue if r.get("request_id") != request_id]
        if self._prompt and self._prompt.request_id == request_id:
            self._next_prompt()

    def _next_prompt(self) -> None:
        self._clear_prompt()
        if self._prompt_queue:
            self._show_permission(self._prompt_queue.pop(0))

    def _fit_prompt_area(self) -> None:
        self.prompt_scroller.set_max_content_height(max(240, int(self.get_height() * 0.6)))

    def _clear_prompt(self) -> None:
        if self._prompt:
            self.prompt_slot.remove(self._prompt)
            self._prompt = None
        self.composer.set_visible(True)
        self.composer.focus()

    # ---- scrolling ------------------------------------------------------

    def _append(self, widget: Gtk.Widget) -> None:
        if isinstance(widget, MarkdownBlock):
            self._turn_texts.append(widget)
        self._show_empty(False)
        self.feed.append(widget)

    def _on_scrolled(self, adjustment) -> None:
        bottom = adjustment.get_upper() - adjustment.get_page_size()
        self._stick = adjustment.get_value() >= bottom - STICK_THRESHOLD

    def _on_content_grew(self, adjustment, _pspec) -> None:
        if self._stick:
            adjustment.set_value(adjustment.get_upper() - adjustment.get_page_size())

    def _scroll_to_end(self) -> None:
        adjustment = self.scroller.get_vadjustment()
        GLib.idle_add(lambda: adjustment.set_value(adjustment.get_upper() - adjustment.get_page_size()) or False)
