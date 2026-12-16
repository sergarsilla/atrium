"""A window onto one background task: a subagent's own conversation or a shell's output.

Subagents write their conversation to <session>/subagents/agent-<id>.jsonl beside
the session transcript, and shells write to a .output file in Claude Code's temp
folder. Both are read straight from disk, so they work for finished tasks, after
a restart and for saved sessions, where the CLI's get_task_output cannot help
(it only knows the live shells of the running process).
"""

from __future__ import annotations

import json
import os
import re
from pathlib import Path

from gi.repository import Adw, GLib, Gtk

from .widgets import MarkdownBlock, Notice, ToolCard, UserBubble

REFRESH_MS = 1000
SHELL_TAIL_BYTES = 512 * 1024
AGENT_ID = re.compile(r"agentId:\s*([A-Za-z0-9_-]+)")
NOISE = ("<system-reminder", "<command-", "<local-command", "<task-notification", "Caveat:")


# ---- locating files --------------------------------------------------------

def subagents_dir(transcript: Path | None) -> Path | None:
    return transcript.with_suffix("") / "subagents" if transcript else None


def agent_id_from_result(text: str) -> str | None:
    match = AGENT_ID.search(text or "")
    return match.group(1) if match else None


def find_agent_file(folder: Path | None, agent_id: str | None = None, tool_use_id: str | None = None) -> Path | None:
    if not folder or not folder.is_dir():
        return None
    if agent_id and re.fullmatch(r"[A-Za-z0-9_-]+", agent_id):
        path = folder / f"agent-{agent_id}.jsonl"
        return path if path.is_file() else None
    if tool_use_id:
        for meta in folder.glob("agent-*.meta.json"):
            try:
                data = json.loads(meta.read_text())
            except (OSError, ValueError):
                continue
            if isinstance(data, dict) and data.get("toolUseId") == tool_use_id:
                path = meta.with_name(meta.name.removesuffix(".meta.json") + ".jsonl")
                return path if path.is_file() else None
    return None


def temp_roots(env: dict[str, str]) -> list[Path]:
    roots = []
    for base in (env.get("CLAUDE_CODE_TMPDIR"), env.get("TMPDIR"), "/tmp"):
        if base:
            path = Path(base) / f"claude-{os.getuid()}"
            if path not in roots:
                roots.append(path)
    return roots


def find_shell_output(env: dict[str, str], session_id: str, task_id: str) -> Path | None:
    if not re.fullmatch(r"[A-Za-z0-9_-]+", task_id or ""):
        return None
    for root in temp_roots(env):
        for path in root.glob(f"*/{session_id}/tasks/{task_id}.output"):
            if path.is_file():
                return path
    return None


def read_tail(path: Path, limit: int = SHELL_TAIL_BYTES) -> str | None:
    try:
        with path.open("rb") as handle:
            handle.seek(0, os.SEEK_END)
            size = handle.tell()
            handle.seek(max(0, size - limit))
            data = handle.read()
    except OSError:
        return None
    text = data.decode(errors="replace")
    if size > limit:
        text = f"[{size - limit:,} earlier bytes not shown]\n" + text.split("\n", 1)[-1]
    return text


class JsonlTail:
    """Reads only the records appended since the last call."""

    def __init__(self, path: Path):
        self.path = path
        self.offset = 0
        self.partial = b""

    def read(self) -> list[dict]:
        try:
            with self.path.open("rb") as handle:
                handle.seek(self.offset)
                data = handle.read()
                self.offset = handle.tell()
        except OSError:
            return []
        data = self.partial + data
        lines = data.split(b"\n")
        self.partial = lines.pop()
        records = []
        for line in lines:
            try:
                record = json.loads(line)
            except ValueError:
                continue
            if isinstance(record, dict) and record.get("type") in ("user", "assistant") and not record.get("isMeta"):
                records.append(record)
        return records


def user_text(content) -> str | None:
    if isinstance(content, list):
        if any(isinstance(b, dict) and b.get("type") == "tool_result" for b in content):
            return None
        content = "\n".join(b.get("text", "") for b in content if isinstance(b, dict) and b.get("type") == "text")
    if not isinstance(content, str):
        return None
    text = content.strip()
    return text if text and not text.startswith(NOISE) else None


# ---- the dialog ------------------------------------------------------------

