"""Terminal client for a persistent Ene worker."""

from __future__ import annotations

import json
import math
import shlex
import socket
import threading
import time
import uuid
from functools import partial
from pathlib import Path
from types import SimpleNamespace
from typing import Any, Callable

from prompt_toolkit.patch_stdout import patch_stdout

from ene.live import (
    ATTACH_WAIT_TIMEOUT,
    REQUEST_TIMEOUT,
    START_TIMEOUT,
    TERMINAL_PING_INTERVAL,
    LiveBusyError,
    LiveError,
    connect,
    recv_frame,
    resolve,
    send_frame,
)
from ene.plan import normalize_plan
from ene.terminal import SessionDetach, SessionKill, SessionSwitch, TerminalInput
from ene.ui import AgentConsole, ContextStatus, ResponseStream, ThinkingIndicator
from ene.utils.io import is_local_query, is_slash_command
from ene.utils.paths import get_ene_dir


ATTACH_RETRY_INTERVAL = 0.5

LOCAL_COMMANDS = {
    "detach": "Detach this terminal without stopping the session",
    "switch": "Detach and choose another live session",
    "new": "Detach and start a new live session (/new [name])",
    "clear": "Close the current session and start a new unnamed live session",
    "fork": "Fork at an earlier prompt or completed reply and switch to the new session",
}


class RemotePrompt(Exception):
    pass


def _valid_plan(value: Any) -> list[dict[str, str]]:
    """Plan steps from untrusted worker data."""
    plan = normalize_plan(value)
    return plan if isinstance(plan, list) else []


