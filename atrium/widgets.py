"""Conversation building blocks: messages, tool calls and interactive prompts."""

from __future__ import annotations

import difflib
import json
import os

from gi.repository import Adw, Gdk, GdkPixbuf, GLib, GObject, Gtk, Pango

from . import markdown

RENDER_THROTTLE_MS = 70
RENDER_THROTTLE_MAX_MS = 900
PREVIEW_LINES = 18
MAX_RESULT_CHARS = 100_000
# Ignore key/button activation right after a prompt appears, so keystrokes meant
# for the composer can never approve an action the user has not seen.
PROMPT_ARM_MS = 700
EXT_LANG = {
    ".py": "python", ".js": "js", ".mjs": "js", ".cjs": "js", ".ts": "typescript", ".tsx": "tsx",
    ".jsx": "js", ".json": "json", ".sh": "sh", ".bash": "sh", ".zsh": "sh", ".yml": "yaml",
    ".yaml": "yaml", ".md": "markdown", ".rs": "rust", ".go": "go", ".c": "c", ".h": "c",
    ".cpp": "cpp", ".hpp": "cpp", ".java": "java", ".kt": "kotlin", ".rb": "ruby", ".php": "php",
    ".html": "html", ".css": "css", ".scss": "css", ".sql": "sql", ".toml": "toml", ".ini": "ini",
    ".xml": "xml", ".lua": "lua", ".ex": "elixir", ".exs": "elixir", ".conf": "ini",
}


def lang_for(path: str) -> str:
    base = os.path.basename(path or "").lower()
    if base == "dockerfile":
        return "dockerfile"
    return EXT_LANG.get(os.path.splitext(base)[1], "")


def short_path(path: str, cwd: str) -> str:
    if path and cwd and path.startswith(cwd.rstrip("/") + "/"):
        return path[len(cwd.rstrip("/")) + 1:]
    home = os.path.expanduser("~")
    return "~" + path[len(home):] if path and path.startswith(home + "/") else path or ""


def result_text(content) -> str:
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        parts = []
        for block in content:
            if isinstance(block, dict):
                if block.get("type") == "text":
                    parts.append(block.get("text", ""))
                elif block.get("type") == "image":
                    parts.append("[image]")
        return "\n".join(parts)
    return "" if content is None else str(content)


def choice_button(label: str, key: str, suggested: bool = False) -> Gtk.Button:
    """A button showing the number key that picks it, like the CLI's numbered choices."""
    button = Gtk.Button()
    box = Gtk.Box(spacing=8)
    hint = Gtk.Label(label=key)
    hint.add_css_class("key-hint")
    box.append(hint)
    box.append(Gtk.Label(label=label))
    button.set_child(box)
    button.set_tooltip_text(f"{label} ({key})")
    button.update_property([Gtk.AccessibleProperty.LABEL], [label])
    if suggested:
        button.add_css_class("suggested-action")
    return button


def keys_hint(text: str) -> Gtk.Label:
    label = Gtk.Label(label=text, xalign=0, hexpand=True, valign=Gtk.Align.CENTER)
    label.add_css_class("caption")
    label.add_css_class("dim-label")
    return label


def caption(text: str, *css: str, wrap: bool = True) -> Gtk.Label:
    label = Gtk.Label(label=text, xalign=0, wrap=wrap, wrap_mode=Pango.WrapMode.WORD_CHAR)
    label.add_css_class("caption")
    for name in css:
        label.add_css_class(name)
    return label


def spinner() -> Gtk.Widget:
    try:
        from gi.repository import Adw

        return Adw.Spinner()
    except (ImportError, AttributeError):
        widget = Gtk.Spinner()
        widget.start()
        return widget


# ---- text ---------------------------------------------------------------


