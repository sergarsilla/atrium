"""Chat view: a rich conversation UI over a live `claude` stream-json process."""

from __future__ import annotations

import base64
import uuid as uuid_module
import json
import logging
import os
import re
import shlex
import threading
import time
from pathlib import Path

from gi.repository import Adw, GLib, GObject, Gtk

from .agent import ClaudeAgent
from . import accounts, commands, history
from .composer import Composer, tokens_short
from .tasks import TasksPanel
from .taskview import TaskViewer, agent_id_from_result, find_agent_file, find_shell_output, subagents_dir
from .project_start import ProjectStart
from .prune import KEEP_DEFAULT as PRUNE_KEEP, prune_screenshots
from .sessions import find_transcript
from .transcript import load_history, message_before
from .trust import chrome_default, is_trusted, project_config
from .widgets import (
    Divider,
    MarkdownBlock,
    Notice,
    PermissionPrompt,
    PlanPrompt,
    QuestionPrompt,
    SideAnswer,
    ThinkingBlock,
    TodoPanel,
    ToolCard,
    TurnFooter,
    UserBubble,
    result_text,
    spinner,
)

log = logging.getLogger(__name__)

CACHE_TTL = 3600  # Claude Code's main-conversation cache lifetime on a subscription within its limits


def cache_minutes_left(warm_at: float | None, now: float, ttl: int = CACHE_TTL) -> int | None:
    """Minutes the prompt cache has left, or None once the next call has to rebuild it."""
    if warm_at is None:
        return None
    left = ttl - (now - warm_at)
    return max(1, int(left // 60)) if left > 0 else None

HISTORY_BATCH = 30
STICK_THRESHOLD = 80
CONTINUE_PROMPT = "Continue where you left off."
# The CLI's own wording when a subscription limit stops a turn, e.g. "You've hit your 5-hour limit · resets 4:50pm".
LIMIT_TEXT = re.compile(r"^\s*You(?:'ve| have) hit your .*limit", re.IGNORECASE)
PROMPT_NOISE = ("<command-", "<local-command", "<system-reminder", "<bash-", "<task-notification", "Caveat:")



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
        "finished-turn": (GObject.SignalFlags.RUN_FIRST, None, (str, str)),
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
        self._limit_notice = None
        self._limit_offered = False
        self._switch_when_idle: tuple[str, bool, bool] | None = None
        self.fork_at: str | None = None  # a fork "from here": the message the new chat resumes at
        self._awaiting_ids: list = []  # sent prompts whose message id the CLI has not echoed yet
        self._after_ready: list = []
        self._btw_history: list[dict] = []
        self._effort: str | None = None  # this session's effort; None follows the settings
        self._configured_effort: str | None = None
        self._effort_levels: list[str] = []
        self._effort_inflight = False
        self._continue_after_start = False
        active = app.settings["active_account"]
        self.account_id = active if active in accounts.all_ids(app.settings) else accounts.MAIN
        self._cache_warm_at: float | None = None  # wall clock, so a suspended laptop still ages the cache
        GLib.timeout_add_seconds(30, self._tick_cache)
        self._cli_commands: set[str] = set()
        self.remote_url: str | None = None
        self._stick = True
        self._pin_pending = False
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
        # The composer grows while typing and shrinks the visible area from below:
        # keep the latest reply in view when that happens.
        adjustment.connect("notify::page-size", self._on_content_grew)

        previous = next((s for s in app.index_snapshot() if s.cwd == cwd and s.id != session_id), None)
        self.empty = ProjectStart(cwd, previous)
        self.empty.connect("insert", lambda _p, text: self.composer.insert_text(text))
        self.empty.connect("open-session", lambda _p, sid: self.emit("request", "open-session", sid))

        # The dock (tasks, status, prompts, composer) sits centred under the project
        # heading in an empty chat, like the Claude app, and drops to the bottom once
        # the conversation starts.
        bottom = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=6)
        self.dock = bottom
        self.task_panel = TasksPanel()
        self.task_panel.connect("stop", lambda _p, task_id: self.agent and self.agent.request("stop_task", {"task_id": task_id}))
        self.task_panel.connect("open", lambda _p, task_id: self.open_task(task_id))
        self.task_panel.connect("changed", lambda *_: self.emit("changed"))
        bottom.append(self.task_panel)
        self.todos = TodoPanel()
        bottom.append(self.todos)

        self.status = Gtk.Box(spacing=8, visible=False)
        self.status.add_css_class("status-line")
        self.status.append(spinner())
        self.status_label = Gtk.Label(xalign=0)
        self.status.append(self.status_label)
        self.status_time = Gtk.Label(xalign=0, hexpand=True)
        self.status_time.add_css_class("meta")
        self.status.append(self.status_time)
        self.status.append(Gtk.ShortcutLabel(accelerator="Escape", valign=Gtk.Align.CENTER))
        stop_hint = Gtk.Label(label="to stop")
        stop_hint.add_css_class("dim-label")
        self.status.append(stop_hint)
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
        self.composer.connect("model-changed", lambda _c, model: self._model_changed(model))
        self.composer.connect("mcp-opened", lambda _c, popover: self._show_mcp(popover))
        self.composer.connect("remote-stop", lambda *_: self.toggle_remote_control())
        self.composer.connect("account-changed", lambda _c, account_id: self._on_account_picked(account_id))
        self.composer.connect("effort-changed", lambda _c, level: self.set_effort(level or None))
        self.composer.connect("rewind-requested", lambda *_: self.open_rewind_picker())
        bottom.append(self.composer)
        self.refresh_accounts()
        prompts_file = history.history_file(app.projects_root)
        threading.Thread(target=lambda: GLib.idle_add(self.composer.set_history, history.load(prompts_file, cwd)),
                         daemon=True).start()

        self.bottom_slot = Gtk.Box(orientation=Gtk.Orientation.VERTICAL)
        self.bottom_slot.add_css_class("chat-bottom")
        chat_page = Gtk.Box(orientation=Gtk.Orientation.VERTICAL)
        chat_page.append(self.scroller)
        chat_page.append(Adw.Clamp(maximum_size=860, tightening_threshold=640, child=self.bottom_slot))

        start_column = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=22, valign=Gtk.Align.CENTER, margin_bottom=48)
        start_column.add_css_class("chat-start")
        start_column.append(self.empty)
        self.start_slot = Gtk.Box(orientation=Gtk.Orientation.VERTICAL)
        start_column.append(self.start_slot)
        self.empty.remove(self.empty.actions)
        self.empty.actions.set_halign(Gtk.Align.CENTER)
        start_column.append(self.empty.actions)
        start_page = Adw.Clamp(maximum_size=760, tightening_threshold=560, child=start_column, margin_start=16, margin_end=16)

        self.pages = Gtk.Stack(vexpand=True, transition_type=Gtk.StackTransitionType.CROSSFADE, transition_duration=180)
        self.pages.add_named(chat_page, "chat")
        self.pages.add_named(start_page, "start")
        self.append(self.pages)
        self._place_dock(start=False)

    # ---- view interface -------------------------------------------------

    def start(self) -> None:
        if self.started:
            return
        self.started = True
        self._load_history()
        self.app.environment.when_ready(self._spawn)

    def terminate(self) -> None:
        self._terminated = True
        self._restart_pending = False  # a stop for a view switch must not respawn the process
        self._continue_after_start = False
        if self.agent:
            self.agent.stop()
        elif self.running:
            # Still pruning screenshots before the first start: there is no process to wait for.
            self.running = False
            self.emit("changed")

    def carry_state(self) -> dict:
        """What the other view needs to continue this session the same way."""
        return {"account_id": self.account_id, "effort": self._effort, "draft": self.composer._text().strip()}

    def adopt_state(self, state: dict) -> None:
        if state.get("account_id") in accounts.all_ids(self.app.settings):
            self.account_id = state["account_id"]
            self.refresh_accounts()
        if state.get("effort"):
            self._effort = state["effort"]
        if state.get("draft"):
            self.composer.buffer.set_text(state["draft"])

    @property
    def needs_confirm(self) -> bool:
        # A pending CLI request counts; the folder-trust card does not (nothing runs yet).
        return self.busy or bool(self._prompt is not None and getattr(self._prompt, "request_id", ""))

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
            at = ["--resume-session-at", self.fork_at] if self.fork_at else []
            return ["--resume", self.source_id, "--fork-session", "--session-id", self.session_id, *at]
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
        extra += self._chrome_args(extra)
        if self._effort and "--effort" not in extra:  # keeps a chosen effort across restarts and view switches
            extra += ["--effort", self._effort]
        path = find_transcript(self.session_id, self.app.projects_root) if self.mode == "resume" else None
        if path and self.app.settings["prune_screenshots"]:
            self._prune_then_start(path, extra)
            return
        self._start_agent(extra)

    def _prune_then_start(self, path, extra: list[str]) -> None:
        """A resume rewrites the whole prompt cache anyway, so this is the free moment to shrink it."""
        self.running = True  # blocks a second spawn while the transcript is being rewritten

        def work():
            try:
                result = prune_screenshots(path)
            except Exception:  # never let a pruning bug keep the session from starting
                log.exception("pruning %s failed", path)
                result = None
            GLib.idle_add(done, result)

        def done(result):
            self.running = False
            if getattr(self, "_terminated", False):
                return GLib.SOURCE_REMOVE
            if result and result.images:
                self._append(Notice(f"Removed {result.images} older screenshot"
                                    f"{'s' if result.images != 1 else ''} from the context before resuming "
                                    f"({result.bytes_saved / 1e6:.1f} MB); the newest {PRUNE_KEEP} stay."))
            self._start_agent(extra)
            return GLib.SOURCE_REMOVE

        threading.Thread(target=work, daemon=True).start()

    def _start_agent(self, extra: list[str]) -> None:
        claude = self.app.environment.claude
        env = accounts.environment(self.app.environment.env, self.account_id)
        if env is None:
            self._append(Notice(f"The token for {accounts.name_of(self.app.settings, self.account_id)} is no longer "
                                "in the keyring, so this session uses the main account.", "warning"))
            self.account_id = accounts.MAIN
            env = accounts.environment(self.app.environment.env, self.account_id)
        env.setdefault("CLAUDE_CODE_ENABLE_SDK_FILE_CHECKPOINTING", "1")  # lets Rewind restore code
        envv = [f"{key}={value}" for key, value in env.items()]
        support = self.app.environment.supports
        # Message ids for Rewind/Fork, and the subagents' own words for their cards.
        extra = [flag for flag in ("--replay-user-messages", "--forward-subagent-text") if support(flag)] + extra
        self.agent = ClaudeAgent(claude, self.cwd, envv, self._session_args(), extra)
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
        self._cache_warm_at = None  # a fresh process resends the whole conversation
        self._update_cache()
        self.banner.set_revealed(False)
        self.emit("changed")
        if self._continue_after_start:
            self._continue_after_start = False
            self._on_submit(None, CONTINUE_PROMPT, [])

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

    def _chrome_args(self, extra: list[str]) -> list[str]:
        """In stream-json mode the CLI ignores 'Claude in Chrome by default', so pass it explicitly."""
        if "--chrome" in extra or "--no-chrome" in extra:
            return []
        choice = self.app.settings["chrome"]
        wanted = chrome_default(self.app.environment.env) if choice == "auto" else choice == "on"
        return ["--chrome"] if wanted else []

    def restart_process(self) -> None:
        """Stop Claude Code and resume the same conversation: reloads MCP servers, plugins,
        Chrome and settings."""
        if not self.running or not self.agent:
            self.restart()
            return
        self._restart_pending = True
        self.agent.stop()

    def restart(self) -> None:
        if self.running:
            return
        self.mode = "resume" if find_transcript(self.session_id, self.app.projects_root) else "new"
        self.app.environment.set_override(self.app.settings["claude_path"])
        self._spawn()

    def _on_ready(self, _agent, info: dict) -> None:
        reported = [c for c in info.get("commands", []) if isinstance(c, dict)]
        self._cli_commands = {str(c.get("name", "")) for c in reported}
        self._remote_available = bool(info.get("remote_control_available"))
        self.composer.set_commands(commands.suggestions(reported))
        models = [m for m in info.get("models", []) if isinstance(m, dict)]
        self.composer.set_models(models, self._model_arg())
        levels = next((m.get("supportedEffortLevels") for m in models if m.get("supportsEffort")
                       and isinstance(m.get("supportedEffortLevels"), list)), None) or []
        self._effort_levels = [str(level) for level in levels]
        if self.agent:
            # The configured model and effort (user, project and local settings merged by the CLI).
            def configured(data):
                effective = data.get("effective") if isinstance(data, dict) else None
                if not isinstance(effective, dict):
                    return
                model = effective.get("model")
                if isinstance(model, str) and model and not self._model_arg():
                    self.composer.set_models(models, model)
                if self._effort is None:
                    # "applied" is what this process really uses (max cannot be saved in settings,
                    # so "effective" never shows it); without an override it is the default.
                    applied = data.get("applied") if isinstance(data.get("applied"), dict) else {}
                    level = applied.get("effort") or effective.get("effortLevel")
                    self._configured_effort = level if isinstance(level, str) else None
                self.composer.set_effort(self._effort_levels, self._configured_effort, self._effort)

            self.agent.request("get_settings", {}, configured)
        mode = info.get("current_permission_mode")
        if mode:
            self.permission_mode = mode
            self.composer.set_mode(mode)
        self._refresh_meters()
        actions, self._after_ready = self._after_ready, []
        for action in actions:
            action()

    def set_effort(self, level: str | None) -> None:
        """Effort for this session only (apply_flag_settings); settings.json is never touched."""
        self._effort = level
        self.composer.set_effort(self._effort_levels, self._configured_effort, level)
        if not (self.agent and self.running):
            return  # applied with --effort when the process starts

        if self._effort_inflight:
            return  # the CLI takes one apply_flag_settings at a time; the latest choice follows
        self._effort_inflight = True
        sent = level

        def answered(_response=None, error: str | None = None):
            self._effort_inflight = False
            if error:
                self._append(Notice(f"Could not change the effort: {error}", "warning"))
            elif self._effort != sent:
                self.set_effort(self._effort)

        self.agent.request("apply_flag_settings", {"settings": {"effortLevel": level}}, answered,
                           lambda error: answered(error=error))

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
        self._effort_inflight = False  # its answer will never come; the next start passes --effort
        self.task_panel.stop_all()
        if self.remote_url:
            self._remote_changed(None)
        self._set_busy(False)
        self._prompt_queue.clear()
        self._clear_prompt()
        if getattr(self, "_restart_pending", False):
            self._restart_pending = False
            self._append(Divider("Claude Code restarted"))
            self.restart()
            return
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
            records, truncated, results = load_history(path, leaf=self.fork_at if self.mode == "fork" else None)
            GLib.idle_add(self._render_history, records, truncated, results)

        threading.Thread(target=work, daemon=True).start()

    def _render_history(self, records: list[dict], truncated: bool, results: dict) -> bool:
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
            if queue:
                return GLib.SOURCE_CONTINUE
            self._settle_history_tools(results)
            return GLib.SOURCE_REMOVE

        GLib.idle_add(batch)
        return GLib.SOURCE_REMOVE

    def _settle_history_tools(self, results: dict) -> None:
        """A saved conversation is finished: no tool card may stay spinning."""
        for tool_id, card in self._tools.items():
            if card.done:
                continue
            if tool_id in results:
                content, is_error = results[tool_id]
                card.set_result(content, is_error)
            elif not self.busy:
                card.status.set_visible_child_name("cancelled")
                card.done = True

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
                bubble = UserBubble(text)
                if record.get("uuid"):
                    bubble.set_message(record["uuid"], self._rewind_from, self._fork_from)
                self.feed.append(bubble)
            else:
                self._apply_tool_results(message.get("content"), None)
        elif kind == "assistant":
            self._render_assistant_blocks(message, None, final=True)

    def _show_empty(self, show: bool) -> None:
        self._place_dock(start=show)

    def _place_dock(self, start: bool) -> None:
        target = self.start_slot if start else self.bottom_slot
        if self.dock.get_parent() is not target:
            if self.dock.get_parent():
                self.dock.get_parent().remove(self.dock)
            target.append(self.dock)
        self.pages.set_visible_child_name("start" if start else "chat")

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
                self._cache_warm_at = time.time()
                self._update_cache()
                self._render_assistant_blocks(message.get("message") or {}, message, final=True)
        elif kind == "user":
            if not parent:
                if message.get("isReplay"):
                    self._on_replayed_prompt(message)
                self._apply_tool_results((message.get("message") or {}).get("content"), message)
        elif kind == "result":
            self._on_result(message)
        elif kind == "system":
            self._on_system(message)
        elif kind == "rate_limit_event":
            self._on_rate_limit(message.get("rate_limit_info"))

    def _on_system(self, message: dict) -> None:
        subtype = message.get("subtype")
        if subtype == "init":
            mode = message.get("permissionMode")
            if mode:
                self.permission_mode = mode
                self.composer.set_mode(mode)
            model = message.get("model")
            if model and self.composer.models:
                self.composer.show_running_model(model)
        elif subtype == "status":
            status = message.get("status")
            if status == "compacting":
                self.status_label.set_label("Compacting the conversation")
        elif subtype == "compact_boundary":
            self.feed.append(Divider("Conversation compacted"))
        elif subtype == "api_retry" or subtype == "api_error":
            self.status_label.set_label("The API returned an error, retrying")
        elif subtype in ("task_started", "task_progress", "task_updated", "task_notification", "background_tasks_changed"):
            note = self.task_panel.handle(message)
            card = self._tools.get(str(message.get("tool_use_id") or ""))
            if card and subtype == "task_progress" and message.get("description"):
                usage = message.get("usage") if isinstance(message.get("usage"), dict) else {}
                tool_uses = usage.get("tool_uses")
                card.subagent_progress(str(message["description"]), tool_uses if isinstance(tool_uses, int) else None)
            if note:
                self._append(Divider(note))

    def _on_stream(self, event: dict) -> None:
        etype = event.get("type")
        if etype == "message_start":
            if not self.busy:
                self._set_busy(True)  # Claude resumed on its own, e.g. after a background task ended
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
                if widget.name in ("Bash", "Agent", "Task"):  # live only, never for saved history
                    widget.offer_background(lambda tid: self.agent and self.agent.request("background_tasks", {"tool_use_id": tid}))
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
            if name in ("Agent", "Task"):
                card.offer_conversation(self._open_subagent_card)
        return card

    # ---- rewind and fork -----------------------------------------------

    def _on_replayed_prompt(self, message: dict) -> None:
        """The CLI echoes each prompt it accepted with its message id (--replay-user-messages)."""
        content = (message.get("message") or {}).get("content")
        text = content if isinstance(content, str) else "\n".join(
            b.get("text", "") for b in content or [] if isinstance(b, dict) and b.get("type") == "text")
        uuid = message.get("uuid")
        if not uuid:
            return
        match = next((b for b in self._awaiting_ids if b.sent_uuid == uuid), None) or next(
            (b for b in self._awaiting_ids if b.text.strip() == (text or "").strip()), None)
        if match:
            self._awaiting_ids.remove(match)
            match.set_queued(None)  # echoed when it starts running
            match.set_message(uuid, self._rewind_from, self._fork_from)

    def _cancel_queued(self, bubble) -> None:
        """Take a queued prompt back before Claude reaches it, and put it in the composer to edit."""
        if not (self.agent and self.running and bubble.sent_uuid):
            return

        def answered(data):
            if isinstance(data, dict) and data.get("cancelled"):
                if bubble in self._awaiting_ids:
                    self._awaiting_ids.remove(bubble)
                if bubble.get_parent() is self.feed:
                    self.feed.remove(bubble)
                draft = self.composer._text()
                self.composer.buffer.set_text(bubble.text + ("\n" + draft if draft.strip() else ""))
                self.composer.text.grab_focus()
            else:
                bubble.set_queued(None)
                self._append(Notice("Claude had already started on that message.", "info"))

        self.agent.request("cancel_async_message", {"message_uuid": bubble.sent_uuid}, answered,
                           lambda error: self._append(Notice(f"Could not cancel: {error}", "warning")))

    def _when_running(self, action) -> bool:
        """Run `action` now, or once Claude Code has started; False if it is busy."""
        if self.busy:
            self._append(Notice("Claude is still working. Stop it first (Esc), then rewind or fork.", "warning"))
            return False
        if self.agent and self.running:
            action()
        else:
            self._after_ready.append(action)
            self.restart()
        return True

    def _rewind_from(self, bubble) -> None:
        def ask():
            def preview(data):
                files = data.get("filesChanged") if isinstance(data, dict) and data.get("canRewind") else None
                self._ask_rewind(bubble, [str(f) for f in files or []])

            self.agent.request("rewind_files", {"user_message_id": bubble.uuid, "dry_run": True}, preview,
                               lambda _e: self._ask_rewind(bubble, []))

        self._when_running(ask)

    def _ask_rewind(self, bubble, files: list[str]) -> None:
        excerpt = " ".join(bubble.text.split())
        excerpt = excerpt if len(excerpt) <= 140 else excerpt[:139] + "…"
        if files:
            shown = [os.path.relpath(f, self.cwd) if f.startswith(self.cwd) else f for f in files[:8]]
            more = f" and {len(files) - 8} more" if len(files) > 8 else ""
            code = f"Claude's edits since then can be undone in: {', '.join(shown)}{more}."
        else:
            code = "Claude made no file edits since then that can be undone."
        dialog = Adw.AlertDialog(
            heading="Rewind to this message?",
            body=f"“{excerpt}”\n\nThe conversation goes back to just before it and the message returns to the "
                 f"composer. {code} Changes made by shell commands are never tracked.",
        )
        dialog.add_response("cancel", "Cancel")
        if files:
            dialog.add_response("code", "Code Only")
        dialog.add_response("conversation", "Conversation Only")
        if files:
            dialog.add_response("both", "Conversation and Code")
        default = "both" if files else "conversation"
        dialog.set_response_appearance(default, Adw.ResponseAppearance.SUGGESTED)
        dialog.set_default_response(default)
        dialog.set_close_response("cancel")
        dialog.connect("response", lambda _d, choice: self._do_rewind(bubble, choice))
        dialog.present(self.get_root())

    def _do_rewind(self, bubble, choice: str) -> None:
        if choice == "cancel" or not (self.agent and self.running):
            return

        def conversation():
            self.agent.request("rewind_conversation", {"target_message_uuid": bubble.uuid}, rewound,
                               lambda error: self._append(Notice(f"Could not rewind: {error}", "error")))

        def rewound(data):
            if not isinstance(data, dict) or not data.get("rewound"):
                self._append(Notice("Claude Code did not rewind the conversation.", "error"))
                return
            self._drop_from(bubble)
            self.composer.buffer.set_text(str(data.get("prefillText") or bubble.text))
            self.composer.text.grab_focus()
            self._refresh_meters()

        def files_done(data, then=None):
            if isinstance(data, dict) and data.get("canRewind") is not False:
                self._append(Divider("Files restored to before that message"))
            else:
                self._append(Notice("Claude Code could not restore the files.", "error"))
            if then:
                then()

        if choice in ("code", "both"):
            self.agent.request("rewind_files", {"user_message_id": bubble.uuid},
                               lambda d: files_done(d, conversation if choice == "both" else None),
                               lambda error: self._append(Notice(f"Could not restore the files: {error}", "error")))
        else:
            conversation()

    def _drop_from(self, bubble) -> None:
        """Remove a rewound message and everything after it from the chat."""
        child = bubble
        while child is not None:
            following = child.get_next_sibling()
            self.feed.remove(child)
            child = following
        self._turn_texts = []
        self._awaiting_ids = [b for b in self._awaiting_ids if b.get_parent() is self.feed]

    def _fork_from(self, bubble) -> None:
        """A new chat with the conversation up to just before this message, which waits in its composer."""
        path = find_transcript(self.session_id, self.app.projects_root)
        if not path:
            return

        def work():
            before = message_before(path, bubble.uuid)
            GLib.idle_add(lambda: self.emit("request", "fork-at", json.dumps(
                {"source": self.session_id, "at": before or "", "prefill": bubble.text})) and False)

        threading.Thread(target=work, daemon=True).start()

    # ---- /btw, /reload-plugins, /context ---------------------------------

    def _side_question(self, question: str) -> None:
        """Asked beside the conversation (side_question): Claude sees it, the transcript does not."""
        if not question:
            self._append(Notice("Ask with /btw followed by your question."))
            return
        card = SideAnswer(question)
        self._show_empty(False)
        self._append(card)

        def ask():
            def answered(data):
                text = str(data.get("response") or "") if isinstance(data, dict) else ""
                card.set_answer(text or "No answer.")
                if text:
                    self._btw_history.append({"question": question, "response": text})

            self.agent.request("side_question", {"question": question, "history": self._btw_history[-10:]},
                               answered, lambda error: card.set_answer(f"Could not ask: {error}"))

        if self.agent and self.running:
            ask()
        else:
            self._after_ready.append(ask)
            self.restart()

    def _reload_plugins(self) -> None:
        """Plugins, skills, commands and agents without restarting Claude Code."""
        if not (self.agent and self.running):
            self.restart()
            return

        def done(data):
            reported = [c for c in (data or {}).get("commands", []) if isinstance(c, dict)] if isinstance(data, dict) else []
            if reported:
                self._cli_commands = {str(c.get("name", "")) for c in reported}
                self.composer.set_commands(commands.suggestions(reported))
            self._append(Divider("Plugins reloaded"))

        def failed(error):
            busy = "busy" in error
            self._append(Notice("Claude is working; reload plugins when it finishes." if busy
                                else f"Could not reload plugins: {error}", "warning"))

        self.agent.request("reload_plugins", {}, done, failed)

    def _show_context(self) -> None:
        """What fills the context window, like the CLI's /context."""
        if not (self.agent and self.running):
            self._after_ready.append(self._show_context)
            self.restart()
            return

        def show(data):
            if not isinstance(data, dict):
                return
            total, limit = int(data.get("totalTokens") or 0), int(data.get("maxTokens") or 0)
            dialog = Adw.Dialog(title="Context", content_width=460)
            box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=12, margin_top=12, margin_bottom=18,
                          margin_start=18, margin_end=18)
            head = Gtk.Label(xalign=0, wrap=True, label=f"{tokens_short(total)} of {tokens_short(limit)} tokens used"
                             f" ({data.get('percentage', 0)}%), model {data.get('model', '')}")
            head.add_css_class("heading")
            box.append(head)
            group = Adw.PreferencesGroup()
            for category in data.get("categories") or []:
                if not isinstance(category, dict) or not category.get("tokens"):
                    continue
                kind = category.get("kind")
                suffix = {"deferred": " (loaded on demand)", "buffer": " (kept free for compaction)"}.get(kind, "")
                row = Adw.ActionRow(title=GLib.markup_escape_text(str(category.get("name", "")) + suffix))
                value = Gtk.Label(label=tokens_short(int(category["tokens"])))
                value.add_css_class("numeric")
                row.add_suffix(value)
                if kind in ("deferred", "free", "buffer"):
                    row.add_css_class("dim-label")
                group.add(row)
            box.append(group)
            toolbar = Adw.ToolbarView()
            toolbar.add_top_bar(Adw.HeaderBar())
            toolbar.set_content(Gtk.ScrolledWindow(child=box, propagate_natural_height=True, max_content_height=600))
            dialog.set_child(toolbar)
            dialog.present(self.get_root())

        self.agent.request("get_context_usage", {"detail": "full"}, show)

    def prefill(self, text: str) -> None:
        if text:
            self.composer.buffer.set_text(text)

    def open_rewind_picker(self) -> None:
        """Esc Esc in an empty composer, like the CLI: choose a message to rewind to."""
        child, bubbles = self.feed.get_first_child(), []
        while child is not None:
            if isinstance(child, UserBubble) and child.uuid:
                bubbles.append(child)
            child = child.get_next_sibling()
        if not bubbles:
            return
        dialog = Adw.Dialog(title="Rewind", content_width=560, content_height=420)
        listbox = Gtk.ListBox(selection_mode=Gtk.SelectionMode.BROWSE)
        listbox.add_css_class("boxed-list")
        for bubble in reversed(bubbles):
            text = " ".join(bubble.text.split()) or "(image)"
            row = Adw.ActionRow(title=GLib.markup_escape_text(text[:200]), activatable=True)
            row.set_title_lines(2)
            row.bubble = bubble
            listbox.append(row)

        def chosen(_list, row):
            dialog.close()
            self._rewind_from(row.bubble)

        listbox.connect("row-activated", chosen)
        toolbar = Adw.ToolbarView()
        toolbar.add_top_bar(Adw.HeaderBar())
        toolbar.set_content(Gtk.ScrolledWindow(child=Adw.Clamp(child=listbox, margin_top=12, margin_bottom=12,
                                                               margin_start=12, margin_end=12)))
        dialog.set_child(toolbar)
        dialog.present(self.get_root())
        first = listbox.get_row_at_index(0)
        if first:
            listbox.select_row(first)
            dialog.set_focus(first)

    # ---- background tasks and subagents ---------------------------------

    def _subagents_dir(self):
        return subagents_dir(find_transcript(self.session_id, self.app.projects_root))

    def open_task(self, task_id: str) -> None:
        task = self.task_panel.tasks.get(task_id)
        if not task:
            return
        live = lambda: self.agent is not None and self.running  # noqa: E731

        def status():
            badge = "Agent" if task.is_agent else "Shell"
            if task.is_agent and task.subagent_type:
                badge += f" · {task.subagent_type}"
            return task.running and live(), f"{badge} · {task.status_line() or task.status or ''}"

        def stop():
            if live():
                self.agent.request("stop_task", {"task_id": task_id})

        if task.is_agent:
            folder = self._subagents_dir()
            path = folder / f"agent-{task_id}.jsonl" if folder else None

            def send(text, done):
                if not live():
                    done(False, "Claude Code is not running.")
                    return
                self.agent.request("send_task_message", {"task_id": task_id, "message": text},
                                   lambda _r: done(True), lambda error: done(False, error))

            viewer = TaskViewer(task.label, "agent", self.cwd, agent_file=path, status=status, stop=stop,
                                send=send if task.accepts_messages else None)
        else:
            def shell_file():
                if task.output_file and os.path.isfile(task.output_file):
                    return Path(task.output_file)
                return find_shell_output(self.app.environment.env, self.session_id, task_id)

            def output(show):
                if live():
                    self.agent.request("get_task_output", {"task_id": task_id}, show, lambda _e: show(None))
                else:
                    show(None)

            viewer = TaskViewer(task.label, "shell", self.cwd, shell_file=shell_file, live_output=output,
                                status=status, stop=stop)
        viewer.present(self.get_root())

    def _open_subagent_card(self, card) -> None:
        """An Agent tool card: live tasks open with their controls, saved ones read-only."""
        task = self.task_panel.by_tool_use(card.tool_id)
        if task:
            self.open_task(task.task_id)
            return
        folder = self._subagents_dir()
        path = find_agent_file(folder, agent_id=agent_id_from_result(card.result_text)) \
            or find_agent_file(folder, tool_use_id=card.tool_id)
        title = str(card.data.get("description") or "Subagent")
        kind = str(card.data.get("subagent_type") or "")
        TaskViewer(title, "agent", self.cwd, agent_file=path,
                   status=lambda: (False, f"Agent · {kind}" if kind else "Agent")).present(self.get_root())

    @property
    def running_tasks(self) -> int:
        return self.task_panel.running_count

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
            elif isinstance(block, dict) and block.get("type") == "text" and block.get("text", "").strip():
                card.subagent_text(block["text"])  # forwarded with --forward-subagent-text

    def _on_result(self, message: dict) -> None:
        self._set_busy(False)
        seconds = (message.get("duration_ms") or 0) / 1000
        if message.get("is_error") or message.get("subtype", "success") != "success":
            errors = message.get("errors") or []
            detail = result_text(message.get("result")) or "\n".join(str(e) for e in errors)
            self._append(Notice("The turn ended with an error.", "error", detail or None))
        elif seconds:
            reply = "\n\n".join(block.text.strip() for block in self._turn_texts if block.text.strip())
            self._append(TurnFooter(f"{seconds:.0f}s" if seconds >= 1 else "<1s", reply))
        last_reply = next((b.text for b in reversed(self._turn_texts) if b.text.strip()), "")
        self._turn_texts = []
        for card in self._tools.values():
            if not card.done:
                card.status.set_visible_child_name("cancelled")
                card.done = True
        self._refresh_meters()
        failed = message.get("is_error") or message.get("subtype", "success") != "success"
        summary = " ".join(last_reply.split())[:140]
        self.emit("finished-turn", "error" if failed else "done", summary)
        self.emit("changed")
        if not self._limit_offered and LIMIT_TEXT.match(result_text(message.get("result")) or last_reply or ""):
            self._limit_reached(None, "usage limit")
        if self._switch_when_idle:
            target, self._switch_when_idle = self._switch_when_idle, None
            self.switch_account(*target)

    # ---- usage limits ---------------------------------------------------

    LIMIT_NAMES = {"five_hour": "5-hour limit", "seven_day": "weekly limit", "seven_day_opus": "weekly Opus limit",
                   "seven_day_sonnet": "weekly Sonnet limit"}

    def _on_rate_limit(self, info) -> None:
        """One notice per limit episode, updated in place: the CLI repeats this event on every retry."""
        if not isinstance(info, dict):
            return
        status = info.get("status")
        notice = self._limit_notice
        if status in (None, "allowed"):
            self.app.limits.clear(self.account_id)
            self._limit_offered = False
            if notice is not None and notice.get_parent() is self.feed:
                self.feed.remove(notice)
            self._limit_notice = None
            return
        name = self.LIMIT_NAMES.get(info.get("rateLimitType"), "usage limit")
        resets = info.get("resetsAt")
        if status == "rejected":
            self._limit_reached(resets, name)
            return
        when = ""
        if isinstance(resets, (int, float)) and resets > 0:
            when = time.strftime(" It resets at %H:%M.", time.localtime(resets))
        warning = status == "allowed_warning"
        text = (f"You are close to your {name}.{when}" if warning else f"You reached your {name}.{when} Claude will continue when it resets.")
        if notice is not None and notice.get_parent() is self.feed:
            notice.label.set_label(text)
            if self.feed.get_last_child() is not notice:  # keep it at the end, never duplicate it
                self.feed.remove(notice)
                self.feed.append(notice)
            return
        self._limit_notice = Notice(text, "warning")
        self._append(self._limit_notice)

    def _limit_reached(self, resets_at, name: str) -> None:
        """This account is out of usage: offer, or with auto-switch take, the next account that has some."""
        settings = self.app.settings
        self.app.limits.hit(self.account_id, resets_at)
        self._limit_offered = True
        when = ""
        if isinstance(resets_at, (int, float)) and resets_at > 0:
            when = time.strftime(" It resets at %H:%M.", time.localtime(resets_at))
        account = accounts.name_of(settings, self.account_id)
        target = self.app.limits.next_after(settings, self.account_id)
        if len(accounts.all_ids(settings)) == 1:
            text = f"You reached your {name}.{when} Add another account in Preferences to continue on it."
        elif target is None:
            text = f"{account} reached its {name}.{when} Your other accounts are out of usage too."
        elif settings["auto_switch_account"]:
            text = f"{account} reached its {name}.{when} Continuing with {accounts.name_of(settings, target)}."
        else:
            text = f"{account} reached its {name}.{when}"
        notice = self._limit_notice
        if notice is None or notice.get_parent() is not self.feed:
            notice = self._limit_notice = Notice(text, "warning")
            self._append(notice)
        else:
            notice.label.set_label(text)
            if self.feed.get_last_child() is not notice:
                self.feed.remove(notice)
                self.feed.append(notice)
        if target is None:
            notice.set_actions([])
        elif settings["auto_switch_account"]:
            notice.set_actions([])
            self._request_switch(target)
        else:
            notice.set_actions([(f"Continue with {accounts.name_of(settings, target)}", lambda: self._request_switch(target))])

    def _request_switch(self, account_id: str, resume: bool = True, make_default: bool = True) -> None:
        if self._limit_notice is not None:
            self._limit_notice.set_actions([])
        if self.busy:
            # The turn is still running (or the CLI is closing it); _on_result switches afterwards.
            self._switch_when_idle = (account_id, resume, make_default)
            self._append(Divider(f"Switching to {accounts.name_of(self.app.settings, account_id)} when this turn ends"))
        else:
            self.switch_account(account_id, resume, make_default)

    def switch_account(self, account_id: str, resume: bool = True, make_default: bool = True) -> None:
        """Restart Claude Code on another account; after a limit, pick the conversation up where it stopped."""
        settings = self.app.settings
        self.account_id = account_id
        if make_default:  # an exhausted account would only fail for new chats too
            settings["active_account"] = account_id
            self.app.apply_settings()
        self._limit_offered = False
        self.refresh_accounts()
        self._append(Divider(f"Switched to {accounts.name_of(settings, account_id)}"))
        self._continue_after_start = resume
        if self.running or self.agent:
            self.restart_process()

    def refresh_accounts(self) -> None:
        settings = self.app.settings
        self.composer.set_accounts([(i, accounts.name_of(settings, i)) for i in accounts.all_ids(settings)], self.account_id)

    def _on_account_picked(self, account_id: str) -> None:
        if account_id != self.account_id:
            self._request_switch(account_id, resume=False, make_default=False)

    # ---- meters and MCP ------------------------------------------------

    def _update_cache(self) -> None:
        self.composer.set_cache(cache_minutes_left(self._cache_warm_at, time.time()))

    def _tick_cache(self) -> bool:
        if getattr(self, "_terminated", False):
            return GLib.SOURCE_REMOVE
        if self.running:
            self._update_cache()
        return GLib.SOURCE_CONTINUE

    def _model_changed(self, model: str) -> None:
        if self.agent:
            self.agent.set_model(None if model == "default" else model)
            if self._effort is None:  # each model may have its own default effort (modelSettings)
                def applied(data):
                    level = ((data or {}).get("applied") or {}).get("effort") if isinstance(data, dict) else None
                    if isinstance(level, str) and self._effort is None:
                        self._configured_effort = level
                        self.composer.set_effort(self._effort_levels, level, None)

                GLib.timeout_add(600, lambda: self.agent and self.agent.request("get_settings", {}, applied) and False)
        self._cache_warm_at = None  # each model has its own cache
        self._update_cache()

    def _refresh_meters(self) -> None:
        """Context and plan usage, straight from the CLI's own accounting."""
        if not self.agent or not self.running:
            return

        def context(data):
            if not isinstance(data, dict):
                return
            try:
                self.composer.set_context(int(data.get("totalTokens") or 0), int(data.get("maxTokens") or 0))
            except (TypeError, ValueError):
                pass

        def usage(data):
            if isinstance(data, dict):
                many = len(accounts.all_ids(self.app.settings)) > 1
                self.app.update_usage(data, accounts.name_of(self.app.settings, self.account_id) if many else "")

        self.agent.request("get_context_usage", {}, context)
        self.agent.request("get_usage", {}, usage)

    def _show_mcp(self, popover: Gtk.Popover) -> None:
        box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=6, margin_top=10, margin_bottom=10, margin_start=10, margin_end=10)
        title = Gtk.Label(label="MCP servers", xalign=0)
        title.add_css_class("heading")
        box.append(title)
        status = Gtk.Label(label="Loading", xalign=0)
        status.add_css_class("dim-label")
        box.append(status)
        popover.set_child(box)
        if not self.agent or not self.running:
            status.set_label("Claude Code is not running in this tab.")
            return

        def render(data):
            servers = data.get("mcpServers") if isinstance(data, dict) else None
            servers = [s for s in servers if isinstance(s, dict)] if isinstance(servers, list) else []
            box.remove(status)
            if not servers:
                box.append(Gtk.Label(label="No MCP servers configured.", xalign=0))
                return
            listbox = Gtk.ListBox(selection_mode=Gtk.SelectionMode.NONE)
            listbox.add_css_class("boxed-list")
            for server in servers:
                listbox.append(self._mcp_row(server, popover))
            scroller = Gtk.ScrolledWindow(child=listbox, propagate_natural_height=True, max_content_height=420, width_request=360)
            scroller.set_policy(Gtk.PolicyType.NEVER, Gtk.PolicyType.AUTOMATIC)
            box.append(scroller)
            hint = Gtk.Label(label="Servers that need sign-in are authenticated with /mcp in the terminal view.", xalign=0, wrap=True, max_width_chars=44)
            hint.add_css_class("caption")
            hint.add_css_class("dim-label")
            box.append(hint)

        self.agent.request("mcp_status", {}, render)

    def _mcp_row(self, server: dict, popover: Gtk.Popover) -> Gtk.Widget:
        name = str(server.get("name", ""))
        state = str(server.get("status", "unknown"))
        row = Adw.ActionRow()
        row.set_use_markup(False)  # before any text: names and states come from the CLI
        row.set_title(name)
        row.set_subtitle(state.replace("-", " "))
        row.set_title_lines(1)
        mark = Gtk.Box(valign=Gtk.Align.CENTER)
        mark.add_css_class("status-mark")
        mark.add_css_class({"connected": "healthy", "pending": "busy"}.get(state, "attention" if state in ("failed", "needs-auth") else "open"))
        row.add_prefix(mark)
        if state == "failed":
            retry = Gtk.Button(icon_name="view-refresh-symbolic", valign=Gtk.Align.CENTER, tooltip_text=f"Reconnect {name}")
            retry.add_css_class("flat")
            retry.connect("clicked", lambda *_: self.agent and self.agent.request("mcp_reconnect", {"serverName": name}, lambda _r: self._show_mcp(popover)))
            row.add_suffix(retry)
        switch = Gtk.Switch(active=state != "disabled", valign=Gtk.Align.CENTER, tooltip_text=f"Enable {name}")
        # Re-read the real state afterwards, so a refused toggle never leaves the switch lying.
        switch.connect("notify::active", lambda sw, _p: self.agent and self.agent.request(
            "mcp_toggle", {"serverName": name, "enabled": sw.get_active()}, lambda _r: self._show_mcp(popover)))
        row.add_suffix(switch)
        return row

    # ---- user actions ---------------------------------------------------

    def _on_submit(self, _composer, text: str, attachments) -> None:
        if _composer is not None and text.strip():
            self.composer.remember(text)
            history.record(history.history_file(self.app.projects_root), self.cwd, self.session_id, text)
        if text.startswith("/"):
            typed, _, argument = text[1:].partition(" ")
            name = commands.canonical(typed.lower())
            where = commands.route(name, self._cli_commands)
            if where == "native":
                self._run_native(name, argument.strip())
                return
            if name == "model" and not argument.strip():
                self.composer.model_drop.activate()  # the picker, like the TUI's /model
                return
            if name == "mcp" and not argument.strip():
                self.composer.mcp_button.popup()
                return
            if where == "terminal":
                self.emit("request", "terminal", text)
                return
        if not self.agent or not self.running:
            self.restart()
            if not self.agent:
                return
        self._show_empty(False)
        bubble = UserBubble(text, [a.texture for a in attachments])
        bubble.sent_uuid = str(uuid_module.uuid4())
        self._awaiting_ids.append(bubble)  # the CLI echoes the prompt back with its message id
        if self.busy:
            bubble.set_queued(self._cancel_queued)  # the CLI runs it after the current turn
        self._append(bubble)
        content = [
            {"type": "image", "source": {"type": "base64", "media_type": a.media_type, "data": base64.b64encode(a.data).decode()}}
            for a in attachments
        ]
        if text:
            content.append({"type": "text", "text": text})
        self.agent.send_prompt(content, self.session_id, bubble.sent_uuid)
        self._stick = True
        self._set_busy(True)
        self._scroll_to_end()

    # ---- native slash commands -----------------------------------------

    def _run_native(self, name: str, argument: str) -> None:
        if name == "clear":
            self.emit("request", "new-session", "")
        elif name == "terminal":
            self.emit("request", "terminal", "")
        elif name == "exit":
            self.emit("request", "close-tab", "")
        elif name == "remote-control":
            self.toggle_remote_control()
        elif name == "restart":
            self.emit("request", "restart-claude", "")
        elif name == "btw":
            self._side_question(argument)
        elif name == "reload-plugins":
            self._reload_plugins()
        elif name == "context":
            self._show_context()
        elif name == "rewind":
            self.open_rewind_picker()
        elif name == "effort":
            level = argument.lower()
            if not level:
                self.composer.effort_drop.activate()
            elif level in ("auto", "default", "reset"):
                self.set_effort(None)
            elif level in self.composer.effort_values:
                self.set_effort(level)
            else:
                self._append(Notice(f"Unknown effort level “{argument}”. Use one of: "
                                    + ", ".join(v for v in self.composer.effort_values if v) + ", or default."))

    def toggle_remote_control(self) -> None:
        if not self.agent or not self.running:
            self.feed.append(Notice("Start the session before turning on Remote Control.", "warning"))
            return
        if self.remote_url:
            self.agent.request("remote_control", {"enabled": False}, lambda _r: self._remote_changed(None))
            return
        if not getattr(self, "_remote_available", True):
            self._append(Notice("Remote Control is not available for this account. It needs a claude.ai subscription.", "warning"))
            return

        def enabled(data):
            url = data.get("session_url") if isinstance(data, dict) else None
            if isinstance(url, str) and url.startswith("https://"):
                self._remote_changed(url)
            else:
                self._append(Notice("Remote Control could not start. Check that you are signed in with a claude.ai account.", "error"))

        self.agent.request("remote_control", {"enabled": True}, enabled)

    def _remote_changed(self, url: str | None) -> None:
        self.remote_url = url
        self.composer.set_remote(url)
        if url:
            self._append(Notice(f"Remote Control is on. Open this session from claude.ai or the Claude app: {url}"))
        self.emit("changed")

    def interrupt(self) -> None:
        if self.agent and self.busy:
            self.agent.interrupt()
            self.status_label.set_label("Stopping")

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
        self.status_label.set_label("Working")
        self.status_time.set_label(f"{elapsed // 60}:{elapsed % 60:02d}" if elapsed >= 60 else f"{elapsed}s")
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
        body = request.get("request") or {}
        asked = {"AskUserQuestion": "Claude has a question for you", "ExitPlanMode": "Claude has a plan ready for review"}
        self.emit("finished-turn", "attention", asked.get(tool, f"Claude asks to use {body.get('display_name') or tool}"))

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
        # Size and content changes arrive in separate steps of one layout pass; scroll
        # once it has settled, or the bottom is computed from a stale page size.
        if self._stick and not self._pin_pending:
            self._pin_pending = True

            def pin():
                self._pin_pending = False
                if self._stick:
                    adjustment.set_value(adjustment.get_upper() - adjustment.get_page_size())
                return GLib.SOURCE_REMOVE

            GLib.idle_add(pin, priority=GLib.PRIORITY_LOW)

    def _scroll_to_end(self) -> None:
        adjustment = self.scroller.get_vadjustment()
        GLib.idle_add(lambda: adjustment.set_value(adjustment.get_upper() - adjustment.get_page_size()) or False)