class LiveTerminal:
    def __init__(
        self,
        record: dict[str, Any],
        *,
        switch_picker: Callable[[], dict[str, Any] | None] | None = None,
        new_session: Callable[[str], dict[str, Any]] | None = None,
    ):
        self.record = record
        self.switch_picker = switch_picker
        self.new_session = new_session
        self.switch_record: dict[str, Any] | None = None
        self.new_record: dict[str, Any] | None = None
        self.follow_command_fork = False
        self.fork_runtime_id: str | None = None
        self.console = AgentConsole()
        self.sock: socket.socket | None = None
        self.send_lock = threading.Lock()
        self.action_lock = threading.Lock()
        self.action_waiters: dict[str, tuple[threading.Event, dict[str, Any]]] = {}
        self.stopped = threading.Event()
        self.detaching = threading.Event()
        self.operation_id: str | None = None
        self._prompt_lock = threading.Lock()
        self.prompt: dict[str, Any] | None = None
        self.pending: dict[str, Any] | None = None
        self.terminal: TerminalInput | None = None
        self.commands: dict[str, str] = {}
        self.instant_commands: set[str] = set()
        self.instant_listing_commands: set[str] = set()
        self.render_lock = threading.Lock()
        self.indicator: ThinkingIndicator | None = None
        self.response_stream: ResponseStream | None = None
        self.assistant_streamed = False
        self.thinking_streamed = False
        self.force_startup_panel = False
        self.conversation_id = ""

    def _show_attach_preamble(self, session: dict[str, Any]) -> None:
        """Show the logo panel for a new session or an explicit session switch."""
        startup = session.get("startup")
        show_startup = session.get("show_startup", not session.get("has_replay"))
        if isinstance(startup, dict) and (self.force_startup_panel or show_startup):
            self.console.startup_panel(**startup)

    def _send(self, message: dict[str, Any]) -> None:
        if self.sock is None:
            raise LiveError("Not attached")
        try:
            with self.send_lock:
                send_frame(self.sock, message)
        except LiveError:
            raise
        except OSError as exc:
            raise LiveError("Connection to the live session was lost") from exc

    def _request(self, message: dict[str, Any]) -> dict[str, Any]:
        """Send a state-changing action and wait for the worker to accept it."""
        request_id = uuid.uuid4().hex
        done = threading.Event()
        response: dict[str, Any] = {}
        with self.action_lock:
            self.action_waiters[request_id] = (done, response)
        try:
            self._send({**message, "request_id": request_id})
            timeout = REQUEST_TIMEOUT
            if message.get("type") == "fork_reply":
                timeout += START_TIMEOUT
            if not done.wait(timeout):
                raise LiveError("Live-session action timed out")
            return response
        finally:
            with self.action_lock:
                self.action_waiters.pop(request_id, None)

    def _attach(self) -> socket.socket:
        """Attach, waiting out an attachment left behind by a killed terminal.

        A force-closed terminal keeps the session reserved until the worker's
        heartbeat deadline expires, so an immediate reattach lands inside that
        window. Waiting turns a rejection that resolves itself into a short
        pause, while a terminal that really is attached elsewhere still
        reports the conflict once the wait runs out.

        A web attachment is held deliberately until the user detaches it in the
        browser, so that conflict is reported immediately instead of stalling.
        """
        deadline = time.monotonic() + ATTACH_WAIT_TIMEOUT
        waiting = False
        while True:
            try:
                return connect(self.record, "attach", client="terminal")
            except LiveBusyError as exc:
                if exc.owner == "web":
                    raise LiveBusyError(
                        "This session is attached in the web UI; "
                        "detach it there before attaching a terminal.",
                        "web",
                    ) from None
                if time.monotonic() >= deadline:
                    raise
                if not waiting:
                    waiting = True
                    self.console.system(
                        "Another terminal is attached; waiting for it to "
                        "release the session (Ctrl+C to stop waiting)."
                    )
                try:
                    time.sleep(ATTACH_RETRY_INTERVAL)
                except KeyboardInterrupt:
                    raise exc from None

    def run(self) -> tuple[str, str]:
        self.sock = self._attach()
        try:
            attached = recv_frame(self.sock)
            self.sock.settimeout(None)
        except (OSError, EOFError, ValueError, json.JSONDecodeError, LiveError) as exc:
            self.sock.close()
            raise LiveError("Could not attach to the live session") from exc
        session = attached.get("session", {})
        self.conversation_id = str(session.get("conversation_id", ""))
        operation_id = session.get("operation_id")
        self.operation_id = operation_id if isinstance(operation_id, str) else None
        pending = session.get("pending")
        self.pending = dict(pending) if isinstance(pending, dict) else None
        label = session.get("name") or str(session.get("runtime_id", ""))[:8]
        reattach_identifier = str(self.record.get("runtime_id") or session.get("runtime_id", ""))
        workspace = session.get("workspace") or self.record.get("workspace")
        self.commands.update(session.get("commands", {}))
        self.commands.update(LOCAL_COMMANDS)
        self.instant_commands.update(session.get("instant_commands", []))
        self.instant_listing_commands.update(
            session.get("instant_listing_commands", [])
        )
        self.terminal = TerminalInput(
            history_path=str(get_ene_dir(workspace) / "history"),
            work_dir=workspace,
            commands=self.commands,
            system_message=self.console.system,
            persistent=True,
            peer_runtime_id=(
                str(session.get("runtime_id", ""))
                if self.record.get("peer_api") == 2
                and self.record.get("runtime_id") == session.get("runtime_id")
                else ""
            ),
            title_name=str(session.get("name") or Path(workspace).name),
            session_label=str(session.get("name") or self.conversation_id),
        )
        self.terminal.set_runtime_state(
            cancel=self._cancel_operation,
            pending_text=lambda: self.pending.get("text") if self.pending else None,
            edit_pending=self._edit_pending,
            can_submit_while_pending=self._can_submit_while_pending,
        )
        self.console.interactive_input = True
        self.console.status_sink = self.terminal.set_status
        set_context_status = getattr(self.terminal, "set_context_status", None)
        self.console.context_status_sink = set_context_status
        context_status = session.get("context_status")
        if isinstance(context_status, dict) and set_context_status is not None:
            set_context_status(ContextStatus(
                int(context_status.get("context_tokens", 0)),
                int(context_status.get("context_limit", 0)),
                int(context_status.get("input_tokens", 0)),
                int(context_status.get("output_tokens", 0)),
                int(context_status.get("cached_tokens", 0)),
                model=str(context_status.get("model", "")),
            ))
        self.terminal.set_process_status(str(session.get("process_status", "")))
        plan = session.get("plan")
        if isinstance(plan, list):
            self.terminal.set_plan(_valid_plan(plan))
        self.terminal.set_busy(self.operation_id is not None)
        active_indicator = session.get("active_indicator")
        if isinstance(active_indicator, dict):
            self._event({"type": "thinking_start", "data": active_indicator})
        active_prompt = session.get("active_prompt")
        if isinstance(active_prompt, dict):
            self.prompt = active_prompt
        self._show_attach_preamble(session)
        self.console.system(
            f"Attached to '{label}'. Use /detach or Ctrl+D to detach; "
            "/switch or Ctrl+S to switch; Ctrl+K to kill."
        )
        reader = threading.Thread(target=self._read_loop, name="ene-live-reader", daemon=True)
        ping_thread = threading.Thread(
            target=self._ping_loop, name="ene-live-ping", daemon=True
        )
        try:
            with patch_stdout(raw=True):
                reader.start()
                ping_thread.start()
                draft = ""
                while not self.stopped.is_set():
                    self.terminal.set_busy(self.operation_id is not None)
                    if self.fork_runtime_id is not None:
                        runtime_id, self.fork_runtime_id = self.fork_runtime_id, None
                        try:
                            self.switch_record = resolve(runtime_id)
                        except LiveError as exc:
                            self.console.warn(f"Could not open fork {runtime_id}: {exc}")
                        else:
                            self._detach_from_worker()
                            self.terminal.clear_screen()
                            return "switch", ""
                    prompt = self.prompt
                    if prompt is not None:
                        self._answer_prompt(prompt)
                        continue
                    try:
                        text = self.terminal.prompt(
                            default=draft, pre_run=self._interrupt_pending
                        ).strip()
                        draft = ""
                    except RemotePrompt:
                        prompt = self.prompt
                        if prompt is not None:
                            self._answer_prompt(prompt)
                        continue
                    except SessionDetach:
                        self._detach_from_worker()
                        self._show_detached(str(reattach_identifier))
                        return "detach", ""
                    except SessionSwitch:
                        if not self._select_switch():
                            continue
                        self._detach_from_worker()
                        return "switch", ""
                    except SessionKill:
                        self._stop_worker()
                        self._show_session_stopped()
                        return "kill", ""
                    except (EOFError, KeyboardInterrupt):
                        if not self.stopped.is_set():
                            self._detach_from_worker()
                        return "disconnect", ""
                    if not text:
                        continue
                    parts = text.split(maxsplit=1)
                    command = parts[0].lower()
                    argument = parts[1] if len(parts) > 1 else ""
                    if command == "/detach":
                        self._detach_from_worker()
                        self._show_detached(str(reattach_identifier))
                        return "detach", ""
                    if command == "/switch":
                        if not self._select_switch():
                            continue
                        self._detach_from_worker()
                        return "switch", ""
                    if command in {"/exit", "/quit"}:
                        self._stop_worker()
                        self._show_session_stopped()
                        return "kill", ""
                    if command in {"/new", "/clear"}:
                        name = argument.strip() if command == "/new" else ""
                        if not self._start_new(name):
                            continue
                        if command == "/clear":
                            self._stop_worker()
                            self._show_session_stopped()
                        else:
                            self._detach_from_worker()
                        return "new", name
                    if command == "/fork":
                        explicit = argument.split(maxsplit=1)[:1] == ["--reply"]
                        if explicit or self.operation_id is not None or self.pending is not None:
                            self._fork_completed(argument)
                            continue
                        # Keep the idle command's prompt-boundary picker and editable draft.
                        self.follow_command_fork = True
                    try:
                        response = self._request({"type": "submit", "text": text})
                    except KeyboardInterrupt:
                        # The submission may already be queued; do not restore
                        # it as a draft and risk sending it twice.
                        self.console.warn("Stopped waiting for the session to respond.")
                        continue
                    except LiveError as exc:
                        # A timeout may still deliver the message; a lost
                        # connection ends the loop. Neither restores a draft.
                        self.console.warn(str(exc))
                        continue
                    if not response.get("ok"):
                        if command == "/fork":
                            self.follow_command_fork = False
                        self.console.warn(str(response.get("error", "Message was rejected")))
                        draft = text
            return "disconnect", ""
        finally:
            self.stopped.set()
            with self.render_lock:
                if self.indicator is not None:
                    self.indicator.__exit__(None, None, None)
                    self.indicator = None
                if self.response_stream is not None:
                    self.response_stream.close()
                    self.response_stream = None
            close_title = getattr(self.terminal, "close_title", None)
            if close_title is not None:
                close_title()
            self.console.interactive_input = False
            self.console.status_sink = None
            self.console.context_status_sink = None
            try:
                self.sock.close()
            except OSError:
                pass

    def _fork_completed(self, argument: str) -> None:
        """Pick a saved reply locally, without submitting to or prompting the parent."""
        words = argument.split(maxsplit=2)
        name = argument
        try:
            if words[:1] == ["--reply"]:
                try:
                    created_at = float(words[1])
                    if not 0 < created_at < math.inf:
                        raise ValueError
                except (IndexError, ValueError):
                    self.console.warn("Usage: /fork [--reply <time>] [name]")
                    return
                name = words[2] if len(words) > 2 else ""
            else:
                result = self._request({"type": "fork_choices"})
                if not result.get("ok"):
                    raise LiveError(str(result.get("error", "Could not list completed rounds")))
                # Distinct menu entries even if two replies have identical previews.
                choices = {
                    f"{i}. {choice['label']}": choice['created_at']
                    for i, choice in enumerate(result["choices"], 1)
                }
                if not choices:
                    self.console.system("No completed rounds to fork from.")
                    return
                answer = self.console.select_terminal("Fork through which reply?", list(choices))
                if answer is None:
                    return
                created_at = choices[answer]
            result = self._request({"type": "fork_reply", "created_at": created_at, "name": name})
            if not result.get("ok"):
                raise LiveError(str(result.get("error", "Fork failed")))
            self.fork_runtime_id = result["runtime_id"]
        except LiveError as exc:
            self.console.warn(str(exc))
        except KeyboardInterrupt:
            self.console.warn("Stopped waiting for the fork.")

    def _select_switch(self) -> bool:
        """Choose a replacement while keeping this attachment alive on cancel."""
        if self.switch_picker is None:
            return True
        try:
            self.switch_record = self.switch_picker()
        except KeyboardInterrupt:
            self.switch_record = None
        return self.switch_record is not None

    def _start_new(self, name: str) -> bool:
        """Start a replacement before leaving, so failure keeps this session."""
        if self.new_session is None:
            return True
        try:
            self.new_record = self.new_session(name)
        except LiveError as exc:
            self.console.warn(str(exc))
            return False
        except KeyboardInterrupt:
            # start_session terminates a worker interrupted during startup.
            self.console.warn("New session cancelled.")
            return False
        return True

    def _show_detached(self, identifier: str) -> None:
        self.console.system("Detached; the session is still running.")
        self.console.system(f"reattach with: ene attach {shlex.quote(identifier)}")

    def _show_session_stopped(self) -> None:
        self.console.system("Session stopped.")
        if self.conversation_id:
            self.console.system(f"resume with ene resume {self.conversation_id}")

    def _stop_worker(self) -> None:
        """Wait for shutdown so replay rendering cannot outlive the terminal."""
        self.detaching.set()
        self._send({"type": "kill"})
        self.stopped.wait()

    def _cancel_operation(self) -> None:
        """Cancel from a key binding, where an exception would end the editor."""
        try:
            self._send({"type": "cancel", "operation_id": self.operation_id})
        except LiveError as exc:
            self.console.warn(str(exc))

    def _ping_loop(self) -> None:
        """Heartbeat the attachment so a killed terminal cannot block the session.

        A force-killed shell can leave a half-open connection that the worker's
        recv() never notices. Sending periodic pings lets the worker release
        the attachment after a silence that exceeds its idle timeout.
        """
        try:
            while not self.stopped.is_set():
                self._send({"type": "ping"})
                self.stopped.wait(TERMINAL_PING_INTERVAL)
        except LiveError:
            # The reader loop reports the actual disconnect to the user.
            pass

    def _detach_from_worker(self) -> None:
        """Wait until the worker releases this attachment before reconnecting."""
        self.detaching.set()
        self._send({"type": "detach"})
        # The worker clears terminal_attached before closing the socket. Waiting
        # for the reader to observe that close prevents Ctrl+S from racing an
        # immediate reattach to the same session.
        self.stopped.wait()

    def _can_submit_while_pending(self, text: str) -> bool:
        """Instant commands run now; plain messages append to the pending one."""
        if self._is_instant_command(text):
            return True
        return bool(
            self.pending
            and self.pending.get("appendable")
            and not is_local_query(text.strip())
        )

    def _is_instant_command(self, text: str) -> bool:
        if not is_slash_command(text):
            return False
        parts = text.split(maxsplit=1)
        command = parts[0][1:].lower()
        if command in LOCAL_COMMANDS:
            return True
        if command not in self.commands:
            return True
        return command in self.instant_commands or (
            command in self.instant_listing_commands and len(parts) == 1
        )

    def _edit_pending(self) -> str | None:
        pending = self.pending
        if pending is None:
            return None
        try:
            response = self._request({
                "type": "withdraw_pending", "id": pending.get("id")
            })
        except LiveError as exc:
            response = {"ok": False, "error": str(exc)}
        if not response.get("ok"):
            self.console.warn(str(response.get(
                "error", "Pending message is no longer available"
            )))
            return None
        self.pending = None
        return str(pending.get("text", ""))

    def _read_loop(self) -> None:
        assert self.sock is not None
        try:
            while not self.stopped.is_set():
                message = recv_frame(self.sock)
                if message.get("type") == "event":
                    self._event(message.get("event", {}))
                elif message.get("type") == "action_result":
                    request_id = str(message.get("request_id", ""))
                    with self.action_lock:
                        waiter = self.action_waiters.get(request_id)
                    if waiter is not None:
                        done, response = waiter
                        response.update(message)
                        done.set()
        except (OSError, EOFError, ValueError, json.JSONDecodeError, LiveError):
            if not self.stopped.is_set() and not self.detaching.is_set():
                self.console.warn("Connection to the session was lost.")
            self.stopped.set()
            with self.action_lock:
                waiters = list(self.action_waiters.values())
            for done, response in waiters:
                response.update(ok=False, error="Connection to the session was lost")
                done.set()
            self._interrupt_editor(EOFError)

    def _interrupt_pending(self) -> None:
        """Close an editor that raced a remote prompt or disconnect."""
        if self.stopped.is_set():
            self._interrupt_editor(EOFError)
        elif self.prompt is not None or self.fork_runtime_id is not None:
            self._interrupt_editor(RemotePrompt)

    def _interrupt_editor(self, exception: type[BaseException]) -> None:
        terminal = self.terminal
        if terminal is None or not terminal.app.is_running:
            return
        app = terminal.app
        callback = partial(app.exit, exception=exception)
        loop = getattr(app, "loop", None)
        if loop is not None:
            loop.call_soon_threadsafe(callback)
        else:
            callback()

    def _event(self, event: dict[str, Any]) -> None:
        kind = event.get("type", "")
        data = event.get("data", {}) or {}
        if kind == "operation_start":
            self.operation_id = data.get("id")
        elif kind == "operation_end":
            if self.operation_id == data.get("id"):
                self.operation_id = None
        elif kind == "pending_set":
            self.pending = data
        elif kind == "pending_cleared":
            if self.pending and self.pending.get("id") == data.get("id"):
                self.pending = None
        elif kind == "session_forked" and self.follow_command_fork:
            self.follow_command_fork = False
            self.fork_runtime_id = data.get("runtime_id")
            self._interrupt_editor(RemotePrompt)
        elif kind == "prompt_open":
            with self._prompt_lock:
                self.prompt = data
            self._interrupt_editor(RemotePrompt)
        elif kind == "prompt_resolved":
            self._clear_matching_prompt(data)
        elif kind == "context_status" and self.terminal is not None:
            self.terminal.set_context_status(ContextStatus(
                int(data.get("context_tokens", 0)),
                int(data.get("context_limit", 0)),
                int(data.get("input_tokens", 0)),
                int(data.get("output_tokens", 0)),
                int(data.get("cached_tokens", 0)),
                model=str(data.get("model", "")),
            ))
        elif kind == "thinking_start":
            context = None
            if "context_tokens" in data:
                context = ContextStatus(
                    int(data.get("context_tokens", 0)),
                    int(data.get("context_limit", 0)),
                    int(data.get("input_tokens", 0)),
                    int(data.get("output_tokens", 0)),
                    int(data.get("cached_tokens", 0)),
                    model=str(data.get("model", "")),
                )
            if self.indicator is not None:
                self.indicator.__exit__(None, None, None)
            self.indicator = self.console.thinking(
                label=str(data.get("label", "Working")),
                status_suffix=context or str(data.get("suffix", "")),
                progress=bool(data.get("progress", False)),
                countdown=data.get("countdown"),
                initial_elapsed=max(
                    0.0, time.time() - float(data.get("started_at", time.time()))
                ),
                round_elapsed=data.get("round_elapsed"),
            )
            self.indicator.__enter__()
        elif kind == "thinking_update" and self.indicator is not None:
            if "suffix" in data:
                self.indicator.set_status_suffix(str(data.get("suffix", "")))
            tps = data.get("tps")
            if isinstance(tps, (int, float)) and not isinstance(tps, bool):
                self.indicator.set_output_rate(float(tps))
            ttft = data.get("ttft")
            if isinstance(ttft, (int, float)) and not isinstance(ttft, bool):
                self.indicator.set_first_token(float(ttft))
        elif kind == "thinking_stop" and self.indicator is not None:
            self.indicator.__exit__(None, None, None)
            self.indicator = None
        elif kind == "plan_update" and self.terminal is not None:
            self.terminal.set_plan(_valid_plan(data.get("plan")))
        elif kind == "process_status" and self.terminal is not None:
            self.terminal.set_process_status(str(data.get("text", "")))
        elif kind == "session_meta":
            conversation_id = data.get("conversation_id")
            if isinstance(conversation_id, str):
                self.conversation_id = conversation_id
            if self.terminal is not None:
                name = str(data.get("name") or data.get("title") or "session")
                self.terminal.set_title_name(name)
                self.terminal.set_session_label(str(data.get("name") or self.conversation_id))
        elif kind == "commands":
            self.commands.clear()
            self.commands.update(data.get("commands", {}))
            self.commands.update(LOCAL_COMMANDS)
        elif kind == "draft_set" and self.terminal is not None:
            self.terminal.restore_draft(str(data.get("text", "")))
        if self.terminal is not None:
            self.terminal.set_busy(self.operation_id is not None)
        at = event.get("timestamp")
        self._render(kind, data, at if isinstance(at, (int, float)) else None)

    def _answer_prompt(self, data: dict[str, Any]) -> None:
        kind = data.get("kind")
        if kind == "choice":
            answer = self.console.ask_choice_terminal(SimpleNamespace(
                message=str(data.get("message", "")),
                options=[
                    option for option in data.get("options", []) or []
                    if isinstance(option, dict) and isinstance(option.get("label"), str)
                ],
                multiple=bool(data.get("multiple")),
                allow_other=bool(data.get("allow_other")),
            ))
        elif kind == "select":
            answer = self.console.select_terminal(
                str(data.get("message", "")), list(data.get("choices", [])),
                default=data.get("default") or None,
            )
        else:
            answer = self.console.ask_text_terminal(
                str(data.get("message", "")), default=str(data.get("default", ""))
            )
        if answer is None:
            # The user cancelled the local picker (Ctrl+C or Ctrl+D). Tell the
            # worker to close the prompt; otherwise its round waits forever
            # and this loop re-asks the same prompt on every iteration.
            message = {"type": "prompt_cancel", "id": data.get("id")}
        else:
            message = {"type": "prompt_response", "id": data.get("id"), "answer": answer}
        try:
            self._send(message)
        except LiveError:
            # The reader reports the disconnect and stops the loop.
            pass
        self._clear_matching_prompt(data)

    def _clear_matching_prompt(self, data: dict[str, Any]) -> None:
        # The reader may already have opened the next prompt while we were sending.
        with self._prompt_lock:
            current = self.prompt
            if current is data or (
                current is not None and data.get("id") is not None and current.get("id") == data["id"]
            ):
                self.prompt = None

    def _render(self, kind: str, data: dict[str, Any], at: float | None = None) -> None:
        with self.render_lock:
            self._render_unlocked(kind, data, at)

    @staticmethod
    def _created_at(data: dict[str, Any], at: float | None) -> float | None:
        """The message's own time; an explicit null means it has none (an old
        session), while a worker that predates the field falls back to *at*."""
        if "created_at" not in data:
            return at
        value = data["created_at"]
        if isinstance(value, (int, float)) and not isinstance(value, bool):
            return float(value)
        return None

    def _render_unlocked(self, kind: str, data: dict[str, Any], at: float | None = None) -> None:
        text = str(data.get("text", ""))
        if kind == "rule":
            self.console.rule()
        elif kind == "user_message":
            inbox = data.get("inbox")
            kwargs: dict[str, Any] = {
                "source": str(data.get("source", "replay")),
                "steer": bool(data.get("steer", False)),
                "with_rule": False,
                "created_at": self._created_at(data, at),
            }
            if isinstance(inbox, dict):
                kwargs["inbox"] = inbox
            self.console.user_input(text, **kwargs)
        elif kind == "assistant_delta":
            if self.response_stream is None:
                self.response_stream = self.console.stream_response(show_thinking=True)
            model = data.get("model")
            self.response_stream.on_content(
                text, at=at, model=model if isinstance(model, str) else None
            )
            self.assistant_streamed = True
        elif kind == "assistant_message":
            if self.response_stream is not None:
                self.response_stream.close()
                self.response_stream = None
            else:
                model = data.get("model")
                self.console.response(
                    text,
                    created_at=self._created_at(data, at),
                    model=model if isinstance(model, str) else None,
                )
            self.assistant_streamed = False
        elif kind == "round_stats":
            self.console.round_summary(data)
        elif kind == "system":
            self.console.system(text)
        elif kind == "warning":
            self.console.warn(text)
        elif kind == "error":
            self.console.error(text)
        elif kind == "debug":
            self.console.debug(text)
        elif kind == "output":
            ansi = data.get("ansi")
            if data.get("markdown") is True:
                self.console.markdown(text)
            elif isinstance(ansi, str):
                self.console.stream_output(ansi, dim=False)
            else:
                self.console.print(text, markup=False)
        elif kind == "tool_start":
            self.console.tool(
                text, name=data.get("name"), primary=str(data.get("primary", "")),
                qualifiers=list(data.get("qualifiers", []) or []),
                call_id=data.get("call_id") or None,
            )
        elif kind == "tool_result":
            self.console.tool_result(
                text,
                bool(data.get("success", True)),
                call_id=data.get("call_id") or None,
                label=data.get("label") or None,
            )
        elif kind == "plan_update":
            self.console.plan_update(
                _valid_plan(data.get("plan")),
                str(data.get("explanation", "")) or None,
                replay=data.get("replay") is True,
            )
        elif kind == "diff":
            self.console.diff_edit(
                str(data.get("path", "")), str(data.get("old_text", "")),
                str(data.get("new_text", "")), data.get("line_num"),
                int(data.get("count", 1)), bool(data.get("success", True)),
            )
        elif kind == "thinking_delta":
            if self.response_stream is None:
                self.response_stream = self.console.stream_response(show_thinking=True)
            self.response_stream.on_thinking(text)
            self.thinking_streamed = True
        elif kind == "thinking":
            if not self.thinking_streamed:
                self.console.thinking_message(text)
            self.thinking_streamed = False
        elif kind == "timeline_reset":
            self.console.reset_timeline()