class MarkdownBlock(Gtk.Box):
    """Assistant text; re-rendered at a throttled pace while it streams."""

    def __init__(self, text: str = ""):
        super().__init__(orientation=Gtk.Orientation.VERTICAL, spacing=8)
        self.add_css_class("assistant-text")
        self.text = text
        self._parts: list[tuple[str, Gtk.Widget]] = []  # (source, rendered) per top-level block
        self._streaming = False
        self._scheduled = False
        self._render()

    def append(self, delta: str) -> None:
        self.text += delta
        self._streaming = True
        self._schedule()

    def set_text(self, text: str) -> None:
        """The final text: render it as one document again, so selection spans all of it."""
        changed = text != self.text or self._streaming
        self.text = text
        self._streaming = False
        if changed:
            self._render()

    def _schedule(self) -> None:
        if not self._scheduled:
            self._scheduled = True
            # Re-rendering is O(length); back off as the text grows.
            delay = min(RENDER_THROTTLE_MAX_MS, RENDER_THROTTLE_MS + len(self.text) // 40)
            GLib.timeout_add(delay, self._render_scheduled)

    def _render_scheduled(self) -> bool:
        self._scheduled = False
        self._render()
        return GLib.SOURCE_REMOVE

    def _render(self) -> None:
        from .mdview import split_blocks

        # Streaming: one document per top-level block; finished blocks are never rebuilt.
        # Final: a single document. New widgets go in before old ones leave (no height dip).
        chunks = split_blocks(self.text) if self._streaming else [self.text]
        keep = 0
        while keep < min(len(self._parts), len(chunks) - 1) and self._parts[keep][0] == chunks[keep]:
            keep += 1
        for index in range(keep, len(chunks)):
            source = chunks[index]
            if index < len(self._parts):
                if self._parts[index][0] != source:
                    self._parts[index][1].set_markdown(source)
                    self._parts[index] = (source, self._parts[index][1])
            else:
                widget = markdown.render(source)
                super().append(widget)
                self._parts.append((source, widget))
        for _source, widget in self._parts[len(chunks):]:
            self.remove(widget)
        del self._parts[len(chunks):]


class ThinkingBlock(Gtk.Box):
    def __init__(self, text: str = ""):
        super().__init__(orientation=Gtk.Orientation.VERTICAL)
        self.add_css_class("thinking")
        self.text = text
        self.expander = Gtk.Expander(label="Thinking")
        self.expander.add_css_class("thinking-expander")
        self.label = Gtk.Label(xalign=0, wrap=True, wrap_mode=Pango.WrapMode.WORD_CHAR, selectable=True)
        self.label.add_css_class("thinking-text")
        self.label.set_text(text)
        self.expander.set_child(self.label)
        self.expander.connect("notify::expanded", lambda *_: self._sync())
        self.append(self.expander)
        self._pending = 0

    def append_text(self, delta: str) -> None:
        """Long thinking re-wraps the whole label on each update, so only a visible label is
        updated, at most every RENDER_THROTTLE_MS."""
        self.text += delta
        if self.expander.get_expanded() and not self._pending:
            self._pending = GLib.timeout_add(RENDER_THROTTLE_MS * 2, self._sync)

    def _sync(self) -> bool:
        self._pending = 0
        if self.expander.get_expanded() and self.label.get_text() != self.text:
            self.label.set_text(self.text)
        return GLib.SOURCE_REMOVE

    def finish(self, text: str | None = None) -> None:
        if text is not None:
            self.text = text
        if self._pending:
            GLib.source_remove(self._pending)
            self._pending = 0
        self.label.set_text(self.text)
        self.expander.set_label("Thought process")
        self.set_visible(bool(self.text.strip()))


class UserBubble(Gtk.Box):
    """A prompt you sent. Once the CLI names its message (uuid), Rewind and Fork appear
    beneath it on hover or keyboard focus; they take no space away when hidden."""

    def __init__(self, text: str, images: list[Gdk.Texture] | None = None):
        super().__init__(orientation=Gtk.Orientation.VERTICAL, spacing=2, halign=Gtk.Align.END)
        self.text = text
        self.uuid: str | None = None
        self.sent_uuid: str | None = None  # the id Atrium gave the prompt when sending it
        bubble = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=6)
        bubble.add_css_class("user-bubble")
        if images:
            row = Gtk.Box(spacing=6, halign=Gtk.Align.END)
            for texture in images:
                row.append(thumbnail(texture, 96))
            bubble.append(row)
        if text:
            label = Gtk.Label(label=text, xalign=0, wrap=True, wrap_mode=Pango.WrapMode.WORD_CHAR, selectable=True)
            label.set_max_width_chars(70)
            bubble.append(label)
        self.append(bubble)
        self.bubble = bubble
        self.queued = Gtk.Box(spacing=6, halign=Gtk.Align.END, visible=False)
        queued_label = Gtk.Label(label="Queued, sent when Claude finishes")
        queued_label.add_css_class("meta")
        self.cancel_button = Gtk.Button(label="Cancel and Edit")
        self.cancel_button.add_css_class("flat")
        self.cancel_button.add_css_class("caption")
        self.queued.append(queued_label)
        self.queued.append(self.cancel_button)
        self.append(self.queued)
        self._cancel_handler = 0
        self.actions = Gtk.Box(spacing=2, halign=Gtk.Align.END, visible=False, opacity=0)
        self.actions.add_css_class("message-actions")
        self.rewind_button = self._action("edit-undo-symbolic", "Rewind to here", "Rewind")
        self.fork_button = self._action("document-new-symbolic", "Fork a new chat from here", "Fork")
        self.append(self.actions)
        hover = Gtk.EventControllerMotion()
        hover.connect("enter", lambda *_: self.actions.set_opacity(1))
        hover.connect("leave", lambda *_: self._fade())
        self.add_controller(hover)
        focus = Gtk.EventControllerFocus()
        focus.connect("enter", lambda *_: self.actions.set_opacity(1))
        focus.connect("leave", lambda *_: self._fade())
        self.actions.add_controller(focus)

    def _action(self, icon: str, tooltip: str, label: str) -> Gtk.Button:
        content = Adw.ButtonContent(icon_name=icon, label=label)
        button = Gtk.Button(child=content, tooltip_text=tooltip)
        button.add_css_class("flat")
        button.add_css_class("caption")
        self.actions.append(button)
        return button

    def _fade(self) -> None:
        if not self.actions.get_focus_child():
            self.actions.set_opacity(0)

    def set_queued(self, on_cancel) -> None:
        """on_cancel(bubble) while the prompt waits in the CLI's queue; None once it runs."""
        if self._cancel_handler:
            self.cancel_button.disconnect(self._cancel_handler)
            self._cancel_handler = 0
        if on_cancel:
            self._cancel_handler = self.cancel_button.connect("clicked", lambda *_: on_cancel(self))
        self.queued.set_visible(on_cancel is not None)
        (self.bubble.add_css_class if on_cancel else self.bubble.remove_css_class)("queued")

    def set_message(self, uuid: str, on_rewind, on_fork) -> None:
        if self.uuid:
            return
        self.uuid = uuid
        self.rewind_button.connect("clicked", lambda *_: on_rewind(self))
        self.fork_button.connect("clicked", lambda *_: on_fork(self))
        self.actions.set_visible(True)


