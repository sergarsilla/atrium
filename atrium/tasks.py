"""Everything Claude runs beside the conversation: background shells, subagents, monitors.

Fed by the CLI's task events (task_started, task_progress, task_updated,
task_notification, background_tasks_changed); a row opens taskview.TaskViewer and
stopping goes through stop_task.
"""

from __future__ import annotations

import time
from dataclasses import dataclass, field

from gi.repository import GLib, GObject, Gtk, Pango

KEEP_FINISHED = 12
RUNNING = {"running", "pending", None}

ICONS = {"local_bash": "utilities-terminal-symbolic", "local_agent": "system-users-symbolic"}
KIND_LABELS = {"local_bash": "Shell", "local_agent": "Agent"}
KIND_PLURALS = {"local_agent": ("agent", "agents"), "local_bash": ("shell", "shells")}


@dataclass
class Task:
    task_id: str
    kind: str = ""
    description: str = ""
    subagent_type: str = ""
    tool_use_id: str = ""
    parent_id: str = ""
    background: bool = True
    status: str | None = "running"
    activity: str = ""
    summary: str = ""
    tokens: int = 0
    tool_uses: int = 0
    output_file: str = ""
    accepts_messages: bool = False
    started: float = field(default_factory=time.time)
    ended: float | None = None

    @property
    def running(self) -> bool:
        return self.status in RUNNING

    @property
    def is_agent(self) -> bool:
        return self.kind == "local_agent"

    @property
    def label(self) -> str:
        return self.description or KIND_LABELS.get(self.kind, "Task")

    def status_line(self) -> str:
        if self.running:
            parts = [self.activity] if self.activity else []
            if self.tool_uses:
                parts.append(f"{self.tool_uses} tool uses")
            if not self.background:
                parts.append("foreground")
        else:
            parts = [self.status or "done"] + ([self.summary] if self.summary else [])
        return ", ".join(p for p in parts if p)

    def update(self, event: dict) -> None:
        self.kind = event.get("task_type") or self.kind
        self.description = event.get("description") or self.description
        self.subagent_type = event.get("subagent_type") or self.subagent_type
        self.tool_use_id = event.get("tool_use_id") or self.tool_use_id
        self.parent_id = event.get("parent_task_id") or self.parent_id
        self.output_file = event.get("output_file") or self.output_file
        if "accepts_messages" in event:
            self.accepts_messages = bool(event["accepts_messages"])
        if "is_backgrounded" in event:
            self.background = bool(event["is_backgrounded"])
        start = event.get("start_time")
        if isinstance(start, (int, float)) and start > 0:
            self.started = start / 1000


def elapsed(task: Task) -> str:
    seconds = int((task.ended or time.time()) - task.started)
    if seconds < 60:
        return f"{seconds}s"
    if seconds < 3600:
        return f"{seconds // 60}:{seconds % 60:02d}"
    return f"{seconds // 3600}h{(seconds % 3600) // 60:02d}"


