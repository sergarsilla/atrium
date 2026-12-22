"""Drive the real `claude` CLI over its stream-json protocol (the same one the official IDE extension uses)."""

from __future__ import annotations

import json
import logging
import uuid
from collections import deque

from gi.repository import Gio, GLib, GObject

log = logging.getLogger(__name__)

PROTOCOL_ARGS = [
    "--output-format", "stream-json",
    "--input-format", "stream-json",
    "--verbose",
    "--include-partial-messages",
    "--permission-prompt-tool=stdio",
]
STOP_GRACE_MS = 500
KILL_AFTER_MS = 5000
STDERR_KEEP = 40


class ClaudeAgent(GObject.Object):
    __gsignals__ = {
        "ready": (GObject.SignalFlags.RUN_FIRST, None, (object,)),
        "event": (GObject.SignalFlags.RUN_FIRST, None, (object,)),
        "permission": (GObject.SignalFlags.RUN_FIRST, None, (object,)),
        "permission-cancelled": (GObject.SignalFlags.RUN_FIRST, None, (str,)),
        "exited": (GObject.SignalFlags.RUN_FIRST, None, (int, str)),
    }

    def __init__(self, claude: str, cwd: str, envv: list[str], session_args: list[str], extra_args: list[str]):
        super().__init__()
        self.argv = [claude, *PROTOCOL_ARGS, *session_args, *extra_args]
        self.cwd = cwd
        self.envv = envv
        self.process: Gio.Subprocess | None = None
        self.running = False
        self._stdin: Gio.OutputStream | None = None
        self._writes: deque[bytes] = deque()
        self._writing = False
        self._pending: dict[str, object] = {}
        self._stderr: deque[str] = deque(maxlen=STDERR_KEEP)
        self._cancellable = Gio.Cancellable()

    # ---- lifecycle ------------------------------------------------------

    def start(self) -> None:
        flags = (
            Gio.SubprocessFlags.STDIN_PIPE
            | Gio.SubprocessFlags.STDOUT_PIPE
            | Gio.SubprocessFlags.STDERR_PIPE
        )
        launcher = Gio.SubprocessLauncher.new(flags)
        launcher.set_cwd(self.cwd)
        launcher.set_environ(self.envv)
        log.debug("spawn %s in %s", self.argv, self.cwd)
        self.process = launcher.spawnv(self.argv)
        self.running = True
        self._stdin = self.process.get_stdin_pipe()
        stdout = Gio.DataInputStream.new(self.process.get_stdout_pipe())
        stdout.set_newline_type(Gio.DataStreamNewlineType.LF)
        stderr = Gio.DataInputStream.new(self.process.get_stderr_pipe())
        self._read_line(stdout, self._on_stdout)
        self._read_line(stderr, self._on_stderr)
        self.process.wait_async(None, self._on_exit)
        self.request("initialize", {}, lambda response: self.emit("ready", response or {}))

    def stop(self) -> None:
        if not self.process or not self.running:
            return
        try:
            self._stdin.close(None)
        except GLib.Error:
            pass
        process = self.process

        def force(sig):
            if self.running and process is self.process:
                process.send_signal(sig)
            return GLib.SOURCE_REMOVE

        # The CLI does not exit on end of input alone; SIGTERM is its orderly shutdown
        # (the transcript is written as it goes), SIGKILL only if it hangs.
        GLib.timeout_add(STOP_GRACE_MS, force, 15)
        GLib.timeout_add(KILL_AFTER_MS, force, 9)

    def _on_exit(self, process, result) -> None:
        try:
            process.wait_finish(result)
        except GLib.Error:
            pass
        self.running = False
        self._cancellable.cancel()
        code = process.get_exit_status() if process.get_if_exited() else -process.get_term_sig()
        self.emit("exited", code, "\n".join(self._stderr))

    # ---- reading --------------------------------------------------------

    def _read_line(self, stream: Gio.DataInputStream, handler) -> None:
        stream.read_line_async(GLib.PRIORITY_DEFAULT, self._cancellable, handler)

    def _on_stdout(self, stream, result) -> None:
        try:
            line, _length = stream.read_line_finish_utf8(result)
        except GLib.Error:
            return
        if line is None:
            return
        if line.strip():
            try:
                message = json.loads(line)
            except ValueError:
                log.debug("non-JSON stdout: %s", line[:200])
            else:
                if isinstance(message, dict):
                    self._dispatch(message)
        self._read_line(stream, self._on_stdout)

    def _on_stderr(self, stream, result) -> None:
        try:
            line, _length = stream.read_line_finish_utf8(result)
        except GLib.Error:
            return
        if line is None:
            return
        self._stderr.append(line)
        log.debug("stderr: %s", line)
        self._read_line(stream, self._on_stderr)

    def _dispatch(self, message: dict) -> None:
        kind = message.get("type")
        if kind == "control_response":
            response = message.get("response") or {}
            callback, on_error = self._pending.pop(response.get("request_id"), (None, None))
            if response.get("subtype") != "success" and callable(on_error):
                on_error(str(response.get("error") or "The request failed."))
            elif callable(callback):
                payload = response.get("response") if response.get("subtype") == "success" else None
                callback(payload)
            return
        if kind == "control_request":
            request = message.get("request") or {}
            if request.get("subtype") == "can_use_tool":
                self.emit("permission", message)
            else:
                self._reply_error(message.get("request_id"), f"Unsupported request: {request.get('subtype')}")
            return
        if kind == "control_cancel_request":
            self.emit("permission-cancelled", message.get("request_id") or "")
            return
        self.emit("event", message)

    # ---- writing --------------------------------------------------------

    def _send(self, payload: dict) -> None:
        if not self.running:
            return
        self._writes.append((json.dumps(payload, ensure_ascii=False) + "\n").encode())
        self._flush()

    def _flush(self) -> None:
        if self._writing or not self._writes or not self.running:
            return
        self._writing = True
        data = self._writes.popleft()
        self._stdin.write_all_async(data, GLib.PRIORITY_DEFAULT, None, self._on_written)

    def _on_written(self, stream, result) -> None:
        self._writing = False
        try:
            stream.write_all_finish(result)
        except GLib.Error as error:
            log.debug("write failed: %s", error.message)
            self._writes.clear()
            return
        self._flush()

    def request(self, subtype: str, payload: dict, callback=None, on_error=None) -> None:
        """callback(response or None); with on_error, failures go there as a message instead."""
        request_id = str(uuid.uuid4())
        self._pending[request_id] = (callback, on_error)
        self._send({"type": "control_request", "request_id": request_id, "request": {"subtype": subtype, **payload}})

    def _respond(self, request_id: str, response: dict) -> None:
        self._send({"type": "control_response", "response": {"subtype": "success", "request_id": request_id, "response": response}})

    def _reply_error(self, request_id: str | None, error: str) -> None:
        if request_id:
            self._send({"type": "control_response", "response": {"subtype": "error", "request_id": request_id, "error": error}})

    # ---- public API -----------------------------------------------------

    def send_prompt(self, content: list[dict], session_id: str, message_uuid: str | None = None) -> None:
        """message_uuid names the message, so a prompt still waiting in the CLI's queue can be cancelled."""
        payload = {
            "type": "user",
            "message": {"role": "user", "content": content},
            "parent_tool_use_id": None,
            "session_id": session_id,
        }
        if message_uuid:
            payload["uuid"] = message_uuid
        self._send(payload)

    def allow(self, request_id: str, updated_input: dict, updated_permissions: list | None = None) -> None:
        response = {"behavior": "allow", "updatedInput": updated_input}
        if updated_permissions:
            response["updatedPermissions"] = updated_permissions
        self._respond(request_id, response)

    def deny(self, request_id: str, message: str, interrupt: bool = False) -> None:
        self._respond(request_id, {"behavior": "deny", "message": message, "interrupt": interrupt})

    def interrupt(self) -> None:
        self.request("interrupt", {})

    def set_permission_mode(self, mode: str) -> None:
        self.request("set_permission_mode", {"mode": mode})

    def set_model(self, model: str | None) -> None:
        self.request("set_model", {"model": model})
