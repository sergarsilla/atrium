"""Regression tests for the non-visual core. Run: python3 -P -m unittest discover tests"""

import json
import os
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import atrium  # noqa: E402,F401  pins GI versions

assert atrium.APP_ID
from gi.repository import Adw, Gdk, GdkPixbuf, GLib, Gtk  # noqa: E402

Adw.init()

from atrium import config, markdown  # noqa: E402
from atrium.sessions import SessionIndex  # noqa: E402
from atrium.sidebar import Sidebar, UsageMeter  # noqa: E402
from atrium.transcript import load_history  # noqa: E402
from atrium.widgets import thumbnail  # noqa: E402


def write_jsonl(path: Path, records: list[dict]) -> None:
    path.write_text("".join(json.dumps(r) + "\n" for r in records))


def tool_use(uid, parent, tool_id):
    return {"type": "assistant", "uuid": uid, "parentUuid": parent,
            "message": {"id": "m1", "role": "assistant", "content": [{"type": "tool_use", "id": tool_id, "name": "Bash", "input": {}}]}}


def tool_result(uid, parent, tool_id):
    return {"type": "user", "uuid": uid, "parentUuid": parent,
            "message": {"role": "user", "content": [{"type": "tool_result", "tool_use_id": tool_id, "content": "ok"}]}}