class TaskViewer(Adw.Dialog):
    """`source` supplies live state: status() -> (running, label), output(callback),
    stop(), send(text) -> bool; any of them may be None for a finished or saved task."""

    def __init__(self, title: str, kind: str, cwd: str, *, agent_file: Path | None = None,
                 shell_file=None, live_output=None, status=None, stop=None, send=None):
        super().__init__(title=title, content_width=820, content_height=680)
        self.kind = kind
        self.cwd = cwd
        self.agent_file = agent_file
        self.shell_file = shell_file  # a callable returning a Path, the file may appear later
        self.live_output = live_output
        self.status_fn = status
        self.stop_fn = stop
        self.send_fn = send
        self._tail = JsonlTail(agent_file) if agent_file else None
        self._tools: dict[str, ToolCard] = {}
        self._timer = 0
        self._stick = True

        header = Adw.HeaderBar()
        self.window_title = Adw.WindowTitle(title=title)
        header.set_title_widget(self.window_title)
        self.stop_button = Gtk.Button(label="Stop", visible=False)
        self.stop_button.add_css_class("destructive-action")
        self.stop_button.connect("clicked", self._on_stop)
        header.pack_end(self.stop_button)

        toolbar = Adw.ToolbarView()
        toolbar.add_top_bar(header)
        self.scroller = Gtk.ScrolledWindow(vexpand=True, hscrollbar_policy=Gtk.PolicyType.NEVER)
        adjustment = self.scroller.get_vadjustment()
        adjustment.connect("value-changed", self._on_scrolled)
        adjustment.connect("notify::upper", lambda *_: self._stick and self._to_end())
        if kind == "agent":
            self.feed = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=16)
            self.feed.add_css_class("feed")
            self.scroller.set_child(Adw.Clamp(maximum_size=780, child=self.feed))
        else:
            self.text = Gtk.TextView(editable=False, cursor_visible=True, monospace=True,
                                     wrap_mode=Gtk.WrapMode.WORD_CHAR, top_margin=12, bottom_margin=12,
                                     left_margin=14, right_margin=14)
            self.text.add_css_class("task-output")
            self.scroller.set_child(self.text)
        toolbar.set_content(self.scroller)

        if kind == "agent" and send:
            bar = Gtk.Box(spacing=8, margin_top=8, margin_bottom=8, margin_start=12, margin_end=12)
            self.entry = Gtk.Entry(hexpand=True, placeholder_text="Message this agent")
            self.entry.connect("activate", self._on_send)
            bar.append(self.entry)
            self.message_bar = bar
            toolbar.add_bottom_bar(bar)
        else:
            self.message_bar = None

        self.set_child(toolbar)
        self._refresh()
        self._timer = GLib.timeout_add(REFRESH_MS, self._tick)
        self.connect("closed", self._on_closed)

    # ---- refresh ---------------------------------------------------------

    def _tick(self) -> bool:
        if not self._timer:
            return GLib.SOURCE_REMOVE
        self._refresh()
        return GLib.SOURCE_CONTINUE

    def _refresh(self) -> None:
        running, label = self.status_fn() if self.status_fn else (False, "")
        self.window_title.set_subtitle(label)
        self.stop_button.set_visible(bool(running and self.stop_fn))
        if self.message_bar:
            self.message_bar.set_visible(bool(running))
        if self.kind == "agent":
            self._refresh_agent()
        else:
            self._refresh_shell(running)

    def _refresh_agent(self) -> None:
        if not self._tail:
            if not self.feed.get_first_child():
                self.feed.append(Notice("This agent's conversation was not found on disk."))
            return
        for record in self._tail.read():
            message = record.get("message") or {}
            content = message.get("content")
            if record.get("type") == "user":
                text = user_text(content)
                if text:
                    self.feed.append(UserBubble(text))
                elif isinstance(content, list):
                    for block in content:
                        if isinstance(block, dict) and block.get("type") == "tool_result":
                            card = self._tools.get(block.get("tool_use_id", ""))
                            if card:
                                card.set_result(block.get("content"), bool(block.get("is_error")))
                continue
            if isinstance(content, str):
                content = [{"type": "text", "text": content}]
            for block in content or []:
                if not isinstance(block, dict):
                    continue
                if block.get("type") == "text" and block.get("text", "").strip():
                    self.feed.append(MarkdownBlock(block["text"]))
                elif block.get("type") == "tool_use" and block.get("name") == "SubagentHandback":
                    report = (block.get("input") or {}).get("message")
                    if isinstance(report, str) and report.strip():
                        self.feed.append(MarkdownBlock(report))
                elif block.get("type") == "tool_use":
                    card = ToolCard(block.get("id", ""), block.get("name", "tool"), block.get("input") or {}, self.cwd)
                    self._tools[card.tool_id] = card
                    self.feed.append(card)

    def _refresh_shell(self, running: bool) -> None:
        def show(data):
            text = data.get("output") if isinstance(data, dict) else None
            if not isinstance(text, str):
                path = self.shell_file() if self.shell_file else None
                text = read_tail(path) if path else None
            if text is None:
                text = "The output of this command is no longer available."
            buffer = self.text.get_buffer()
            if buffer.get_text(buffer.get_start_iter(), buffer.get_end_iter(), False) != text:
                buffer.set_text(text or "(no output yet)")

        if running and self.live_output:
            self.live_output(show)
        else:
            show(None)

    # ---- scrolling -------------------------------------------------------

    def _on_scrolled(self, adjustment) -> None:
        self._stick = adjustment.get_value() + adjustment.get_page_size() >= adjustment.get_upper() - 24

    def _to_end(self) -> None:
        adjustment = self.scroller.get_vadjustment()
        GLib.idle_add(lambda: adjustment.set_value(adjustment.get_upper() - adjustment.get_page_size()) and False)

    # ---- actions ---------------------------------------------------------

    def _on_stop(self, _button) -> None:
        if self.stop_fn:
            self.stop_fn()
        self.stop_button.set_sensitive(False)

    def _on_send(self, entry) -> None:
        text = entry.get_text().strip()
        if not text or not self.send_fn:
            return
        entry.set_sensitive(False)

        def sent(ok: bool, error: str = "") -> None:
            entry.set_sensitive(True)
            if ok:
                entry.set_text("")
                self.feed.append(UserBubble(text))
                self._stick = True
            else:
                self.feed.append(Notice(error or "The agent did not accept the message.", "warning"))
            entry.grab_focus()

        self.send_fn(text, sent)

    def _on_closed(self, *_args) -> None:
        if self._timer:
            GLib.source_remove(self._timer)
            self._timer = 0