class SideAnswer(Gtk.Box):
    """A /btw answer: shown in the chat but not part of the conversation Claude sees."""

    def __init__(self, question: str):
        super().__init__(orientation=Gtk.Orientation.VERTICAL, spacing=6)
        self.add_css_class("side-answer")
        head = Gtk.Box(spacing=8)
        title = Gtk.Label(label="Side question, not added to the conversation", xalign=0, hexpand=True)
        title.add_css_class("caption-heading")
        close = Gtk.Button(icon_name="window-close-symbolic", tooltip_text="Dismiss", valign=Gtk.Align.CENTER)
        close.add_css_class("flat")
        close.add_css_class("circular")
        close.connect("clicked", lambda *_: self.get_parent() and self.get_parent().remove(self))
        head.append(title)
        head.append(close)
        self.append(head)
        asked = Gtk.Label(label=question, xalign=0, wrap=True, selectable=True)
        asked.add_css_class("meta")
        self.append(asked)
        self.answer = MarkdownBlock("")
        self.spinner = spinner()
        self.append(self.spinner)
        self.append(self.answer)

    def set_answer(self, text: str) -> None:
        self.spinner.set_visible(False)
        self.answer.set_text(text)


class Notice(Gtk.Box):
    def __init__(self, text: str, kind: str = "info", detail: str | None = None):
        super().__init__(orientation=Gtk.Orientation.VERTICAL, spacing=4)
        self.add_css_class("notice")
        self.add_css_class(kind)
        row = Gtk.Box(spacing=8)
        icon = {"error": "dialog-error-symbolic", "warning": "dialog-warning-symbolic"}.get(kind, "dialog-information-symbolic")
        row.append(Gtk.Image.new_from_icon_name(icon))
        self.label = Gtk.Label(label=text, xalign=0, wrap=True, hexpand=True, selectable=True)
        row.append(self.label)
        self.append(row)
        if detail:
            expander = Gtk.Expander(label="Details")
            expander.set_child(markdown.code_block(detail, "", max_lines=PREVIEW_LINES))
            self.append(expander)
        self.actions = Gtk.Box(spacing=8, halign=Gtk.Align.START, visible=False)
        self.append(self.actions)

    def set_actions(self, actions: list[tuple[str, object]]) -> None:
        """Buttons under the text, e.g. [("Continue with Work", callback)]; the first is suggested."""
        while (child := self.actions.get_first_child()):
            self.actions.remove(child)
        for index, (label, callback) in enumerate(actions):
            button = Gtk.Button(label=label)
            if index == 0:
                button.add_css_class("suggested-action")
            button.connect("clicked", lambda _b, cb=callback: cb())
            self.actions.append(button)
        self.actions.set_visible(bool(actions))


class Divider(Gtk.Box):
    def __init__(self, text: str):
        super().__init__(spacing=10, margin_top=6, margin_bottom=6)
        self.add_css_class("divider")
        for widget in (Gtk.Separator(hexpand=True, valign=Gtk.Align.CENTER), caption(text, "dim-label"), Gtk.Separator(hexpand=True, valign=Gtk.Align.CENTER)):
            self.append(widget)


class TurnFooter(Gtk.Box):
    def __init__(self, text: str, reply: str = ""):
        super().__init__(spacing=6)
        self.add_css_class("turn-footer")
        if reply:
            copy = markdown.icon_button("edit-copy-symbolic", "Copy reply as Markdown")

            def do_copy(button):
                button.get_clipboard().set(reply)
                button.set_icon_name("object-select-symbolic")
                GLib.timeout_add(1200, lambda: button.set_icon_name("edit-copy-symbolic") or False)

            copy.connect("clicked", do_copy)
            self.append(copy)
        stamp = Gtk.Label(label=text, xalign=0)
        stamp.add_css_class("meta")
        self.append(stamp)


# ---- tools --------------------------------------------------------------