class TranscriptTests(unittest.TestCase):
    def test_parallel_tool_results_off_the_main_branch_are_found(self):
        # Claude Code chains parallel tool calls (a -> b -> c) but hangs each result off its
        # own call, so only the last result is on the branch the conversation continues from.
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "s.jsonl"
            write_jsonl(path, [
                {"type": "user", "uuid": "u0", "parentUuid": None, "message": {"role": "user", "content": "go"}},
                tool_use("a", "u0", "t1"), tool_use("b", "a", "t2"), tool_use("c", "b", "t3"),
                tool_result("r1", "a", "t1"), tool_result("r2", "b", "t2"), tool_result("r3", "c", "t3"),
                {"type": "assistant", "uuid": "z", "parentUuid": "r3", "message": {"id": "m2", "role": "assistant", "content": [{"type": "text", "text": "done"}]}},
            ])
            chain, truncated, results = load_history(path)
            self.assertFalse(truncated)
            self.assertEqual(set(results), {"t1", "t2", "t3"})
            self.assertEqual(chain[-1]["message"]["content"][0]["text"], "done")

    def test_rewound_branch_is_not_rendered(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "s.jsonl"
            msg = lambda uid, parent, text, kind="user": {"type": kind, "uuid": uid, "parentUuid": parent, "message": {"role": kind, "content": text}}
            write_jsonl(path, [msg("1", None, "first"), msg("2", "1", "abandoned"), msg("3", "1", "kept")])
            chain, _, _ = load_history(path)
            self.assertEqual([r["message"]["content"] for r in chain], ["first", "kept"])


class SessionIndexTests(unittest.TestCase):
    def test_conflict_copies_and_noise_are_ignored(self):
        with tempfile.TemporaryDirectory() as tmp:
            project = Path(tmp) / "-p"
            project.mkdir()
            sid = "12345678-1234-1234-1234-1234567890ab"
            write_jsonl(project / f"{sid}.jsonl", [{"type": "user", "cwd": "/p", "message": {"role": "user", "content": "<command-name>x</command-name>"}},
                                                    {"type": "user", "cwd": "/p", "message": {"role": "user", "content": "real question"}}])
            (project / f"{sid}.sync-conflict-1.jsonl").write_text((project / f"{sid}.jsonl").read_text())
            sessions = SessionIndex(Path(tmp)).scan()
            self.assertEqual([s.id for s in sessions], [sid])
            self.assertEqual(sessions[0].title, "real question")


class StateTests(unittest.TestCase):
    def test_malformed_state_entries_are_dropped(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "state.json"
            path.write_text(json.dumps({"starred": [[1], 1, "a"], "archived": [None, "b"], "titles": {"x": 5, "y": "ok"}, "width": "big"}))
            store = config.Store(path, config.DEFAULT_STATE)
            self.assertEqual(store["width"], config.DEFAULT_STATE["width"])
            sidebar = Sidebar(store)
            self.assertEqual((sidebar.starred, sidebar.archived, sidebar.titles), ({"a"}, {"b"}, {"y": "ok"}))
            sidebar.rename("y", "bad\x00\x1b name")
            self.assertEqual(sidebar.titles["y"], "bad name")
            store.save()
            self.assertEqual(os.stat(path).st_mode & 0o777, 0o600)

    def test_usage_meter_tolerates_unexpected_shapes(self):
        meter = UsageMeter()
        for data in (None, {"rate_limits": "x"}, {"rate_limits": {"five_hour": {"utilization": "n/a"}}}):
            meter.update(data)
        meter.update({"rate_limits": {"five_hour": {"utilization": 42}}})
        self.assertTrue(meter.get_visible())


class RenderingTests(unittest.TestCase):
    def test_links_are_limited_to_web_schemes(self):
        self.assertTrue(markdown.is_safe_link("https://example.com"))
        for uri in ("file:///etc/passwd", "ssh://h", "javascript:x", "mailto:a@b"):
            self.assertFalse(markdown.is_safe_link(uri))

    def test_markup_is_escaped(self):
        self.assertNotIn("<span foreground", markdown.inline_markup(markdown._parser.parseInline('<span foreground="red">x</span>')[0].children))

    def test_pasted_image_thumbnail_has_fixed_size(self):
        pixbuf = GdkPixbuf.Pixbuf.new(GdkPixbuf.Colorspace.RGB, False, 8, 2400, 1400)
        pixbuf.fill(0x8080FFFF)
        ok, data = pixbuf.save_to_bufferv("png", [], [])
        texture = Gdk.Texture.new_from_bytes(GLib.Bytes.new(bytes(data)))
        for side in (64, 96):
            widget = thumbnail(texture, side)
            self.assertEqual(widget.measure(Gtk.Orientation.HORIZONTAL, -1)[:2], (side, side))
            self.assertEqual(widget.measure(Gtk.Orientation.VERTICAL, -1)[:2], (side, side))


if __name__ == "__main__":
    unittest.main()


class PromptKeyboardTests(unittest.TestCase):
    """The CLI's keyboard model: 1 allow, 2 always, 3 tell Claude instead, Esc deny."""

    def _prompt(self, suggestions=None):
        from atrium.widgets import PermissionPrompt

        request = {"request_id": "r1", "request": {"tool_name": "Bash", "input": {"command": "ls"},
                                                  "permission_suggestions": suggestions or []}}
        prompt = PermissionPrompt(request, "/tmp")
        decisions = []
        prompt.connect("decided", lambda _p, behaviour, data: decisions.append((behaviour, data)))
        return prompt, decisions

    def test_number_keys_and_escape(self):
        prompt, decisions = self._prompt()
        prompt._on_key(None, Gdk.KEY_1, 0, 0)
        prompt._on_key(None, Gdk.KEY_Escape, 0, 0)
        self.assertEqual([d[0] for d in decisions], ["allow", "deny"])
        self.assertTrue(decisions[1][1]["interrupt"])

    def test_always_key_sends_only_the_described_rule(self):
        rule = {"type": "addRules", "destination": "session", "rules": [{"toolName": "Bash", "ruleContent": "ls"}]}
        prompt, decisions = self._prompt([rule, {"type": "setMode", "mode": "bypassPermissions"}])
        prompt._on_key(None, Gdk.KEY_2, 0, 0)
        self.assertEqual(decisions, [("allow", {"input": {"command": "ls"}, "permissions": [rule]})])

    def test_digits_are_text_while_typing_feedback(self):
        prompt, decisions = self._prompt()
        prompt.feedback.has_focus = lambda: True
        self.assertFalse(prompt._on_key(None, Gdk.KEY_1, 0, 0))
        self.assertEqual(decisions, [])


class SoundTests(unittest.TestCase):
    def test_every_choice_resolves_or_is_silent(self):
        from atrium import sounds

        for key, (_label, name) in sounds.CHOICES.items():
            path = sounds._find(name) if name else None
            self.assertTrue(path is None or os.path.isfile(path), key)
        sounds.play("none")  # must be a silent no-op
        sounds.play("not-a-choice")

    def test_error_bell_is_disabled_by_the_app(self):
        from atrium.app import Application

        os.environ["ATRIUM_DEV"] = "1"  # never talk to a running user instance
        app = Application()
        app.register(None)  # runs startup
        if app.get_is_remote():
            self.skipTest("a development instance is already running")
        self.assertFalse(Gtk.Settings.get_default().get_property("gtk-error-bell"))


class CommandRoutingTests(unittest.TestCase):
    def test_aliases_and_routes(self):
        from atrium import commands

        cli = {"compact", "usage", "mcp", "model", "init", "my-skill"}
        self.assertEqual(commands.canonical("rc"), "remote-control")
        self.assertEqual(commands.route("rc", cli), "native")
        self.assertEqual(commands.route("compact", cli), "send")       # the CLI runs it in the chat
        self.assertEqual(commands.route("my-skill", cli), "send")      # skills and custom commands
        self.assertEqual(commands.route("resume", cli), "terminal")    # needs the interactive TUI
        self.assertEqual(commands.route("continue", cli), "terminal")  # alias of resume
        self.assertEqual(commands.route("quit", cli), "native")

    def test_suggestions_cover_every_builtin_once(self):
        from atrium import commands

        merged = commands.suggestions([{"name": "compact", "description": "from the CLI"}])
        names = [c["name"] for c in merged]
        self.assertEqual(len(names), len(set(names)))
        self.assertTrue(set(commands.BUILTINS) <= set(names))
        self.assertEqual(next(c for c in merged if c["name"] == "resume")["tag"], "CLI view")


class TasksPanelTests(unittest.TestCase):
    """Background shells and subagents, fed with the CLI's own task events."""

    def test_lifecycle_and_notes(self):
        from atrium.tasks import TasksPanel

        panel = TasksPanel()
        panel.handle({"subtype": "task_started", "task_id": "a1", "task_type": "local_agent", "description": "Check logs",
                      "subagent_type": "general-purpose", "tool_use_id": "t1", "is_backgrounded": True})
        panel.handle({"subtype": "task_progress", "task_id": "a1", "description": "Running grep", "usage": {"tool_uses": 3}})
        panel.handle({"subtype": "task_started", "task_id": "b1", "task_type": "local_bash", "parent_task_id": "a1",
                      "description": "grep -r error", "is_backgrounded": False})
        task = panel.tasks["a1"]
        self.assertEqual((task.description, task.activity, task.tool_uses), ("Check logs", "Running grep", 3))
        self.assertEqual(panel.running_count, 2)
        note = panel.handle({"subtype": "task_notification", "task_id": "a1", "status": "completed", "summary": "3 errors found"})
        self.assertEqual(note, "Background agent completed: 3 errors found")
        self.assertIsNone(panel.handle({"subtype": "task_notification", "task_id": "b1", "status": "completed"}))  # child: no chat note
        self.assertEqual(panel.running_count, 0)
        panel.clear_finished()
        self.assertFalse(panel.tasks)

    def test_stopped_task_and_snapshot(self):
        from atrium.tasks import TasksPanel

        panel = TasksPanel()
        panel.handle({"subtype": "background_tasks_changed", "tasks": [{"task_id": "s1", "task_type": "local_bash", "description": "loop"}]})
        self.assertEqual(panel.running_count, 1)
        panel.handle({"subtype": "task_updated", "task_id": "s1", "patch": {"status": "killed", "end_time": 1797081859040}})
        self.assertEqual(panel.tasks["s1"].status, "killed")
        self.assertEqual(panel.running_count, 0)


class RateLimitTests(unittest.TestCase):
    def test_repeated_limit_events_keep_a_single_notice(self):
        from atrium.widgets import Notice

        view = _limit_view([])
        notices = lambda: [w for w in _children(view.feed) if isinstance(w, Notice)]
        for _ in range(20):
            view._on_rate_limit({"status": "rejected", "rateLimitType": "five_hour", "resetsAt": 1797090000})
        self.assertEqual(len(notices()), 1)
        self.assertIn("5-hour limit", notices()[0].label.get_label())
        self.assertFalse(notices()[0].actions.get_visible())  # no other account to offer
        view._on_rate_limit({"status": "allowed"})
        self.assertEqual(notices(), [])

    def test_limit_offers_the_next_account_and_switches_after_the_turn(self):
        from atrium.widgets import Notice
        view = _limit_view([{"id": "work", "name": "Work"}])
        view.busy = True
        view._on_rate_limit({"status": "rejected", "rateLimitType": "five_hour", "resetsAt": 4102444800})
        notice = [w for w in _children(view.feed) if isinstance(w, Notice)][0]
        button = notice.actions.get_first_child()
        self.assertEqual(button.get_label(), "Continue with Work")
        button.emit("clicked")
        self.assertEqual(view.switched, [])  # waits for the turn to end
        view._switch_when_idle, target = None, view._switch_when_idle
        self.assertEqual(target, ("work", True, True))
        view.switch_account(*target)
        self.assertEqual(view.switched, ["restart"])
        self.assertEqual((view.account_id, view.app.settings["active_account"]), ("work", "work"))
        self.assertTrue(view._continue_after_start)
        self.assertFalse(view.app.limits.available(""))


def _limit_view(extra_accounts):
    from atrium.accounts import Limits
    from atrium.chat import ChatView

    class FakeApp:
        def __init__(self):
            self.settings = {"accounts": list(extra_accounts), "active_account": "", "auto_switch_account": False,
                             "main_account_name": ""}
            self.limits = Limits()

        def apply_settings(self):
            pass

    view = ChatView.__new__(ChatView)  # only the feed and the limit state are needed
    Gtk.Box.__init__(view)
    view.app = FakeApp()
    view.feed = Gtk.Box(orientation=Gtk.Orientation.VERTICAL)
    view._limit_notice = None
    view._limit_offered = False
    view._switch_when_idle = None
    view._continue_after_start = False
    view.account_id = ""
    view.busy = False
    view.switched = []
    from atrium.composer import Composer
    view.composer = Composer("/tmp")
    view.composer.connect("account-changed", lambda _c, account_id: view._on_account_picked(account_id))
    view.agent = object()
    view.running = True
    view.restart_process = lambda: view.switched.append("restart")
    view._show_empty = lambda show: None
    view._turn_texts = []
    return view


def _children(box):
    child = box.get_first_child()
    while child:
        yield child
        child = child.get_next_sibling()


class DocumentSelectionTests(unittest.TestCase):
    """Prose is one text buffer per stretch, so selection, Ctrl+A and Ctrl+C span it;
    code blocks and tables are widgets between those stretches."""

    def test_prose_is_one_selectable_document(self):
        from atrium.mdview import Document

        doc = Document("First **bold** paragraph.\n\n- item one\n  - nested item\n- item `two`\n\n"
                       "[web](https://example.com) [local](file:///etc/passwd)\n")
        views = doc.documents()
        self.assertEqual(len(views), 1)
        buffer = views[0].get_buffer()
        text = buffer.get_text(buffer.get_start_iter(), buffer.get_end_iter(), False)
        for part in ("First bold paragraph.", "item one", "nested item", "item two"):
            self.assertIn(part, text)
        self.assertEqual(list(views[0]._links.values()), ["https://example.com"])

    def test_code_in_a_list_is_an_indented_block_and_numbering_continues(self):
        from atrium.mdview import Document, LIST_STEP

        doc = Document("1. Push it:\n   ```\n   git push\n   ```\n2. Then ask.\n")
        parts = []
        child = doc.get_first_child()
        while child:
            parts.append(child)
            child = child.get_next_sibling()
        self.assertEqual([type(p).__name__ for p in parts], ["DocumentView", "Box", "DocumentView"])
        self.assertEqual(parts[1].get_margin_start(), LIST_STEP)
        after = parts[2].get_buffer()
        self.assertTrue(after.get_text(after.get_start_iter(), after.get_end_iter(), False).startswith("2. Then ask."))

    def test_markup_in_replies_stays_text(self):
        from atrium.mdview import Document

        buffer = Document('<span foreground="red">x</span> & <b>y</b>').documents()[0].get_buffer()
        self.assertIn("<b>y</b>", buffer.get_text(buffer.get_start_iter(), buffer.get_end_iter(), False))

class RunButtonTests(unittest.TestCase):
    def _labels(self, widget):
        found = []
        child = widget.get_first_child()
        while child:
            if isinstance(child, Gtk.Label):
                found.append(child.get_label())
            found += self._labels(child)
            child = child.get_next_sibling()
        return found

    def test_run_only_on_shell_blocks_in_replies(self):
        self.assertIn("Run", self._labels(markdown.code_block("ls -la", "bash", runnable=True)))
        self.assertIn("Run", self._labels(markdown.code_block("! git push", "", runnable=True)))
        self.assertNotIn("Run", self._labels(markdown.code_block("print(1)", "python", runnable=True)))
        self.assertNotIn("Run", self._labels(markdown.code_block("ls -la", "bash")))  # tool cards and outputs

    def test_claude_bang_prefix_is_removed(self):
        self.assertEqual(markdown.shell_command("! cd ~/x && git push\n! ls\n"), "cd ~/x && git push\nls")
        self.assertEqual(markdown.shell_command("echo '! keep'"), "echo '! keep'")


class StreamingRenderTests(unittest.TestCase):
    def test_finished_blocks_are_not_rebuilt_while_streaming(self):
        from atrium.widgets import MarkdownBlock

        block = MarkdownBlock("")
        block.append("First paragraph.\n\nSecond")
        block._render()
        first = block._parts[0][1]
        block.append(" paragraph keeps growing.")
        block._render()
        self.assertIs(block._parts[0][1], first)  # the finished paragraph kept its widget
        self.assertEqual(len(block._parts), 2)
        block.set_text(block.text)  # final: one document again
        self.assertEqual(len(block._parts), 1)


class ModelPickerTests(unittest.TestCase):
    CLI = [{"value": "default", "resolvedModel": "claude-opus-5-5", "displayName": "Default (recommended)"},
           {"value": "opus", "resolvedModel": "claude-opus-5-5", "displayName": "Opus 5.5"},
           {"value": "haiku", "resolvedModel": "claude-haiku-5-5", "displayName": "Haiku 5.5"}]

    def test_configured_variant_is_shown_and_selected(self):
        from atrium.composer import model_index, pick_models

        models = pick_models(self.CLI, "opus[1m]")
        self.assertEqual(models[0]["value"], "opus[1m]")
        self.assertEqual(models[0]["displayName"], "Opus 5.5 (1M context)")
        self.assertEqual(model_index(models, "opus[1m]"), 0)

    def test_running_model_never_resolves_to_the_default_alias(self):
        from atrium.composer import model_index

        self.assertEqual(self.CLI[model_index(self.CLI, "claude-opus-5-5")]["value"], "opus")
        self.assertEqual(self.CLI[model_index(self.CLI, "haiku")]["value"], "haiku")
        self.assertEqual(model_index(self.CLI, None), 0)


def image_block(data="QUJD"):
    return {"type": "image", "source": {"type": "base64", "media_type": "image/png", "data": data}}


def screenshot_result(uid, parent, tool_id):
    content = [{"type": "text", "text": "[computer:screenshot] captured"}, image_block()]
    return {"type": "user", "uuid": uid, "parentUuid": parent, "toolUseResult": list(content),
            "message": {"role": "user", "content": [{"type": "tool_result", "tool_use_id": tool_id, "content": content}]}}


class PruneScreenshotTests(unittest.TestCase):
    def setUp(self):
        from atrium.prune import PLACEHOLDER, prune_screenshots
        self.prune, self.placeholder = prune_screenshots, PLACEHOLDER
        self.dir = tempfile.TemporaryDirectory()
        self.path = Path(self.dir.name) / "s.jsonl"

    def tearDown(self):
        self.dir.cleanup()

    def records(self):
        return [json.loads(line) for line in self.path.read_text().splitlines()]

    def test_keeps_newest_and_user_images(self):
        pasted = {"type": "user", "uuid": "p", "parentUuid": None,
                  "message": {"role": "user", "content": [{"type": "text", "text": "look"}, image_block()]}}
        records, parent = [pasted], "p"
        for i in range(5):
            records += [tool_use(f"a{i}", parent, f"t{i}"), screenshot_result(f"u{i}", f"a{i}", f"t{i}")]
            parent = f"u{i}"
        write_jsonl(self.path, records)
        result = self.prune(self.path, keep=2)
        self.assertEqual(result.images, 3)
        out = self.records()
        self.assertIn('"image"', json.dumps(out[0]))
        images = ['"image"' in json.dumps(r) for r in out if r.get("type") == "user" and r["uuid"] != "p"]
        self.assertEqual(images, [False, False, False, True, True])
        first = out[2]
        self.assertEqual(first["message"]["content"][0]["content"][1], {"type": "text", "text": self.placeholder})
        self.assertNotIn('"image"', json.dumps(first["toolUseResult"]))
        self.assertEqual(len(load_history(self.path)[0]), 11)

    def test_nothing_to_drop_leaves_file_untouched(self):
        write_jsonl(self.path, [tool_use("a", None, "t"), screenshot_result("u", "a", "t")])
        before = self.path.read_bytes()
        self.assertEqual(self.prune(self.path, keep=3).images, 0)
        self.assertEqual(self.path.read_bytes(), before)

    def test_unreadable_lines_survive(self):
        write_jsonl(self.path, [tool_use("a", None, "t"), screenshot_result("u", "a", "t")])
        with self.path.open("a") as handle:
            handle.write('{"broken": "image"\n')
        self.prune(self.path, keep=0)
        self.assertTrue(self.path.read_text().endswith('{"broken": "image"\n'))


class CacheIndicatorTests(unittest.TestCase):
    def test_minutes_left(self):
        from atrium.chat import cache_minutes_left
        self.assertIsNone(cache_minutes_left(None, 100.0))
        self.assertEqual(cache_minutes_left(0.0, 60.0), 59)
        self.assertEqual(cache_minutes_left(0.0, 3599.0), 1)
        self.assertIsNone(cache_minutes_left(0.0, 3600.0))

    def test_tokens_short(self):
        from atrium.composer import tokens_short
        self.assertEqual([tokens_short(n) for n in (950, 412_345, 1_000_000)], ["950", "412k", "1.0M"])


class TaskViewTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.dir = Path(self.tmp.name)

    def tearDown(self):
        self.tmp.cleanup()

    def test_agent_file_by_id_and_by_tool_use(self):
        from atrium.taskview import find_agent_file, subagents_dir
        folder = subagents_dir(self.dir / "s1.jsonl")
        folder.mkdir(parents=True)
        (folder / "agent-abc123.jsonl").write_text("")
        (folder / "agent-abc123.meta.json").write_text(json.dumps({"toolUseId": "toolu_1"}))
        self.assertEqual(find_agent_file(folder, agent_id="abc123").name, "agent-abc123.jsonl")
        self.assertEqual(find_agent_file(folder, tool_use_id="toolu_1").name, "agent-abc123.jsonl")
        self.assertIsNone(find_agent_file(folder, agent_id="../x"))
        self.assertIsNone(find_agent_file(folder, tool_use_id="toolu_2"))

    def test_jsonl_tail_reads_only_new_complete_records(self):
        from atrium.taskview import JsonlTail
        path = self.dir / "a.jsonl"
        path.write_text(json.dumps({"type": "user", "message": {"content": "go"}}) + "\n" + '{"type": "assi')
        tail = JsonlTail(path)
        self.assertEqual(len(tail.read()), 1)
        with path.open("a") as handle:
            handle.write('stant", "message": {"content": []}}\n' + json.dumps({"type": "attachment"}) + "\n")
        self.assertEqual([r["type"] for r in tail.read()], ["assistant"])
        self.assertEqual(tail.read(), [])

    def test_agent_id_and_user_text(self):
        from atrium.taskview import agent_id_from_result, user_text
        self.assertEqual(agent_id_from_result("Async agent launched.\nagentId: a49f (internal)"), "a49f")
        self.assertIsNone(user_text("<system-reminder>x</system-reminder>"))
        self.assertIsNone(user_text([{"type": "tool_result", "content": "x"}]))
        self.assertEqual(user_text([{"type": "text", "text": " hi "}]), "hi")

    def test_shell_output_found_in_claude_temp_dir(self):
        from atrium.taskview import find_shell_output, read_tail
        tasks = self.dir / f"claude-{os.getuid()}" / "-proj" / "sess" / "tasks"
        tasks.mkdir(parents=True)
        (tasks / "b1.output").write_text("line1\nline2\n")
        found = find_shell_output({"TMPDIR": str(self.dir)}, "sess", "b1")
        self.assertEqual(read_tail(found), "line1\nline2\n")
        self.assertIsNone(find_shell_output({"TMPDIR": str(self.dir)}, "sess", "../b1"))
        big = tasks / "big.output"
        big.write_text("x\n" * 10)
        self.assertTrue(read_tail(big, limit=6).startswith("[14 earlier bytes not shown]"))


class TaskKindTests(unittest.TestCase):
    def test_agents_and_shells_are_counted_apart(self):
        from atrium.tasks import TasksPanel
        panel = TasksPanel()
        panel.handle({"subtype": "task_started", "task_id": "a1", "task_type": "local_agent", "tool_use_id": "t1",
                      "description": "Review", "subagent_type": "code-reviewer", "accepts_messages": True})
        panel.handle({"subtype": "task_started", "task_id": "b1", "task_type": "local_bash", "description": "build"})
        self.assertEqual(panel.summary(), "1 agent running, 1 shell running")
        self.assertTrue(panel.by_tool_use("t1").accepts_messages)
        note = panel.handle({"subtype": "task_notification", "task_id": "b1", "status": "completed", "summary": "ok",
                             "output_file": "/tmp/x.output"})
        self.assertIn("completed", note)
        self.assertEqual(panel.tasks["b1"].output_file, "/tmp/x.output")
        self.assertEqual(panel.summary(), "1 agent running, 1 finished")


class AccountTests(unittest.TestCase):
    def settings(self, ids):
        return {"accounts": [{"id": i, "name": f"Acc {i}"} for i in ids], "active_account": ""}

    def test_find_token(self):
        from atrium.accounts import find_token
        token = "sk-ant-oat01-" + "Ab_9-" * 20
        self.assertEqual(find_token(f"Your token:\n\n{token}\n\nStore it"), token)
        self.assertIsNone(find_token("no token here sk-ant-api03-xyz"))

    def test_next_account_skips_limited_ones(self):
        from atrium.accounts import MAIN, Limits
        import time as _time
        settings = self.settings(["b", "c"])
        limits = Limits()
        self.assertEqual(limits.next_after(settings, MAIN), "b")
        limits.hit("b", _time.time() + 600)
        self.assertEqual(limits.next_after(settings, MAIN), "c")
        limits.hit("c", None)
        self.assertIsNone(limits.next_after(settings, MAIN))
        limits.hit(MAIN, _time.time() - 1)  # already reset
        self.assertEqual(limits.next_after(settings, "c"), MAIN)

    def test_main_account_environment_is_untouched(self):
        from atrium.accounts import MAIN, environment, listed
        self.assertEqual(environment({"A": "1"}, MAIN), {"A": "1"})
        self.assertEqual(listed({"accounts": [{"id": "x", "name": "X"}, {"id": 3}, "junk"]}), [{"id": "x", "name": "X"}])

    def test_limit_text(self):
        from atrium.chat import LIMIT_TEXT
        self.assertTrue(LIMIT_TEXT.match("You've hit your 5-hour limit · resets 4:50pm (Europe/Madrid)"))
        self.assertFalse(LIMIT_TEXT.match("I think you've hit your limit of patience"))


class HandbackTests(unittest.TestCase):
    def test_handback_pointer_is_not_a_summary(self):
        from atrium.tasks import TasksPanel
        panel = TasksPanel()
        panel.handle({"subtype": "task_started", "task_id": "a1", "task_type": "local_agent", "description": "Review"})
        note = panel.handle({"subtype": "task_notification", "task_id": "a1", "status": "completed",
                             "summary": 'This agent\'s report was delivered to you as a message from "a1" (its SubagentHandback call).'})
        self.assertEqual(note, "Background agent completed: Review")


class PromptHistoryTests(unittest.TestCase):
    def test_load_and_record_share_the_cli_format(self):
        from atrium import history
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "history.jsonl"
            path.write_text('{"display":"/usage","project":"/p"}\n{"display":"other","project":"/q"}\n')
            history.record(path, "/p", "s1", "fix the bug")
            history.record(path, "/p", "s1", "fix the bug")
            self.assertEqual(history.load(path, "/p"), ["/usage", "fix the bug"])
            last = json.loads(path.read_text().splitlines()[-1])
            self.assertEqual((last["project"], last["sessionId"], last["pastedContents"]), ("/p", "s1", {}))

    def test_up_and_down_walk_the_history_and_return_to_the_draft(self):
        from atrium.composer import Composer
        composer = Composer("/tmp")
        composer.set_history(["first", "second\nline"])
        composer.buffer.set_text("draft")
        text = lambda: composer._text()
        self.assertTrue(composer._recall(-1))
        self.assertEqual(text(), "second\nline")
        # cursor sits at the end (last line), so Up must first move inside the text
        self.assertFalse(composer._recall(-1))
        composer.buffer.place_cursor(composer.buffer.get_start_iter())
        self.assertTrue(composer._recall(-1))
        self.assertEqual(text(), "first")
        self.assertTrue(composer._recall(-1))  # oldest: stays
        self.assertEqual(text(), "first")
        self.assertTrue(composer._recall(1))
        self.assertTrue(composer._recall(1))
        self.assertEqual(text(), "draft")
        self.assertFalse(composer._recall(1))  # not browsing any more: Down is a normal key
        self.assertFalse(composer.popover.get_visible())

    def test_slash_prompt_recall_does_not_open_suggestions(self):
        from atrium.composer import Composer
        composer = Composer("/tmp")
        composer.set_commands([{"name": "usage", "description": "Show usage", "tag": ""}])
        composer.set_history(["/usage"])
        composer._recall(-1)
        self.assertEqual(composer._text(), "/usage")
        self.assertFalse(composer.popover.get_visible())


class ImageTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.dir = Path(self.tmp.name)

    def tearDown(self):
        self.tmp.cleanup()

    def pixbuf(self, w, h, alpha=False):
        pb = GdkPixbuf.Pixbuf.new(GdkPixbuf.Colorspace.RGB, alpha, 8, w, h)
        pb.fill(0x3366ccff)
        return pb

    def test_large_photo_is_scaled_and_sent_as_jpeg_upright(self):
        from atrium import images
        path = self.dir / "photo.jpg"
        self.pixbuf(4000, 3000).savev(str(path), "jpeg", ["quality"], ["90"])
        prepared = images.prepare_file(str(path))
        self.assertEqual((prepared.media_type, prepared.width, prepared.height), ("image/jpeg", 1568, 1176))
        self.assertLessEqual(max(prepared.preview.get_width(), prepared.preview.get_height()), images.PREVIEW_SIDE)

    def test_png_stays_png_and_texture_paste_works(self):
        from atrium import images
        path = self.dir / "shot.png"
        self.pixbuf(800, 600).savev(str(path), "png", [], [])
        self.assertEqual(images.prepare_file(str(path)).media_type, "image/png")
        texture = images.texture(self.pixbuf(3000, 2000, alpha=True))
        prepared = images.prepare_pixbuf(images.pixbuf_from_texture(texture), keep_png=True)
        self.assertEqual((prepared.media_type, prepared.width), ("image/png", 1568))

    def test_not_an_image_raises_a_glib_error(self):
        from atrium import images
        path = self.dir / "fake.jpg"
        path.write_text("nope")
        with self.assertRaises(GLib.Error):
            images.prepare_file(str(path))


class AccountPickerTests(unittest.TestCase):
    def test_picker_switches_this_chat_only_and_names_are_editable(self):
        from atrium import accounts
        view = _limit_view([{"id": "work", "name": "Work"}])
        view.refresh_accounts()
        drop = view.composer.account_drop
        self.assertTrue(drop.get_visible())
        self.assertEqual([view.composer.account_list.get_string(i) for i in range(2)], ["Main account", "Work"])
        drop.set_selected(1)
        self.assertEqual(view.switched, ["restart"])
        self.assertEqual(view.account_id, "work")
        self.assertEqual(view.app.settings["active_account"], "")  # a manual pick is not the new default
        self.assertFalse(view._continue_after_start)  # and Claude is not told to continue
        accounts.rename(view.app.settings, "work", "  Personal   Max ")
        accounts.rename(view.app.settings, accounts.MAIN, "Company")
        self.assertEqual((accounts.name_of(view.app.settings, "work"), accounts.name_of(view.app.settings, "")), ("Personal Max", "Company"))
        accounts.rename(view.app.settings, "work", "")  # an extra account never loses its name
        self.assertEqual(accounts.name_of(view.app.settings, "work"), "Personal Max")

    def test_single_account_hides_the_picker(self):
        view = _limit_view([])
        view.refresh_accounts()
        self.assertFalse(view.composer.account_drop.get_visible())


class EffortTests(unittest.TestCase):
    def test_effort_picker_defaults_to_the_applied_level(self):
        from atrium.composer import Composer
        composer = Composer("/tmp")
        seen = []
        composer.connect("effort-changed", lambda _c, level: seen.append(level))
        composer.set_effort(["low", "medium", "high", "xhigh", "max"], "medium", None)
        labels = [composer.effort_list.get_string(i) for i in range(composer.effort_list.get_n_items())]
        self.assertEqual(labels[0], "Default · Medium effort")
        self.assertEqual(composer.effort_drop.get_selected(), 0)
        self.assertEqual(seen, [])  # syncing the picker never sends a change
        composer.effort_drop.set_selected(5)
        self.assertEqual(seen, ["max"])
        composer.effort_drop.set_selected(0)
        self.assertEqual(seen, ["max", ""])

    def test_effort_command_is_handled_in_chat(self):
        from atrium import commands
        self.assertEqual(commands.route("effort", set()), "native")


class RewindForkTests(unittest.TestCase):
    def test_history_carries_ids_and_can_end_at_a_fork_point(self):
        from atrium.transcript import message_before
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "s.jsonl"
            write_jsonl(path, [
                {"uuid": "u1", "parentUuid": None, "type": "user", "message": {"role": "user", "content": "first"}},
                {"uuid": "a1", "parentUuid": "u1", "type": "assistant", "message": {"role": "assistant", "content": [{"type": "text", "text": "ALPHA"}]}},
                {"uuid": "u2", "parentUuid": "a1", "type": "user", "message": {"role": "user", "content": "second"}},
                {"uuid": "a2", "parentUuid": "u2", "type": "assistant", "message": {"role": "assistant", "content": [{"type": "text", "text": "BETA"}]}},
            ])
            records, _, _ = load_history(path)
            self.assertEqual([r["uuid"] for r in records], ["u1", "a1", "u2", "a2"])
            self.assertEqual(message_before(path, "u2"), "a1")
            self.assertIsNone(message_before(path, "u1"))
            forked, _, _ = load_history(path, leaf=message_before(path, "u2"))
            self.assertEqual([r["uuid"] for r in forked], ["u1", "a1"])

    def test_replayed_prompt_gives_the_bubble_its_id(self):
        from atrium.widgets import UserBubble
        view = _limit_view([])
        view._awaiting_ids = []
        view._rewind_from = view._fork_from = lambda b: None
        bubble = UserBubble("fix it")
        view._awaiting_ids.append(bubble)
        self.assertFalse(bubble.actions.get_visible())
        view._on_replayed_prompt({"type": "user", "isReplay": True, "uuid": "abc",
                                  "message": {"role": "user", "content": "<agent-message>noise"}})
        self.assertIsNone(bubble.uuid)
        view._on_replayed_prompt({"type": "user", "isReplay": True, "uuid": "abc",
                                  "message": {"role": "user", "content": [{"type": "text", "text": "fix it"}]}})
        self.assertEqual(bubble.uuid, "abc")
        self.assertTrue(bubble.actions.get_visible())
        self.assertEqual(view._awaiting_ids, [])

    def test_escape_twice_in_an_empty_composer_asks_for_rewind(self):
        from atrium.composer import Composer
        composer = Composer("/tmp")
        asked = []
        composer.connect("rewind-requested", lambda *_: asked.append(True))
        composer._on_key(None, Gdk.KEY_Escape, 0, 0)
        self.assertEqual(asked, [])
        composer._on_key(None, Gdk.KEY_Escape, 0, 0)
        self.assertEqual(asked, [True])
        composer.buffer.set_text("draft")
        composer._on_key(None, Gdk.KEY_Escape, 0, 0)
        composer._on_key(None, Gdk.KEY_Escape, 0, 0)
        self.assertEqual(asked, [True])  # never while there is text to lose


class QueueAndNativeCommandTests(unittest.TestCase):
    def test_new_native_commands(self):
        from atrium import commands
        for name in ("btw", "reload-plugins", "context", "rewind", "checkpoint"):
            self.assertEqual(commands.route(name, set()), "native", name)

    def test_queued_bubble_cancels_and_clears(self):
        from atrium.widgets import UserBubble
        bubble = UserBubble("later")
        cancelled = []
        bubble.set_queued(lambda b: cancelled.append(b))
        self.assertTrue(bubble.queued.get_visible())
        bubble.cancel_button.emit("clicked")
        self.assertEqual(cancelled, [bubble])
        bubble.set_queued(None)
        self.assertFalse(bubble.queued.get_visible())
        bubble.cancel_button.emit("clicked")
        self.assertEqual(len(cancelled), 1)

    def test_replay_prefers_the_id_atrium_sent(self):
        from atrium.widgets import UserBubble
        view = _limit_view([])
        view._awaiting_ids = []
        view._rewind_from = view._fork_from = lambda b: None
        first, second = UserBubble("same"), UserBubble("same")
        first.sent_uuid, second.sent_uuid = "id-1", "id-2"
        view._awaiting_ids += [first, second]
        view._on_replayed_prompt({"isReplay": True, "uuid": "id-2", "message": {"content": "same"}})
        self.assertEqual((first.uuid, second.uuid), (None, "id-2"))