class TaskRow(Gtk.Box):
    def __init__(self, panel: "TasksPanel", task: Task):
        super().__init__(orientation=Gtk.Orientation.VERTICAL)
        self.add_css_class("task-row")
        self.panel = panel
        self.task = task

        line = Gtk.Box(spacing=8, margin_start=4 if not task.parent_id else 26)
        self.mark = Gtk.Box(valign=Gtk.Align.CENTER)
        self.mark.add_css_class("status-mark")
        self._mark_class = ""
        self.icon = Gtk.Image.new_from_icon_name(ICONS.get(task.kind, "system-run-symbolic"))
        self.icon.add_css_class("dim-label")
        text = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, hexpand=True, valign=Gtk.Align.CENTER)
        top = Gtk.Box(spacing=6)
        self.badge = Gtk.Label(valign=Gtk.Align.CENTER)
        self.badge.add_css_class("task-kind")
        self.title = Gtk.Label(xalign=0, hexpand=True, ellipsize=Pango.EllipsizeMode.END)
        top.append(self.badge)
        top.append(self.title)
        self.detail = Gtk.Label(xalign=0, ellipsize=Pango.EllipsizeMode.END)
        self.detail.add_css_class("meta")
        text.append(top)
        text.append(self.detail)
        self.time = Gtk.Label(xalign=1)
        self.time.add_css_class("meta")
        self.open_button = Gtk.Button(icon_name="view-reveal-symbolic", valign=Gtk.Align.CENTER)
        self.open_button.add_css_class("flat")
        self.open_button.connect("clicked", lambda *_: panel.emit("open", task.task_id))
        self.stop_button = Gtk.Button(icon_name="media-playback-stop-symbolic", tooltip_text="Stop", valign=Gtk.Align.CENTER)
        self.stop_button.add_css_class("flat")
        self.stop_button.update_property([Gtk.AccessibleProperty.LABEL], ["Stop"])
        self.stop_button.connect("clicked", lambda *_: panel.emit("stop", task.task_id))
        for widget in (self.mark, self.icon, text, self.time, self.open_button, self.stop_button):
            line.append(widget)
        click = Gtk.GestureClick()
        click.connect("released", lambda *_: panel.emit("open", task.task_id))
        text.add_controller(click)
        self.append(line)
        self.refresh()

    def refresh(self) -> None:
        task = self.task
        kind = KIND_LABELS.get(task.kind, "Task")
        if task.is_agent and task.subagent_type:
            kind = f"Agent · {task.subagent_type}"
        self.badge.set_label(kind)
        self.icon.set_from_icon_name(ICONS.get(task.kind, "system-run-symbolic"))
        self.title.set_label(task.label)
        self.title.set_tooltip_text(task.label)
        detail = task.status_line()
        self.detail.set_label(detail)
        self.detail.set_tooltip_text(detail or None)
        self.time.set_label(elapsed(task))
        tip = "Open conversation" if task.is_agent else "Show output"
        self.open_button.set_tooltip_text(tip)
        self.open_button.update_property([Gtk.AccessibleProperty.LABEL], [tip])
        state = "busy" if task.running else ("healthy" if task.status == "completed" else "attention")
        if state != self._mark_class:
            if self._mark_class:
                self.mark.remove_css_class(self._mark_class)
            self.mark.add_css_class(state)
            self._mark_class = state
        self.stop_button.set_visible(task.running)
        self.update_property([Gtk.AccessibleProperty.LABEL], [f"{kind}: {task.label}, {detail}"])