def describe_tool(name: str, data: dict, cwd: str) -> tuple[str, str]:
    """Return (icon name, one-line summary) for a tool call."""
    data = data or {}
    path = short_path(data.get("file_path") or data.get("notebook_path") or data.get("path") or "", cwd)
    if name == "Bash":
        text = data.get("description") or data.get("command") or ""
        return "utilities-terminal-symbolic", text.splitlines()[0] if text else ""
    if name in ("Edit", "MultiEdit", "NotebookEdit"):
        return "document-edit-symbolic", path
    if name == "Write":
        return "document-new-symbolic", path
    if name == "Read":
        return "text-x-generic-symbolic", path
    if name in ("Grep", "Glob"):
        target = f" in {path}" if path else ""
        return "system-search-symbolic", f"{data.get('pattern', '')}{target}"
    if name == "WebFetch":
        return "web-browser-symbolic", data.get("url", "")
    if name == "WebSearch":
        return "system-search-symbolic", data.get("query", "")
    if name in ("Task", "Agent"):
        return "system-users-symbolic", data.get("description") or data.get("subagent_type", "")
    if name == "TodoWrite":
        return "view-list-bullet-symbolic", "Updated the task list"
    if name == "Skill":
        return "starred-symbolic", data.get("skill") or data.get("command", "")
    if name.startswith("mcp__"):
        parts = name.split("__")
        return "network-server-symbolic", f"{parts[-1]} on {parts[1]}" if len(parts) > 2 else parts[-1]
    first = next((str(v) for v in data.values() if isinstance(v, (str, int, float))), "")
    return "applications-system-symbolic", first


def diff_text(old: str, new: str) -> str:
    lines = difflib.unified_diff((old or "").splitlines(), (new or "").splitlines(), lineterm="", n=2)
    return "\n".join(line for line in lines if not line.startswith(("---", "+++")))


def tool_input_widget(name: str, data: dict, cwd: str, for_prompt: bool = False) -> Gtk.Widget | None:
    """Tool input as shown in a card; in a permission prompt nothing is truncated or hidden sideways."""
    data = data or {}
    limit = None if for_prompt else PREVIEW_LINES
    if name == "Bash" and data.get("command"):
        return markdown.code_block(data["command"], "sh", max_lines=limit)
    if name == "Edit":
        return markdown.code_block(diff_text(data.get("old_string", ""), data.get("new_string", "")), "diff", max_lines=limit)
    if name == "MultiEdit":
        chunks = [diff_text(e.get("old_string", ""), e.get("new_string", "")) for e in data.get("edits", [])]
        return markdown.code_block("\n".join(chunks), "diff", max_lines=limit)
    if name == "Write":
        return markdown.code_block(data.get("content", ""), lang_for(data.get("file_path", "")), max_lines=limit or PREVIEW_LINES * 2)
    if name in ("Read", "Glob", "Grep", "WebSearch", "WebFetch", "Skill", "TodoWrite"):
        return None
    if name in ("Task", "Agent") and data.get("prompt"):
        expander = Gtk.Expander(label="Instructions")
        expander.set_child(markdown.render(data["prompt"]))
        return expander
    if name == "ExitPlanMode" and data.get("plan"):
        return markdown.render(data["plan"])
    if not data:
        return None
    return markdown.code_block(json.dumps(data, indent=2, ensure_ascii=False), "json", max_lines=limit)


class ToolCard(Gtk.Box):
    def __init__(self, tool_id: str, name: str, data: dict, cwd: str):
        super().__init__(orientation=Gtk.Orientation.VERTICAL)
        self.add_css_class("tool-card")
        self.tool_id = tool_id
        self.name = name
        self.cwd = cwd
        self.data = data or {}
        self.done = False
        self.subagent_steps = 0

        self.header = Gtk.Button()
        self.header.add_css_class("flat")
        self.header.add_css_class("tool-header")
        row = Gtk.Box(spacing=8)
        self.status = Gtk.Stack(hhomogeneous=True, vhomogeneous=True)
        self.status.add_named(spinner(), "running")
        ok = Gtk.Image.new_from_icon_name("object-select-symbolic")
        ok.add_css_class("success")
        self.status.add_named(ok, "ok")
        err = Gtk.Image.new_from_icon_name("dialog-error-symbolic")
        err.add_css_class("error")
        self.status.add_named(err, "error")
        stopped = Gtk.Image.new_from_icon_name("media-playback-stop-symbolic")
        stopped.add_css_class("dim-label")
        stopped.set_tooltip_text("Not completed")
        self.status.add_named(stopped, "cancelled")
        self.status.set_size_request(16, 16)
        self.icon = Gtk.Image.new_from_icon_name("applications-system-symbolic")
        self.icon.add_css_class("dim-label")
        self.title = Gtk.Label(xalign=0)
        self.title.add_css_class("tool-name")
        self.summary = Gtk.Label(xalign=0, hexpand=True, ellipsize=Pango.EllipsizeMode.MIDDLE)
        self.summary.add_css_class("tool-summary")
        self.summary.add_css_class("monospace")
        self.chevron = Gtk.Image.new_from_icon_name("pan-end-symbolic")
        self.chevron.add_css_class("dim-label")
        for widget in (self.status, self.icon, self.title, self.summary, self.chevron):
            row.append(widget)
        self.header.set_child(row)
        self.header.connect("clicked", lambda *_: self.toggle())
        self.header.set_hexpand(True)
        # Like Ctrl+B in the CLI: move a running shell or subagent to the background.
        self.background_button = Gtk.Button(icon_name="go-bottom-symbolic", tooltip_text="Run in background", visible=False, valign=Gtk.Align.CENTER)
        self.background_button.add_css_class("flat")
        self.background_button.update_property([Gtk.AccessibleProperty.LABEL], ["Run in background"])
        self.conversation_button = Gtk.Button(icon_name="view-reveal-symbolic", tooltip_text="Open the agent's conversation",
                                              visible=False, valign=Gtk.Align.CENTER)
        self.conversation_button.add_css_class("flat")
        self.conversation_button.update_property([Gtk.AccessibleProperty.LABEL], ["Open the agent's conversation"])
        self.result_text = ""
        line = Gtk.Box()
        line.append(self.header)
        line.append(self.conversation_button)
        line.append(self.background_button)
        self.append(line)

        self.body = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=8)
        self.body.add_css_class("tool-body")
        self.revealer = Gtk.Revealer(child=self.body, transition_type=Gtk.RevealerTransitionType.SLIDE_DOWN)
        self.append(self.revealer)
        self.input_slot = Gtk.Box(orientation=Gtk.Orientation.VERTICAL)
        self.output_slot = Gtk.Box(orientation=Gtk.Orientation.VERTICAL)
        self.body.append(self.input_slot)
        self.body.append(self.output_slot)
        self.set_input(self.data)

    def set_input(self, data: dict) -> None:
        self.data = data or {}
        icon, summary = describe_tool(self.name, self.data, self.cwd)
        prose = self.name == "Bash" and bool(self.data.get("description"))
        (self.summary.remove_css_class if prose else self.summary.add_css_class)("monospace")
        self.icon.set_from_icon_name(icon)
        self.title.set_label(self.name.split("__")[-1] if self.name.startswith("mcp__") else self.name)
        self.summary.set_label(summary)
        self.summary.set_tooltip_text(summary)
        child = self.input_slot.get_first_child()
        if child:
            self.input_slot.remove(child)
        widget = tool_input_widget(self.name, self.data, self.cwd)
        if widget:
            self.input_slot.append(widget)

    def offer_background(self, callback) -> None:
        if self.done:
            return
        self.background_button.connect("clicked", lambda *_: (callback(self.tool_id), self.background_button.set_visible(False)))
        self.background_button.set_visible(True)

    def offer_conversation(self, callback) -> None:
        """Subagent cards open the agent's own conversation (taskview.TaskViewer)."""
        if self.conversation_button.get_visible():
            return
        self.conversation_button.connect("clicked", lambda *_: callback(self))
        self.conversation_button.set_visible(True)

    def set_result(self, content, is_error: bool) -> None:
        self.done = True
        self.background_button.set_visible(False)
        self.status.set_visible_child_name("error" if is_error else "ok")
        text = result_text(content).strip()
        self.result_text = text
        if len(text) > MAX_RESULT_CHARS:
            text = text[:MAX_RESULT_CHARS] + f"\n[{len(text) - MAX_RESULT_CHARS:,} more characters not shown]"
        child = self.output_slot.get_first_child()
        if child:
            self.output_slot.remove(child)
        quiet = self.name in ("Edit", "MultiEdit", "Write", "TodoWrite") and not is_error
        if text and not quiet:
            lang = lang_for(self.data.get("file_path", "")) if self.name == "Read" else ""
            if self.name in ("Task", "Agent"):
                self.output_slot.append(markdown.render(text))
            else:
                self.output_slot.append(markdown.code_block(text, lang, max_lines=PREVIEW_LINES))
        self.header.update_property([Gtk.AccessibleProperty.LABEL], [f"{self.name} {self.summary.get_label()}"])
        if is_error:
            self.add_css_class("failed")

    def subagent_progress(self, description: str, tool_uses: int | None = None) -> None:
        self.subagent_steps = tool_uses if tool_uses is not None else self.subagent_steps + 1
        steps = "1 step" if self.subagent_steps == 1 else f"{self.subagent_steps} steps"
        self.summary.set_label(f"{self.data.get('description', '')}, {steps}, now {description}")

    def subagent_text(self, text: str) -> None:
        """The latest thing a running subagent said, in its card's summary line."""
        line = " ".join(text.split())
        line = line if len(line) <= 160 else line[:159] + "…"
        self.summary.set_label(f"{self.data.get('description', '')}: “{line}”")
        self.summary.set_tooltip_text(text[:2000])

    def toggle(self) -> None:
        open_ = not self.revealer.get_reveal_child()
        self.revealer.set_reveal_child(open_)
        self.chevron.set_from_icon_name("pan-down-symbolic" if open_ else "pan-end-symbolic")


class TodoPanel(Gtk.Box):
    STATUS_ICON = {"completed": "object-select-symbolic", "in_progress": "media-playback-start-symbolic", "pending": "radio-symbolic"}

    def __init__(self):
        super().__init__(orientation=Gtk.Orientation.VERTICAL, spacing=2)
        self.add_css_class("todo-panel")
        self.expander = Gtk.Expander(expanded=True)
        self.list = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=2)
        self.expander.set_child(self.list)
        self.append(self.expander)
        self.set_visible(False)

    def update(self, todos: list[dict]) -> None:
        while child := self.list.get_first_child():
            self.list.remove(child)
        done = sum(1 for t in todos if t.get("status") == "completed")
        self.expander.set_label(f"Tasks  {done}/{len(todos)}")
        for todo in todos:
            status = todo.get("status", "pending")
            row = Gtk.Box(spacing=8)
            icon = Gtk.Image.new_from_icon_name(self.STATUS_ICON.get(status, "radio-symbolic"))
            text = todo.get("activeForm") if status == "in_progress" else todo.get("content")
            label = Gtk.Label(label=text or "", xalign=0, wrap=True, hexpand=True)
            if status == "completed":
                label.add_css_class("dim-label")
                label.set_attributes(_strike())
            elif status == "in_progress":
                label.add_css_class("heading")
            row.append(icon)
            row.append(label)
            self.list.append(row)
        self.set_visible(bool(todos) and done < len(todos))