class TasksPanel(Gtk.Box):
    """Collapsible list above the composer; hidden when nothing runs or recently finished."""

    __gsignals__ = {
        "stop": (GObject.SignalFlags.RUN_FIRST, None, (str,)),
        "open": (GObject.SignalFlags.RUN_FIRST, None, (str,)),
        "changed": (GObject.SignalFlags.RUN_FIRST, None, ()),
    }

    def __init__(self):
        super().__init__(orientation=Gtk.Orientation.VERTICAL, spacing=2, visible=False)
        self.add_css_class("tasks-panel")
        self.tasks: dict[str, Task] = {}
        self.rows: dict[str, TaskRow] = {}
        self._clock = 0

        header = Gtk.Box(spacing=8)
        self.toggle = Gtk.ToggleButton(active=True, hexpand=True)
        self.toggle.add_css_class("flat")
        self.toggle.add_css_class("tasks-toggle")
        toggle_box = Gtk.Box(spacing=8)
        self.chevron = Gtk.Image.new_from_icon_name("pan-down-symbolic")
        self.heading = Gtk.Label(xalign=0, hexpand=True)
        self.heading.add_css_class("caption-heading")
        toggle_box.append(self.chevron)
        toggle_box.append(self.heading)
        self.toggle.set_child(toggle_box)
        self.toggle.connect("toggled", self._on_toggle)
        self.clear = Gtk.Button(label="Clear Finished", valign=Gtk.Align.CENTER)
        self.clear.add_css_class("flat")
        self.clear.add_css_class("caption")
        self.clear.connect("clicked", lambda *_: self.clear_finished())
        header.append(self.toggle)
        header.append(self.clear)
        self.append(header)

        self.list = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=2)
        self.list_revealer = Gtk.Revealer(child=self.list, reveal_child=True)
        self.append(self.list_revealer)

    # ---- state ----------------------------------------------------------

    @property
    def running_count(self) -> int:
        return sum(1 for t in self.tasks.values() if t.running)

    def _task(self, task_id: str) -> Task:
        if task_id not in self.tasks:
            self.tasks[task_id] = Task(task_id)
        return self.tasks[task_id]

    def handle(self, event: dict) -> str | None:
        """Apply a task event; returns a one-line note for the conversation when a task ends."""
        subtype = event.get("subtype")
        note = None
        if subtype == "background_tasks_changed":
            listed = {str(t.get("task_id")) for t in event.get("tasks") or [] if isinstance(t, dict)}
            for item in event.get("tasks") or []:
                if isinstance(item, dict) and item.get("task_id"):
                    self._task(str(item["task_id"])).update(item)
            for task in self.tasks.values():
                if task.running and task.background and task.task_id not in listed and not task.parent_id:
                    task.status, task.ended = "completed", task.ended or time.time()
        else:
            task_id = str(event.get("task_id") or "")
            if not task_id:
                return None
            task = self._task(task_id)
            # In task_progress, "description" is the current activity, not the task's name.
            task.update({k: v for k, v in event.items() if not (subtype == "task_progress" and k == "description")})
            if subtype == "task_progress":
                task.activity = event.get("description") or task.activity
                usage = event.get("usage") if isinstance(event.get("usage"), dict) else {}
                task.tokens = int(usage.get("total_tokens") or task.tokens)
                task.tool_uses = int(usage.get("tool_uses") or task.tool_uses)
            elif subtype == "task_updated":
                patch = event.get("patch") if isinstance(event.get("patch"), dict) else {}
                if "status" in patch:
                    task.status = patch["status"]
                if isinstance(patch.get("end_time"), (int, float)):
                    task.ended = patch["end_time"] / 1000
                if "is_backgrounded" in patch:
                    task.background = bool(patch["is_backgrounded"])
            elif subtype == "task_notification":
                task.status = event.get("status") or task.status or "completed"
                task.ended = task.ended or time.time()
                task.summary = " ".join(str(event.get("summary") or "").split())[:200]
                if "SubagentHandback" in task.summary:  # a pointer for Claude, not a summary
                    task.summary = ""
                if not task.parent_id:
                    kind = KIND_LABELS.get(task.kind, "Task").lower()
                    note = f"Background {kind} {task.status}: {task.summary or task.description}"
        self._trim()
        self._render()
        return note

    def stop_all(self) -> None:
        for task in self.tasks.values():
            if task.running:
                task.status, task.ended = "stopped", time.time()
        self._render()

    def clear_finished(self) -> None:
        for task_id in [t.task_id for t in self.tasks.values() if not t.running]:
            self.tasks.pop(task_id, None)
        self._render()

    def _trim(self) -> None:
        finished = sorted((t for t in self.tasks.values() if not t.running), key=lambda t: t.ended or 0)
        for task in finished[:-KEEP_FINISHED]:
            self.tasks.pop(task.task_id, None)

    def by_tool_use(self, tool_use_id: str) -> Task | None:
        return next((t for t in self.tasks.values() if t.tool_use_id == tool_use_id), None)

    def summary(self) -> str:
        """E.g. "2 agents running, 1 shell running, 3 finished"."""
        parts = []
        for kind, (one, many) in KIND_PLURALS.items():
            count = sum(1 for t in self.tasks.values() if t.running and t.kind == kind)
            if count:
                parts.append(f"{count} {one if count == 1 else many} running")
        other = sum(1 for t in self.tasks.values() if t.running and t.kind not in KIND_PLURALS)
        if other:
            parts.append(f"{other} other running")
        finished = sum(1 for t in self.tasks.values() if not t.running)
        if finished:
            parts.append(f"{finished} finished")
        return ", ".join(parts)

    # ---- rendering ------------------------------------------------------

    def _ordered(self) -> list[Task]:
        roots = [t for t in self.tasks.values() if not t.parent_id or t.parent_id not in self.tasks]
        roots.sort(key=lambda t: (not t.running, -t.started))
        ordered = []
        for root in roots:
            ordered.append(root)
            ordered.extend(sorted((t for t in self.tasks.values() if t.parent_id == root.task_id), key=lambda t: t.started))
        return ordered

    def _render(self) -> None:
        ordered = self._ordered()
        for task_id in list(self.rows):
            if task_id not in self.tasks:
                row = self.rows.pop(task_id)
                self.list.remove(row)
        previous = None
        for task in ordered:
            row = self.rows.get(task.task_id)
            if row is None:
                row = TaskRow(self, task)
                self.rows[task.task_id] = row
                self.list.insert_child_after(row, previous)
            else:
                self.list.reorder_child_after(row, previous)
                row.refresh()
            previous = row
        running = self.running_count
        finished = len(self.tasks) - running
        self.heading.set_label(self.summary())
        self.clear.set_visible(finished > 0)
        self.set_visible(bool(self.tasks))
        if running and not self._clock:
            self._clock = GLib.timeout_add_seconds(1, self._tick)
        self.emit("changed")

    def _tick(self) -> bool:
        for row in self.rows.values():
            if row.task.running:
                row.time.set_label(elapsed(row.task))
        if self.running_count:
            return GLib.SOURCE_CONTINUE
        self._clock = 0
        return GLib.SOURCE_REMOVE

    def _on_toggle(self, button) -> None:
        open_ = button.get_active()
        self.list_revealer.set_reveal_child(open_)
        self.chevron.set_from_icon_name("pan-down-symbolic" if open_ else "pan-end-symbolic")