def _strike() -> Pango.AttrList:
    attrs = Pango.AttrList()
    attrs.insert(Pango.attr_strikethrough_new(True))
    return attrs


# ---- prompts ------------------------------------------------------------


class PermissionPrompt(Gtk.Box):
    """Inline approval card for a can_use_tool request."""

    __gsignals__ = {"decided": (GObject.SignalFlags.RUN_FIRST, None, (str, object))}

    def __init__(self, request: dict, cwd: str):
        super().__init__(orientation=Gtk.Orientation.VERTICAL, spacing=10)
        self.add_css_class("prompt-card")
        self.request_id = request["request_id"]
        body = request["request"]
        self.tool = body.get("tool_name", "")
        self.input = body.get("input") or {}
        self.suggestions = body.get("permission_suggestions") or []

        _, summary = describe_tool(self.tool, self.input, cwd)
        verb = {
            "Bash": "Run this command?",
            "Edit": f"Edit {summary}?",
            "MultiEdit": f"Edit {summary}?",
            "Write": f"Create {summary}?",
            "WebFetch": f"Fetch {summary}?",
        }.get(self.tool, f"Allow {self.tool}?")
        title = Gtk.Label(label=verb, xalign=0, wrap=True, ellipsize=Pango.EllipsizeMode.NONE)
        title.add_css_class("heading")
        self.append(title)
        reason = body.get("description") or body.get("decision_reason")
        if isinstance(reason, str) and reason and reason != summary:
            self.append(caption(reason, "dim-label"))
        detail = tool_input_widget(self.tool, self.input, cwd, for_prompt=True)
        if detail:
            self.append(detail)
        elif summary:
            target = Gtk.Label(label=summary, xalign=0, wrap=True, wrap_mode=Pango.WrapMode.CHAR, selectable=True)
            target.add_css_class("monospace")
            target.add_css_class("prompt-target")
            self.append(target)
        if self.tool == "WebFetch" and self.input.get("prompt"):
            self.append(caption(self.input["prompt"], "dim-label"))

        self.feedback = Gtk.Entry(placeholder_text="Or tell Claude what to do instead, then press Enter")
        self.feedback.connect("activate", lambda *_: self._deny())
        self.append(self.feedback)

        buttons = Gtk.Box(spacing=8)
        buttons.append(keys_hint("Enter allows, Esc denies"))
        deny = choice_button("Deny", "3")
        deny.connect("clicked", lambda *_: self._deny())
        buttons.append(deny)
        self.always_button = None
        always = self._always_option()
        if always:
            label, suggestion = always
            self.always_button = choice_button(label, "2")
            self.always_button.connect("clicked", lambda *_: self.emit("decided", "allow", {"input": self.input, "permissions": [suggestion]}))
            buttons.append(self.always_button)
        self.allow_button = choice_button("Allow", "1", suggested=True)
        self.allow_button.connect("clicked", lambda *_: self.emit("decided", "allow", {"input": self.input}))
        buttons.append(self.allow_button)
        self.append(buttons)

        keys = Gtk.EventControllerKey()
        keys.connect("key-pressed", self._on_key)
        self.add_controller(keys)

    def _always_option(self) -> tuple[str, dict] | None:
        """The first suggestion we can describe exactly; only that one is ever sent."""
        for suggestion in self.suggestions:
            kind = suggestion.get("type")
            where = "this session" if suggestion.get("destination") == "session" else "always"
            if kind == "setMode" and suggestion.get("mode") == "acceptEdits":
                return "Allow all edits this session", suggestion
            if kind == "addRules":
                rules = suggestion.get("rules") or []
                if len(rules) == 1:
                    content = rules[0].get("ruleContent")
                    tool = rules[0].get("toolName") or self.tool
                    return (f"Allow {tool}({content}) {where}" if content else f"Allow {tool} {where}"), suggestion
            if kind == "addDirectories":
                dirs = suggestion.get("directories") or []
                if len(dirs) == 1:
                    return f"Allow access to {dirs[0]} {where}", suggestion
        return None

    def _deny(self) -> None:
        text = self.feedback.get_text().strip()
        self.emit("decided", "deny", {"message": text or "The user denied this action.", "interrupt": not text})

    def _on_key(self, _controller, keyval, _code, state) -> bool:
        if keyval == Gdk.KEY_Escape:
            self._deny()
            return True
        if self.feedback.has_focus() or state & (Gdk.ModifierType.CONTROL_MASK | Gdk.ModifierType.ALT_MASK):
            return False
        if keyval in (Gdk.KEY_1, Gdk.KEY_KP_1):
            self.allow_button.emit("clicked")
            return True
        if keyval in (Gdk.KEY_2, Gdk.KEY_KP_2) and self.always_button:
            self.always_button.emit("clicked")
            return True
        if keyval in (Gdk.KEY_3, Gdk.KEY_KP_3):
            self.feedback.grab_focus()  # type what Claude should do instead, Enter sends it
            return True
        return False

    def focus(self) -> None:
        focus_safely(self, self.allow_button)


class QuestionPrompt(Gtk.Box):
    """Renders AskUserQuestion and returns the answers in updatedInput."""

    __gsignals__ = {"decided": (GObject.SignalFlags.RUN_FIRST, None, (str, object))}

    def __init__(self, request: dict):
        super().__init__(orientation=Gtk.Orientation.VERTICAL, spacing=14)
        self.add_css_class("prompt-card")
        self.request_id = request["request_id"]
        self.input = request["request"].get("input") or {}
        self.groups: list[tuple[dict, list[Gtk.CheckButton], Gtk.Entry]] = []

        for question in self.input.get("questions", []):
            box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=6)
            if question.get("header"):
                box.append(caption(question["header"].upper(), "dim-label"))
            title = Gtk.Label(label=question.get("question", ""), xalign=0, wrap=True)
            title.add_css_class("heading")
            box.append(title)
            checks: list[Gtk.CheckButton] = []
            leader = None
            for option in question.get("options", []):
                check = Gtk.CheckButton()
                content = Gtk.Box(orientation=Gtk.Orientation.VERTICAL)
                content.append(Gtk.Label(label=option.get("label", ""), xalign=0, wrap=True))
                if option.get("description"):
                    content.append(caption(option["description"], "dim-label"))
                check.set_child(content)
                check.option_label = option.get("label", "")
                if not question.get("multiSelect"):
                    if leader:
                        check.set_group(leader)
                    else:
                        leader = check
                checks.append(check)
                box.append(check)
            for check in checks:
                check.connect("toggled", lambda *_: self._validate())
            other = Gtk.Entry(placeholder_text="Another answer")
            other.connect("changed", lambda *_: self._validate())
            other.connect("activate", lambda *_: self._submit() if self.submit.get_sensitive() else None)
            box.append(other)
            self.groups.append((question, checks, other))
            self.append(box)

        for _question, checks, _other in self.groups:
            for check in checks:
                check.connect("activate", lambda c: GLib.idle_add(self._advance, c))
        buttons = Gtk.Box(spacing=8)
        buttons.append(keys_hint("Arrows move, Enter picks, Esc skips"))
        skip = Gtk.Button(label="Skip")
        skip.connect("clicked", lambda *_: self.emit("decided", "deny", {"message": "The user skipped the question.", "interrupt": False}))
        self.submit = Gtk.Button(label="Submit", sensitive=False, tooltip_text="Submit (Ctrl+Enter)")
        self.submit.add_css_class("suggested-action")
        self.submit.connect("clicked", lambda *_: self._submit())
        buttons.append(skip)
        buttons.append(self.submit)
        self.append(buttons)
        keys = Gtk.EventControllerKey()
        keys.connect("key-pressed", self._on_key)
        self.add_controller(keys)

    def _answered(self) -> bool:
        return all(any(c.get_active() for c in checks) or other.get_text().strip() for _q, checks, other in self.groups)

    def _validate(self) -> None:
        self.submit.set_sensitive(self._answered())

    def _on_key(self, _controller, keyval, _code, state) -> bool:
        if keyval == Gdk.KEY_Escape:
            self.emit("decided", "deny", {"message": "The user skipped the question.", "interrupt": False})
            return True
        if keyval in (Gdk.KEY_Return, Gdk.KEY_KP_Enter) and state & Gdk.ModifierType.CONTROL_MASK and self._answered():
            self._submit()
            return True
        focused = self.get_root().get_focus() if self.get_root() else None
        if isinstance(focused, Gtk.Entry):
            return False
        number = Gdk.keyval_to_unicode(keyval)
        if chr(number).isdigit() if number else False:
            group = self._group_of(focused) or next((g for g in self.groups if not self._group_answered(g)), self.groups[0] if self.groups else None)
            index = int(chr(number)) - 1
            if group and 0 <= index < len(group[1]):
                group[1][index].grab_focus()
                group[1][index].activate()
                return True
        return False

    def _group_of(self, widget):
        while widget is not None:
            for group in self.groups:
                if widget in group[1]:
                    return group
            widget = widget.get_parent()
        return None

    @staticmethod
    def _group_answered(group) -> bool:
        _question, checks, other = group
        return any(c.get_active() for c in checks) or bool(other.get_text().strip())

    def _advance(self, check) -> bool:
        """After picking an option: next unanswered question, or submit when all are answered."""
        group = self._group_of(check)
        if group and group[0].get("multiSelect"):
            return GLib.SOURCE_REMOVE  # several picks allowed; Ctrl+Enter or Submit finishes
        if self._answered():
            self._submit()
            return GLib.SOURCE_REMOVE
        nxt = next((g for g in self.groups if not self._group_answered(g)), None)
        if nxt and nxt[1]:
            nxt[1][0].grab_focus()
        return GLib.SOURCE_REMOVE

    def _submit(self) -> None:
        answers = {}
        for question, checks, other in self.groups:
            chosen = [c.option_label for c in checks if c.get_active()]
            if other.get_text().strip():
                chosen.append(other.get_text().strip())
            if chosen:
                answers[question.get("question", "")] = ", ".join(chosen)
        self.emit("decided", "allow", {"input": {**self.input, "answers": answers}})

    def focus(self) -> None:
        first = self.groups[0][1][0] if self.groups and self.groups[0][1] else self.submit
        focus_safely(self, first)


class PlanPrompt(Gtk.Box):
    __gsignals__ = {"decided": (GObject.SignalFlags.RUN_FIRST, None, (str, object))}

    def __init__(self, request: dict):
        super().__init__(orientation=Gtk.Orientation.VERTICAL, spacing=10)
        self.add_css_class("prompt-card")
        self.request_id = request["request_id"]
        body = request["request"]
        self.input = body.get("input") or {}
        suggestions = body.get("permission_suggestions") or []
        title = Gtk.Label(label="Ready to code? Review the plan", xalign=0)
        title.add_css_class("heading")
        self.append(title)
        self.append(markdown.render(self.input.get("plan", "")))
        self.feedback = Gtk.Entry(placeholder_text="Tell Claude what to change in the plan, then press Enter")
        self.feedback.connect("activate", lambda *_: self._keep())
        self.append(self.feedback)
        buttons = Gtk.Box(spacing=8)
        buttons.append(keys_hint("Enter approves, Esc keeps planning"))
        keys = Gtk.EventControllerKey()
        keys.connect("key-pressed", self._on_key)
        self.add_controller(keys)
        keep = choice_button("Keep Planning", "3")
        keep.connect("clicked", lambda *_: self._keep())
        buttons.append(keep)
        self.auto = None
        accept_edits = [s for s in suggestions if s.get("type") == "setMode" and s.get("mode") == "acceptEdits"]
        if accept_edits:
            self.auto = choice_button("Approve, Auto-Accept Edits", "2")
            self.auto.connect("clicked", lambda *_: self.emit("decided", "allow", {"input": self.input, "permissions": accept_edits}))
            buttons.append(self.auto)
        self.approve = choice_button("Approve", "1", suggested=True)
        default_mode = [{"type": "setMode", "mode": "default", "destination": "session"}]
        self.approve.connect("clicked", lambda *_: self.emit("decided", "allow", {"input": self.input, "permissions": default_mode}))
        buttons.append(self.approve)
        self.append(buttons)

    def _keep(self) -> None:
        text = self.feedback.get_text().strip() or "The user wants to keep planning."
        self.emit("decided", "deny", {"message": text, "interrupt": False})

    def _on_key(self, _controller, keyval, _code, state) -> bool:
        if keyval == Gdk.KEY_Escape:
            self._keep()
            return True
        if self.feedback.has_focus() or state & (Gdk.ModifierType.CONTROL_MASK | Gdk.ModifierType.ALT_MASK):
            return False
        if keyval in (Gdk.KEY_1, Gdk.KEY_KP_1):
            self.approve.emit("clicked")
            return True
        if keyval in (Gdk.KEY_2, Gdk.KEY_KP_2) and self.auto:
            self.auto.emit("clicked")
            return True
        if keyval in (Gdk.KEY_3, Gdk.KEY_KP_3):
            self.feedback.grab_focus()
            return True
        return False

    def focus(self) -> None:
        focus_safely(self, self.approve)


def thumbnail(texture: Gdk.Texture, side: int) -> Gtk.Widget:
    """A fixed-size square preview. Gtk.Picture always requests its paintable's own
    size, so the image is centre-cropped and scaled to exactly side x side first."""
    loader = GdkPixbuf.PixbufLoader.new_with_type("png")
    loader.write(texture.save_to_png_bytes().get_data())
    loader.close()
    pixbuf = loader.get_pixbuf()
    edge = min(pixbuf.get_width(), pixbuf.get_height())
    square = pixbuf.new_subpixbuf((pixbuf.get_width() - edge) // 2, (pixbuf.get_height() - edge) // 2, edge, edge)
    small = square.scale_simple(side, side, GdkPixbuf.InterpType.BILINEAR)
    ok, data = small.save_to_bufferv("png", [], [])
    picture = Gtk.Picture.new_for_paintable(Gdk.Texture.new_from_bytes(GLib.Bytes.new(bytes(data))) if ok else texture)
    picture.set_can_shrink(True)
    picture.set_size_request(side, side)
    picture.set_halign(Gtk.Align.START)
    picture.set_valign(Gtk.Align.START)
    picture.add_css_class("thumb")
    picture.set_overflow(Gtk.Overflow.HIDDEN)
    return picture


def focus_safely(card: Gtk.Widget, default: Gtk.Widget | None = None) -> None:
    """Hold focus on the inert card while it arms, then move it to the default choice,
    so Enter accepts like the CLI but a keystroke meant for the composer never can."""
    card.set_focusable(True)
    card.grab_focus()
    card.set_sensitive(False)

    def arm():
        card.set_sensitive(True)
        (default or card).grab_focus()
        return GLib.SOURCE_REMOVE

    GLib.timeout_add(PROMPT_ARM_MS, arm)


def texture_from_png(data: bytes) -> Gdk.Texture | None:
    try:
        return Gdk.Texture.new_from_bytes(GLib.Bytes.new(data))
    except GLib.Error:
        return None
