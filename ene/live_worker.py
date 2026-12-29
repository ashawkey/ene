"""Detached worker process for a persistent Ene session."""

from __future__ import annotations

import json
import math
import os
import queue
import selectors
import signal
import socket
import sys
import threading
import time
import traceback
import uuid
from contextlib import contextmanager, nullcontext
from functools import partial
from pathlib import Path
from typing import Any, Callable

from ene.backend import LLMAgent
from ene.config import conf
from ene.live import (
    REQUEST_TIMEOUT,
    TERMINAL_IDLE_TIMEOUT,
    WORKER_API_KEY_ENV,
    LiveError,
    merge_indicator_update,
    read_record,
    recv_frame,
    record_path,
    reserve_switch,
    send_frame,
    start_session,
    unlink_record,
    update_identity,
    update_record,
    validate_name,
)
from ene.model_config import resolve_session_model
from ene.peers import accepts_peer, validate_message, validate_turns
from ene.replay import HiddenMessages, compact_replay, hidden_message
from ene.starred import sync_starred_metadata
from ene.tools.process_manager import format_process_status, process_status_snapshot
from ene.ui import AgentConsole
from ene.utils.io import AgentEvent, CancellationToken, EventHub, InputBroker, PromptBroker


ATTACH_EVENT_QUEUE_SIZE = 1000
# Hard deadline for each shutdown phase (agent cancellation, then save/close)
# before the watchdog force-exits a hung worker.
SHUTDOWN_PHASE_TIMEOUT = 15.0
# Longest last-user-message preview reported to session pickers.
PREVIEW_LIMIT = 160


def _wait_readable(sock: socket.socket, timeout: float) -> bool:
    """Wait for input without select()'s FD_SETSIZE limit on descriptor numbers."""
    with selectors.DefaultSelector() as selector:
        selector.register(sock, selectors.EVENT_READ)
        return bool(selector.select(timeout))


def _replay_events(events: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Replay direct conversation and fold tool/reasoning activity in place."""
    reset_index = next(
        (
            index
            for index in range(len(events) - 1, -1, -1)
            if events[index].get("type") == "timeline_reset"
        ),
        -1,
    )
    events = events[reset_index + 1:]
    visible_types = {
        "user_message", "assistant_message", "system", "warning", "error", "debug",
        "output", "tool_start", "tool_result", "diff", "thinking",
    }
    selected = compact_replay(
        events,
        is_user=lambda event: event.get("type") == "user_message",
        is_assistant=lambda event: event.get("type") == "assistant_message",
        has_text=lambda event: bool(str((event.get("data") or {}).get("text", "")).strip()),
        is_visible=lambda event: event.get("type") in visible_types,
    )

    # A snapshot taken during streaming has no consolidated assistant message
    # yet. Preserve its deltas so live deltas can continue from the exact prefix
    # instead of attaching halfway through the response.
    last_assistant_index = next(
        (
            index
            for index in range(len(events) - 1, -1, -1)
            if events[index].get("type") == "assistant_message"
        ),
        -1,
    )
    selected.extend(
        event
        for event in events[last_assistant_index + 1:]
        if event.get("type") in {"assistant_delta", "thinking_delta"}
    )

    replay: list[dict[str, Any]] = []
    for item in selected:
        if isinstance(item, HiddenMessages):
            replay.append({
                "seq": 0,
                "type": "system",
                "data": {"text": hidden_message(item.count), "source": "replay", "command": False},
            })
        else:
            replay.append(item)
    return replay


def _active_indicator(events: list[dict[str, Any]]) -> dict[str, Any] | None:
    """Return the latest indicator only when it has not subsequently stopped."""
    for index in range(len(events) - 1, -1, -1):
        event = events[index]
        kind = event.get("type")
        if kind == "thinking_stop":
            return None
        if kind == "thinking_start":
            active = dict(event.get("data") or {})
            for later in events[index + 1:]:
                if later.get("type") == "thinking_update":
                    merge_indicator_update(active, later.get("data") or {})
            return active
    return None


class Worker:
    def __init__(self, record: dict[str, Any]):
        self.record = record
        self.runtime_id = str(record["runtime_id"])
        self.token = str(record["token"])
        self.stop_event = threading.Event()
        self.terminal_lock = threading.Lock()
        self.terminal_attached = False
        # Which client kind owns the single attachment slot ("terminal" or
        # "web"), so a rejected attach can name the current owner.
        self.attachment_owner = ""
        self.connections: set[socket.socket] = set()
        self.connections_lock = threading.Lock()
        # Direct conversation must survive any amount of bounded tool/thinking
        # activity so a later attachment can always reconstruct the transcript.
        self.events = EventHub(max_events=10000, keep_transcript=True)
        self.inputs = InputBroker(self.events)
        self.prompts = PromptBroker(self.events)
        self.cancellation = CancellationToken(self.events, self.prompts)
        # Generation/slot operations take this condition before terminal_lock
        # or a broker lock. Never hold it across socket I/O or agent commands.
        # A process stop admitted here pins the outgoing identity until its
        # bounded stop completes; transitions close admission before draining.
        self._peer_lock = threading.Condition()
        self._share_stops = 0
        self._process_stop_busy = False  # one helper per worker, even across reattachments
        self._attachment_sock: socket.socket | None = None
        self._ending = False
        # An admitted hello binds to this generation; None closes admission.
        self._peer_generation: object | None = object()
        # Unlike the runtime id, this never survives an in-place conversation
        # switch (even away and back while the Hub is detached).
        self._share_epoch = uuid.uuid4().hex
        self._track_inbox_lock = threading.Lock()
        self._state_lock = threading.Lock()
        self._state = "done"
        created_at = record.get("created_at")
        self._state_changed_at = float(
            created_at if created_at is not None else time.time()
        )
        self._state_busy = False
        self._state_pending = False
        self._state_inbox = False
        self._state_prompt = False
        # Processes that can still notify, and silent processes.
        self._state_watchers = 0
        self._state_background = 0
        self._active_indicator: dict[str, Any] | None = None
        self._last_user_message = ""
        self.events.add_listener(self._track_state)
        self.inputs.add_listener(self._track_inbox)
        self.agent: LLMAgent | None = None
        self.server: socket.socket | None = None
        self._shutdown_lock = threading.Lock()
        self._shutdown_started = False
        self._shutdown_deadline = 0.0
        self._shutdown_done = threading.Event()

    def _request_stop(self) -> None:
        """Cancel active work and disconnect clients before worker shutdown."""
        with self._shutdown_lock:
            first_request = not self._shutdown_started
            self._shutdown_started = True
            if first_request:
                try:
                    self.record = update_record(
                        self.runtime_id, status="stopping", stopping_at=time.time()
                    )
                except Exception:
                    pass
        self.stop_event.set()
        self.cancellation.cancel()
        prompt = self.prompts.active
        if prompt is not None:
            self.prompts.cancel(prompt.id, source="shutdown")
        agent = self.agent
        if agent is not None:
            try:
                agent.provider.cancel()
            except Exception:
                pass
            try:
                agent._cancel_compaction_provider()
            except Exception:
                pass
        server = self.server
        if server is not None:
            try:
                server.close()
            except OSError:
                pass
        with self.connections_lock:
            connections = list(self.connections)
        for connection in connections:
            try:
                connection.shutdown(socket.SHUT_RDWR)
            except OSError:
                pass
            try:
                connection.close()
            except OSError:
                pass
        if first_request:
            self._extend_shutdown_deadline()
            threading.Thread(
                target=self._force_exit_after_timeout,
                name="ene-live-shutdown-watchdog",
                daemon=True,
            ).start()

    def _extend_shutdown_deadline(self) -> None:
        """Start a fresh watchdog phase once shutdown has made progress."""
        self._shutdown_deadline = time.monotonic() + SHUTDOWN_PHASE_TIMEOUT

    def _force_exit_after_timeout(self) -> None:
        """Ensure an uninterruptible provider/tool call cannot orphan the worker.

        Exits only when a shutdown phase overruns its deadline, or when a
        lingering non-daemon thread keeps the process alive after cleanup.
        """
        while True:
            remaining = self._shutdown_deadline - time.monotonic()
            if remaining <= 0:
                os._exit(0 if self._shutdown_done.is_set() else 1)
                return
            time.sleep(min(remaining, 0.5))

    def _seed_last_user_message(self) -> None:
        """Show a resumed conversation's last request before any new one runs."""
        agent = self.agent
        if agent is None:
            return
        try:
            messages = agent.context.get(include_system=False)
        except Exception:
            return
        for message in reversed(messages):
            if message.is_user_input:
                text = " ".join(message.display.split())
                with self._state_lock:
                    self._last_user_message = text[:PREVIEW_LIMIT]
                return

    def _track_state(self, event: AgentEvent) -> None:
        """Record live UI state and exact discovery-state transition times."""
        if event.type == "user_message":
            # Kept for session pickers, which show it when a session is unnamed.
            text = str((event.data or {}).get("text", ""))
            with self._state_lock:
                self._last_user_message = " ".join(text.split())[:PREVIEW_LIMIT]
            return
        with self._state_lock:
            if event.type == "timeline_reset":
                self._last_user_message = ""
                self._active_indicator = None
                return
            if event.type == "thinking_start":
                self._active_indicator = dict(event.data or {})
                return
            if event.type == "thinking_update":
                if self._active_indicator is not None:
                    merge_indicator_update(self._active_indicator, event.data or {})
                return
            if event.type == "thinking_stop":
                self._active_indicator = None
                return
            if event.type == "operation_start":
                self._state_busy = True
            elif event.type == "operation_end":
                self._state_busy = False
            elif event.type == "pending_set":
                self._state_pending = True
            elif event.type == "pending_cleared":
                self._state_pending = False
            elif event.type == "prompt_open":
                self._state_prompt = True
            elif event.type == "prompt_resolved":
                self._state_prompt = False
            elif event.type == "background_status":
                data = event.data or {}
                self._state_watchers = int(data.get("watchers", 0))
                self._state_background = int(data.get("background", 0))
            else:
                return
            self._update_state_locked(event.timestamp)

    def _track_inbox(self) -> None:
        """Queued notifications keep an idle session waiting until delivered."""
        # Broker callbacks run after releasing its lock. Serialize sampling and
        # publication so a late producer callback cannot undo a concurrent clear.
        with self._track_inbox_lock:
            queued = self.inputs.inbox_size > 0
            with self._state_lock:
                if queued != self._state_inbox:
                    self._state_inbox = queued
                    self._update_state_locked(time.time())

    @staticmethod
    def _derive_state(
        busy: bool, pending: bool, inbox: bool, watchers: int, background: int = 0,
        *, prompt: bool = False,
    ) -> str:
        """Session state shown by pickers and the web UI.

        ``input``: an agent question waits for the user's answer.
        ``working``: a round (model call or command) is running.
        ``waiting``: nothing runs in the foreground, but background processes
        are still running, or queued input will start a round on its own.
        ``done``: idle, waiting for the user.
        """
        if prompt:
            return "input"
        if busy:
            return "working"
        if pending or inbox or watchers or background:
            return "waiting"
        return "done"

    def _update_state_locked(self, timestamp: float) -> None:
        state = self._derive_state(
            self._state_busy, self._state_pending, self._state_inbox,
            self._state_watchers, self._state_background,
            prompt=self._state_prompt,
        )
        if state != self._state:
            self._state = state
            self._state_changed_at = timestamp

    def _status(self) -> dict[str, Any]:
        epoch = getattr(self, "_share_epoch", "")
        agent = self.agent
        operation_id = self.cancellation.operation_id
        submission = self.inputs.submission
        lock = getattr(self, "_state_lock", None)
        watchers = background = 0
        if lock is None:
            active_indicator = None
            state = self._derive_state(
                operation_id is not None, submission is not None,
                bool(getattr(self.inputs, "inbox_size", 0)), 0,
                prompt=self.prompts.active is not None,
            )
            changed_at = float(self.record.get("created_at", 0))
        else:
            with lock:
                state, changed_at = self._state, self._state_changed_at
                watchers = self._state_watchers
                background = self._state_background
                indicator = getattr(self, "_active_indicator", None)
                active_indicator = dict(indicator) if indicator is not None else None
        status = {
            "runtime_id": self.runtime_id,
            "name": self.record.get("name", ""),
            "conversation_id": self.record.get("conversation_id", getattr(agent, "_session_id", "")),
            "workspace": self.record["workspace"],
            "model": self.record.get("model", ""),
            "attached": self.terminal_attached,
            "attached_by": self.attachment_owner,
            "last_user_message": getattr(self, "_last_user_message", ""),
            "busy": operation_id is not None,
            "operation_id": operation_id,
            "needs_attention": state in ("done", "input"),
            "watchers": watchers,
            "background": background,
            "state_changed_at": changed_at,
            "created_at": self.record.get("created_at", 0),
        }
        if operation_id is not None and active_indicator is not None:
            status["active_indicator"] = active_indicator
        if submission is not None:
            status["pending"] = {
                "id": submission.id,
                "text": submission.text,
                "source": submission.source,
                "action_id": submission.action_id,
                "steer": submission.steer,
                "ready_at": submission.ready_at_wall,
                "appendable": submission.appendable,
            }
        prompt = self.prompts.active
        if prompt is not None:
            status["active_prompt"] = prompt.event_data()
        status["awaiting_input"] = prompt is not None
        if agent is not None:
            status["startup"] = agent._startup_details()
            status["commands"] = agent._slash_command_help()
            status["instant_commands"] = sorted(agent.INSTANT_COMMANDS)
            status["instant_listing_commands"] = sorted(
                agent.INSTANT_LISTING_COMMANDS
            )
            process_counts = agent.tool_executor.process_counts()
            status["plan"] = list(getattr(agent.tool_executor, "plan", []))
            process_activity = agent.tool_executor.process_activity()
            status["process_status"] = format_process_status(
                *process_counts, process_activity,
            )
            status["processes"] = process_status_snapshot(
                *process_counts, process_activity,
            )
            # Per-round statistics, including rounds restored from history.
            round_history = getattr(agent, "round_history", None)
            if isinstance(round_history, list):
                status["rounds"] = round_history
            active_round = getattr(agent, "active_round", None)
            if callable(active_round) and operation_id is not None:
                status["active_round"] = active_round()
            get_context_status = getattr(agent, "_status_suffix", None)
            if get_context_status is not None:
                status["context_status"] = get_context_status().event_data()
        # A switch racing this snapshot may have mixed old and new fields.
        status["share_epoch"] = epoch if epoch == getattr(self, "_share_epoch", "") else ""
        status["share_mutations_v1"] = True
        return status

    def _make_agent(self) -> LLMAgent:
        options = dict(self.record.get("options", {}))
        api_key = os.environ.pop(WORKER_API_KEY_ENV, None)
        # Kept in memory only, so a fork can start with the same credentials.
        self._api_key = api_key
        if api_key is not None:
            options["api_key"] = api_key
        try:
            model_options = resolve_session_model(options, conf)
        except ValueError as exc:
            raise LiveError(str(exc)) from exc
        console = AgentConsole(events=self.events, render_terminal=False)
        return LLMAgent(
            **model_options,
            verbose=bool(options.get("verbose")),
            stream=bool(options.get("stream", True)),
            persona=options.get("persona") or "",
            console=console,
            events=self.events,
            input_broker=self.inputs,
            prompt_broker=self.prompts,
            cancellation=self.cancellation,
            terminal_prompts=False,
            session_name=str(self.record.get("name", "")),
            work_dir=self.record["workspace"],
        )

    def start(self) -> None:
        # Progress markers let a launcher that times out say where startup stalled.
        update_record(self.runtime_id, startup_stage="creating the agent")
        self.agent = self._make_agent()
        self.agent._validate_session_name = validate_name
        update_record(self.runtime_id, startup_stage="initializing the session")
        resume = self.record.get("options", {}).get("resume")
        if resume:
            if not self.agent.load_session(resume):
                raise LiveError(f"Could not resume session: {resume}")
        self.agent._initialize_chat_session(resume)
        self.agent._refresh_slash_commands()
        self._seed_last_user_message()
        self.agent._session_switch_guard = self._session_switch_guard
        self.agent._session_picker_guard = self._session_picker_guard
        self.agent._session_redraw_guard = self._session_redraw_guard
        self.agent._session_name_changed = self._session_name_changed
        self.agent._model_changed = self._model_changed
        self.agent._fork_launcher = self._launch_fork
        # A forked session places its fork-point prompt in the first
        # attached editor.
        draft = self.record.get("options", {}).get("draft")
        self._initial_draft = draft if isinstance(draft, str) and draft else None
        self._draft_conversation = self.agent._session_id
        self.record = update_identity(
            self.runtime_id,
            name=self.agent.session_name,
            workspace=self.record["workspace"],
            conversation_id=self.agent._session_id,
        )
        self.record = update_record(
            self.runtime_id,
            model=self.agent.model_alias or self.agent.model,
        )
        server = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        server.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        server.bind(("127.0.0.1", 0))
        server.listen()
        server.settimeout(0.5)
        self.server = server
        self.record = update_record(
            self.runtime_id, status="ready", port=server.getsockname()[1], pid=os.getpid(),
            peer_inbox=True, peer_api=2,
        )
        # One worker hosts one addressable inbox. In-process subagents have
        # independent executors and must never inherit this identity by PID.
        self.agent.tool_executor.peer_runtime_id = self.runtime_id
        self.agent.presence.update(runtime_id=self.runtime_id)
        self.agent.presence.publish()  # Visible to /agents before the first (or resumed) round.
        agent_thread = threading.Thread(
            target=self.agent.run_headless_loop,
            args=(self.stop_event,),
            name="ene-agent",
        )
        agent_thread.start()
        try:
            while not self.stop_event.is_set():
                try:
                    client, _ = server.accept()
                except socket.timeout:
                    continue
                thread = threading.Thread(target=self._handle, args=(client,), daemon=True)
                thread.start()
        finally:
            self._request_stop()
            self._finish_agent(agent_thread)
            self._cleanup_record()
            self._shutdown_done.set()

    def _finish_agent(self, agent_thread: threading.Thread) -> None:
        """Wait for cancellation to settle, then persist and close the agent.

        The shutdown watchdog is the hard deadline. Returning from the worker's
        main thread while the daemonized agent thread was still active used to
        discard its final context update and round save.
        """
        agent_thread.join()
        assert self.agent is not None
        # Cancellation settled; give save and process cleanup their own budget.
        self._extend_shutdown_deadline()
        try:
            try:
                self.agent.save_session(self.agent._session_id)
            except Exception:
                pass
        finally:
            self.agent.close()

    def _invalidate_shares(self) -> None:
        # Ordered before the first restore, replay or cleanup event.
        # _session_changed is too late: load_session has already replayed.
        with self._peer_lock:
            self.inputs.retire_shared_input()
            self._share_epoch = ""
            self.events.publish("share_boundary")
            self._peer_lock.wait_for(lambda: self._share_stops == 0)

    def _shares_ready_locked(self) -> None:
        if self._ending or self.stop_event.is_set():
            return
        self._share_epoch = uuid.uuid4().hex
        self.events.publish(
            "share_ready", share_epoch=self._share_epoch,
            conversation_id=self.record.get("conversation_id", ""), name=self.record.get("name", ""),
        )

    @contextmanager
    def _session_picker_guard(self):
        # No target to reserve yet. Invalidate before even the prompt frame;
        # cancellation permits NEW shares only, never reuse the outgoing key.
        with self._peer_lock:
            generation = self._peer_generation if self._share_epoch else None
            self._invalidate_shares()
        yield
        with self._peer_lock:
            if generation is not None and self._peer_generation is generation:
                self._shares_ready_locked()

    # Like a cancelled picker, a completed same-conversation redraw can be
    # re-shared. On exception a partial redraw must stay closed.
    _session_redraw_guard = _session_picker_guard

    @contextmanager
    def _session_switch_guard(self, target: str):
        # The agent owns the identity mutation. Keep the peer mutex free so
        # notifications fail promptly throughout cleanup and possible rollback.
        outgoing = self.agent._session_id
        with self._peer_lock:
            stopping = self._ending or self.stop_event.is_set()
            was_ready = self._peer_generation is not None
            share_ready = bool(self._share_epoch)
            if not stopping:
                self._peer_generation = None
                self._invalidate_shares()
        if stopping:
            yield False
            return
        ready = was_ready
        completed = False
        try:
            try:
                reserve_switch(self.runtime_id, outgoing, target)
            except LiveError as exc:
                self.agent.console.error(str(exc))
                yield False
                return
            ready = False
            try:
                yield True
                completed = True
            finally:
                # Even if cleanup failed *after* adoption, the installed store
                # determines which ID must stay reserved for subsequent saves.
                if self.agent._session_id != outgoing:
                    # Even a later switch BACK cannot resurrect an unconsumed
                    # fork-point draft from the original adoption.
                    with self._peer_lock:
                        self._initial_draft = None
                self._session_changed(self.agent._session_id, self.agent.session_name)
                adopted = self.agent._session_id != outgoing
                ready = completed if adopted else was_ready
                # Peer inbox identity alone does not certify a coherent replay
                # after an exception, even when the saved ID was rolled back.
                share_ready = completed and (adopted or share_ready)
        finally:
            # Failed finalization keeps admission closed and both claims held.
            with self._peer_lock:
                store = self.agent._session_store
                if (ready and store is not None
                        and store.session_id == self.agent._session_id == self.record.get("conversation_id")
                        and self.agent.session_name == self.record.get("name", "")):
                    self._peer_generation = object()
                    if share_ready:
                        self._shares_ready_locked()

    def _session_changed(self, conversation_id: str, name: str) -> None:
        assert self.agent is not None
        self.record = update_identity(
            self.runtime_id,
            name=name,
            workspace=self.record["workspace"],
            conversation_id=conversation_id,
            finish_switch=True,
        )
        self._publish_session_name(name)

    def _session_name_changed(self, name: str) -> str:
        assert self.agent is not None
        self.record = update_identity(
            self.runtime_id,
            name=name,
            workspace=self.record["workspace"],
            conversation_id=self.agent._session_id,
        )
        try:
            sync_starred_metadata(
                self.record["workspace"], self.agent._session_id, name=name
            )
        except Exception:
            pass
        self._publish_session_name(name)
        return name

    def _launch_fork(
        self, conversation_id: str, name: str, draft: str, *, announce: bool = True,
    ) -> str:
        """Start a saved fork as a separate live session; return its handle.

        The new worker inherits this session's launch options, current model,
        and reasoning effort. ``session_forked`` lets an attached web hub open
        the new session; it is not replayed, so a later attach never repeats it.
        """
        assert self.agent is not None
        options = dict(self.record.get("options", {}))
        options.pop("draft", None)
        if options.get("base_url") is None:
            options["model"] = self.agent.model_alias or options.get("model", "")
        options["reasoning_effort"] = self.agent.reasoning_effort
        options["resume"] = conversation_id
        if draft:
            options["draft"] = draft
        api_key = getattr(self, "_api_key", None)
        if api_key is not None:
            options["api_key"] = api_key
        record = start_session(
            name=name, workspace=self.record["workspace"], options=options
        )
        runtime_id = str(record["runtime_id"])
        if not announce:
            return runtime_id
        self.events.publish(
            "session_forked",
            runtime_id=runtime_id,
            name=name,
            conversation_id=conversation_id,
        )
        # The attachment hint must remain unambiguous even when names repeat.
        return runtime_id

    def _model_changed(self, model: str) -> None:
        """Record a `/model` switch so session listings show the new model."""
        self.record = update_record(self.runtime_id, model=model)
        options = (
            self.record.get("options")
            if isinstance(self.record.get("options"), dict)
            else {}
        )
        agent = getattr(self, "agent", None)
        if options.get("base_url") is None and agent is not None:
            try:
                sync_starred_metadata(
                    self.record["workspace"],
                    agent._session_id,
                    model=agent.model_alias or "",
                )
            except Exception:
                pass
        self.events.publish("model_changed", model=model)

    def _publish_session_name(self, name: str) -> None:
        assert self.agent is not None
        title = name or Path(self.record["workspace"]).name
        self.events.publish(
            "session_meta",
            name=name,
            title=title,
            conversation_id=self.record["conversation_id"],
        )

    def _cleanup_record(self) -> None:
        """Remove this worker's registry entry without deleting a replacement."""
        path = record_path(self.runtime_id)
        current = read_record(path)
        if current is not None and current.get("token") == self.token:
            unlink_record(path)

    def _share_current_locked(self, epoch: object) -> bool:
        return (isinstance(epoch, str) and bool(epoch.strip()) and epoch == self._share_epoch
                and not self._ending and not self.stop_event.is_set())

    def _take_attachment_locked(self, sock: socket.socket, client: str) -> dict[str, Any]:
        if self.stop_event.is_set() or getattr(self, "_ending", False):
            return {"ok": False, "error": "Session stopping"}
        if self.terminal_attached:
            owner = self.attachment_owner or "terminal"
            return {
                "ok": False, "code": "attached", "owner": owner,
                "error": ("This session is attached in the web UI" if owner == "web"
                          else "Another terminal is already attached"),
            }
        self.terminal_attached = True
        self.attachment_owner = client
        self._attachment_sock = sock
        return {"ok": True}

    def _release_attachment_locked(self, sock: socket.socket) -> None:
        if self._attachment_sock is sock:
            self.terminal_attached = False
            self.attachment_owner = ""
            self._attachment_sock = None

    def _handle(self, sock: socket.socket) -> None:
        with self.connections_lock:
            self.connections.add(sock)
        attached = False
        try:
            # A client that connects and then dies without speaking would
            # otherwise park this thread on recv() for the worker's lifetime.
            if not _wait_readable(sock, REQUEST_TIMEOUT):
                return
            hello = recv_frame(sock)
            if hello.get("token") != self.token:
                send_frame(sock, {"ok": False, "error": "Forbidden"})
                return
            kind = hello.get("type")
            if kind == "status":
                send_frame(sock, {"ok": True})
                send_frame(sock, {"type": "status", "session": self._status()})
                return
            if kind == "share_end":
                with self._peer_lock, self.terminal_lock:
                    if not self._share_current_locked(hello.get("share_epoch")):
                        reply = {"ok": False, "error": "Share no longer valid."}
                    elif self.terminal_attached:
                        # Only the holder of an existing Hub socket may end its
                        # attached worker; a detached link cannot take that slot.
                        reply = {"ok": False, "error": "A client is attached."}
                    else:
                        # Commit stop at the epoch check. No switch or new
                        # attachment can slip in during the acknowledgement.
                        self._ending = True
                        reply = {"ok": True}
                try:
                    send_frame(sock, reply)
                    if reply["ok"]:
                        send_frame(sock, {"type": "stopping"})
                finally:
                    if reply["ok"]:
                        self._request_stop()
                return
            if kind == "kill":
                send_frame(sock, {"ok": True})
                send_frame(sock, {"type": "stopping"})
                self._request_stop()
                return
            if kind == "peer":
                self._handle_peer(sock, hello)
                return
            if kind == "notify":
                text, source = hello.get("text"), hello.get("source")
                label = source.strip() if isinstance(source, str) else ""
                try:
                    accepted = self._enqueue_notification(
                        text if isinstance(text, str) else "", f"notify:{label}" if label else "notify",
                        self._peer_generation, self.record,
                    )
                except ValueError as exc:
                    send_frame(sock, {"ok": False, "error": str(exc)})
                    return
                send_frame(sock, {"ok": True} if accepted else {"ok": False, "error": "Session unavailable"})
                return
            if kind not in ("attach", "share_attach"):
                send_frame(sock, {"ok": False, "error": "Unknown request"})
                return
            if kind == "share_attach":
                with self._peer_lock, self.terminal_lock:
                    if self._share_current_locked(hello.get("share_epoch")):
                        reply = self._take_attachment_locked(sock, "web")
                    else:
                        reply = {"ok": False, "error": "Share no longer valid."}
            else:
                client = "web" if hello.get("client") == "web" else "terminal"
                with self.terminal_lock:
                    reply = self._take_attachment_locked(sock, client)
            attached = reply["ok"]
            send_frame(sock, reply)
            if not attached:
                return
            self._serve_terminal(sock, replay_history=bool(hello.get("replay", True)))
        except (OSError, EOFError, ValueError, LiveError, json.JSONDecodeError):
            pass
        finally:
            if attached:
                with self.terminal_lock:
                    self._release_attachment_locked(sock)
            with self.connections_lock:
                self.connections.discard(sock)
            try:
                sock.close()
            except OSError:
                pass

    def _handle_peer(self, sock: socket.socket, hello: dict[str, Any]) -> None:
        with self._peer_lock:
            generation, record = self._peer_generation, self.record
        if generation is None or self.stop_event.is_set() or not accepts_peer(record, hello):
            send_frame(sock, {"ok": False, "error": "Peer unavailable"})
            return
        # New requests confirm both address and action. Legacy callers only
        # have the worktree-scoped deliver/probe protocol, never history.
        action = hello.get("action", "notify" if hello.get("deliver") else "state")
        send_frame(sock, {"ok": True, "peer_id": self.runtime_id, "action": action})
        expected_name = hello.get("expected_name")  # Only legacy name-addressed clients set this.
        if action == "recent":
            send_frame(sock, self._peer_recent(
                hello.get("turns"), record, generation=generation, expected_name=expected_name,
            ))
            return
        if action == "state":
            # Expose only the activity label, never prompts, plans or history.
            with self._state_lock:
                state = self._state
            send_frame(sock, {"state": state})
            return
        sock.settimeout(REQUEST_TIMEOUT)
        message = recv_frame(sock)
        if message.get("type") != "peer_message":
            send_frame(sock, {"ok": False, "error": "Peer unavailable"})
            return
        try:
            text = validate_message(message.get("text"))
            # The registry and connection authenticate within one OS account;
            # they do not attest which worker owns the sending end of this socket.
            source = f"peer (self-reported):#{hello['sender_id']}"
            current = self._enqueue_notification(text, source, generation, record, expected_name)
        except (LiveError, ValueError):
            send_frame(sock, {"ok": False, "error": "Invalid peer message"})
            return
        send_frame(sock, {"ok": True} if current else {"ok": False, "error": "Peer unavailable"})

    def _enqueue_notification(
        self, text: str, source: str, generation: object | None, record: dict[str, Any],
        expected_name: str | None = None,
    ) -> bool:
        with self._peer_lock:
            if not self._peer_session_current(generation, record, expected_name):
                return False
            self.inputs.post_event(text, source)
            return True

    def _peer_session_current(
        self, generation: object | None, record: dict[str, Any], expected_name: str | None,
    ) -> bool:
        """Called under _peer_lock. A rename alone doesn't change a UUID address."""
        session_id = getattr(self.agent, "_session_id", None)
        store = getattr(self.agent, "_session_store", None)
        return (
            generation is not None and generation is self._peer_generation
            and not self.stop_event.is_set()
            and (expected_name is None or expected_name == self.record.get("name"))
            and bool(session_id) and record.get("conversation_id", session_id) == session_id
            and self.record.get("conversation_id", session_id) == session_id
            and (store is None or store.session_id == session_id)
        )

    def _peer_recent(
        self, turns: object, record: dict[str, Any], *, generation: object | None = None,
        expected_name: str | None = None,
    ) -> dict[str, Any]:
        """Read only the active store's bounded projection, never attach or post an event."""
        try:
            count = validate_turns(turns)
            with self._peer_lock:
                if generation is None:
                    generation = self._peer_generation
                if not self._peer_session_current(generation, record, expected_name):
                    raise LiveError("Session switching")
                agent = self.agent
                store = agent._session_store
                revision = agent._session_revision_id
                if store is None or revision is None:
                    return {"ok": True, "rounds": []}
            rounds = store.recent_peer_turns(count, revision_id=revision)
            with self._peer_lock:
                if (not self._peer_session_current(generation, record, expected_name) or self.agent is not agent
                        or agent._session_store is not store or agent._session_revision_id != revision):
                    raise LiveError("Session switching")
            return {"ok": True, "rounds": rounds}
        except Exception:
            # Do not quote file errors or conversation data on the wire.
            return {"ok": False, "error": "Peer history unavailable"}

    def _fork_action(self, action: dict[str, Any]) -> dict[str, Any]:
        agent = self.agent
        if agent is None:
            return {"ok": False, "error": "The session is not ready."}
        try:
            if action["type"] == "fork_choices":
                return {"ok": True, "choices": agent.fork_choices()}
            created_at = action.get("created_at")
            name = action.get("name", "")
            if (type(created_at) not in (int, float) or not 0 < created_at < math.inf
                    or not isinstance(name, str)):
                raise ValueError("Invalid fork target or name.")
            runtime_id = agent.fork_reply(created_at, name.strip())
            return {"ok": True, "runtime_id": runtime_id}
        except Exception as exc:
            # Snapshot and child startup errors belong only to this request.
            return {"ok": False, "error": str(exc)}

    def _read_process(self, action: dict[str, Any]) -> dict[str, Any]:
        """Read a bounded range of a managed process's log or event file."""
        agent = getattr(self, "agent", None)
        if agent is None:
            return {"ok": False, "error": "The session is not ready."}

        def position(name: str) -> int | None:
            value = action.get(name)
            if isinstance(value, bool) or not isinstance(value, int) or value < 0:
                return None
            return value

        limit = position("limit")
        try:
            result = agent.tool_executor.read_process_output(
                str(action.get("process_id", "")),
                stream=str(action.get("stream", "log")),
                offset=position("offset"),
                before=position("before"),
                **({"limit": limit} if limit else {}),
            )
        except OSError as exc:
            return {"ok": False, "error": f"Could not read process output: {exc}"}
        if not result.pop("success", False):
            return {"ok": False, "error": str(result.get("error", "Read failed."))}
        return {"ok": True, **result}

    def _stop_process(
        self, process_id: str, *, reply: Callable[[dict], None] | None = None,
    ) -> dict | None:
        """Admit one stop without parking the attachment reader. Only owners get an early ack."""
        with self._peer_lock:
            agent = self.agent
            if agent is None or self._peer_generation is None or self._ending or self.stop_event.is_set():
                return {"ok": False, "error": "The session is not ready."}
            if self._process_stop_busy:
                return {"ok": False, "error": "Another process stop is in progress."}
            # IDs are monotonic within the pinned agent's executor. A subagent
            # can resume under the same ID, so also bind its current turn.
            try:
                match = next((item for item in agent.tool_executor.process_activity()
                              if item["process_id"] == process_id), None)
            except Exception:
                return {"ok": False, "error": "Could not inspect the managed process."}
            if match is None:
                return {"ok": False, "error": f"Unknown managed process: {process_id}"}
            if match["status"] != "running":
                return {"ok": False, "error": f"Process {process_id} has already exited."}
            turn = {"expected_turn": match["turns"]} if match.get("kind") == "agent" else {}
            stop = partial(agent.stop_managed_process, process_id, match.get("label"), **turn)
            self._process_stop_busy = True
            self._share_stops += 1
            try:
                threading.Thread(target=self._finish_process_stop, args=(stop, reply),
                                 name="ene-process-stop", daemon=True).start()
            except RuntimeError:
                self._share_stops -= 1
                self._process_stop_busy = False
                return {"ok": False, "error": "Could not start process stop."}
        return None if reply is not None else {"ok": True}

    def _finish_process_stop(self, stop: Callable[[], dict], reply: Callable[[dict], None] | None) -> None:
        try:
            try:
                result = stop()
            except Exception:
                result = {"ok": False, "error": "Could not stop the managed process."}
            finally:
                # Identity is pinned through the effect, not through socket I/O.
                with self._peer_lock:
                    self._share_stops -= 1
                    self._peer_lock.notify_all()
            if reply is not None:
                try:
                    reply(result)
                except (OSError, LiveError):
                    pass  # never deliver the verdict to a successor socket
        finally:
            with self._peer_lock:
                self._process_stop_busy = False

    def _submit_attached(
        self, text: str, source: str = "terminal", action_id: str | None = None
    ) -> None:
        agent = getattr(self, "agent", None)
        if (
            self.inputs.pending
            and agent is not None
            and agent.is_instant_command(text)
        ):
            agent.console.user_input(text, source=source)
            agent._run_command(text)
            return
        if agent is not None:
            agent.check_submission(text)
        self.inputs.submit(text, source, action_id=action_id)

    def _share_action(self, frame: dict[str, Any], sock: socket.socket, send: Callable[[dict], None]) -> dict | None:
        """Called on the trusted Hub link only. The outer frame supplies authority."""
        action = frame.get("action")
        request_id = frame.get("request_id")
        if (not isinstance(action, dict) or "action" in action or "share_epoch" in action
                or not isinstance(request_id, str) or not request_id):
            return {"ok": False, "error": "Invalid shared action."}
        kind = action.get("type")
        epoch = frame.get("share_epoch")
        with self._peer_lock:
            if not self._share_current_locked(epoch):
                return {"ok": False, "error": "Share no longer valid."}
            with self.terminal_lock:
                if self.attachment_owner != "web" or self._attachment_sock is not sock:
                    return {"ok": False, "error": "Shared actions require the attached Hub."}
                if kind == "end":
                    # Commit under both the generation and actual slot locks.
                    # Send the verdict before shutdown closes this client.
                    self._ending = True
                    return {"ok": True}
                if kind == "detach":
                    self._release_attachment_locked(sock)
                    return {"ok": True}
            action_id = action.get("action_id")
            if kind == "submit":
                # Never dispatch instant commands on this reader (they can
                # ask for input). Guest commands use the serial round queue.
                text = action.get("text")
                if not isinstance(text, str):
                    return {"ok": False, "error": "Invalid submission."}
                try:
                    if self.agent is not None:
                        self.agent.check_submission(text)
                    self.inputs.submit(text, "web", action_id=action_id, share_epoch=epoch)
                except ValueError as exc:
                    return {"ok": False, "error": str(exc)}
                return {"ok": True}
            if kind == "withdraw_pending":
                if self.inputs.withdraw(action.get("id"), action_id=action_id) is None:
                    return {"ok": False, "error": "Pending message is no longer available."}
                return {"ok": True}
            if kind in ("prompt_response", "prompt_cancel"):
                prompt = self.prompts.active
                # Prompt IDs are unique and checked again under the broker
                # condition, so a successor cannot inherit this authorization.
                if prompt is None or prompt.kind != "choice" or prompt.id != action.get("id"):
                    return {"ok": False, "error": "No matching ask_user choice is open."}
                if kind == "prompt_cancel":
                    ok = self.prompts.cancel(prompt.id, source="web")
                else:
                    answer = action.get("answer")
                    ok = isinstance(answer, str) and self.prompts.resolve(prompt.id, answer, "web")
                return {"ok": True} if ok else {"ok": False, "error": "Choice was not resolved."}
            if kind == "cancel":
                if self.cancellation.cancel(action.get("operation_id"), choice_only=True):
                    return {"ok": True}
                return {"ok": False, "error": "Operation cannot be cancelled."}
            if kind != "process_stop":
                return {"ok": False, "error": "Unknown shared action."}
            return self._stop_process(
                str(action.get("process_id", "")),
                reply=lambda verdict: send({"type": "action_result", "request_id": request_id, **verdict}),
            )

    def _serve_terminal(self, sock: socket.socket, *, replay_history: bool = True) -> None:
        pending: queue.Queue[AgentEvent] = queue.Queue(maxsize=ATTACH_EVENT_QUEUE_SIZE)
        stopped = threading.Event()
        send_lock = threading.Lock()

        def send(message: dict[str, Any]) -> None:
            with send_lock:
                send_frame(sock, message)

        fork_in_flight = False  # guarded by send_lock

        def launch_fork(action: dict[str, Any]) -> None:
            nonlocal fork_in_flight
            result = self._fork_action(action)
            with send_lock:
                fork_in_flight = False
                # A detached caller leaves a successfully started child running.
                # Never deliver its result to a subsequent attachment.
                if not stopped.is_set():
                    try:
                        send_frame(sock, {
                            "type": "action_result", "request_id": action.get("request_id"),
                            **result,
                        })
                    except OSError:
                        stopped.set()

        def enqueue(event: AgentEvent) -> None:
            if stopped.is_set():
                return
            try:
                pending.put_nowait(event)
            except queue.Full:
                # A terminal that cannot consume a bounded backlog must
                # reconnect rather than growing the worker without limit.
                stopped.set()
                try:
                    sock.shutdown(socket.SHUT_RDWR)
                except OSError:
                    pass
                # On Windows, shutdown() alone does not unblock a recv()
                # pending in another thread; close() is required to force the
                # attachment to notice the disconnect. On POSIX the earlier
                # shutdown() already released it, so close() is only cleanup.
                try:
                    sock.close()
                except OSError:
                    pass

        # Subscribe before taking the bounded history snapshot. Events racing
        # replay are queued and de-duplicated by sequence, so attach has no gap.
        with getattr(self, "_peer_lock", nullcontext()):
            epoch = getattr(self, "_share_epoch", "")
            self.events.add_listener(enqueue)
            bounded_events = self.events.snapshot()
            snapshot_seq = max((event.seq for event in bounded_events), default=0)
            transcript_events = self.events.transcript()
            # The cut cannot absorb a share_ready from a later generation:
            # after this cut the boundary/ready pair travels on the live queue.
            catch_up_events = self.events.after(snapshot_seq)
            draft = getattr(self, "_initial_draft", None) if replay_history else None
            if draft is not None:
                bound = getattr(self, "_draft_conversation", None)
                if bound is not None and (not epoch or self.record.get("conversation_id") != bound):
                    draft = None
                else:
                    self._initial_draft = None
        replayed_through_seq = max(
            (event.seq for event in catch_up_events), default=snapshot_seq
        )
        event_by_seq = {
            event.seq: event
            for event in [*bounded_events, *transcript_events, *catch_up_events]
        }
        events = [event_by_seq[seq].to_dict() for seq in sorted(event_by_seq)]
        replay = _replay_events(events) if replay_history else []
        replayed_seqs = {
            int(event.get("seq", 0)) for event in replay if int(event.get("seq", 0)) > 0
        }
        if draft is not None:
            replay.append({"seq": 0, "type": "draft_set", "data": {"text": draft}})
        session = self._status()
        if session.get("share_epoch") != epoch:
            session["share_epoch"] = ""  # attach overlapped two generations
        session["has_replay"] = bool(replay)
        session["show_startup"] = replay_history and not replay
        if (
            session.get("operation_id") is not None
            and "active_indicator" not in session
        ):
            # Compatibility fallback for synthetic/older workers. Real workers
            # track this independently because the start event can age out of
            # the bounded replay history during a long wait.
            indicator = _active_indicator(events)
            if indicator is not None:
                session["active_indicator"] = indicator
        send({"type": "attached", "session": session})

        def forward() -> None:
            try:
                # Keep replay and live events on one sender so their wire order
                # is stable, while the serving thread remains free to receive
                # submissions and local control actions during a long replay.
                for event in replay:
                    if stopped.is_set():
                        return
                    send({"type": "event", "event": event})
                while not stopped.is_set():
                    try:
                        event = pending.get(timeout=0.5)
                    except queue.Empty:
                        continue
                    if event.seq <= replayed_through_seq or event.seq in replayed_seqs:
                        continue
                    send({"type": "event", "event": event.to_dict()})
            except OSError:
                stopped.set()

        sender = threading.Thread(target=forward, name="ene-live-events", daemon=True)
        sender.start()
        try:
            while not self.stop_event.is_set() and not stopped.is_set():
                try:
                    # The attached terminal sends heartbeat pings, so silence
                    # means the shell is gone: a killed one can leave a
                    # half-open connection whose recv() never returns, which
                    # would reserve the session as "attached" forever. Waiting
                    # for readability rather than setting a socket timeout
                    # keeps the deadline off the send path, where a terminal
                    # that briefly stops draining must stay attached until the
                    # bounded event queue decides otherwise.
                    if not _wait_readable(sock, TERMINAL_IDLE_TIMEOUT):
                        return
                    action = recv_frame(sock)
                except (OSError, EOFError, ValueError, LiveError, json.JSONDecodeError):
                    return
                kind = action.get("type")
                if kind == "share_action":
                    result = self._share_action(action, sock, send)
                    if result is None:  # the stop helper sends its correlated verdict
                        continue
                    ending = result["ok"] and action["action"]["type"] == "end"
                    try:
                        send({"type": "action_result", "request_id": action.get("request_id"), **result})
                    finally:
                        if ending:
                            self._request_stop()
                    if ending or (result["ok"] and action["action"]["type"] == "detach"):
                        return
                    continue
                source = action.get("source")
                source = source if source in {"terminal", "web"} else "terminal"
                if kind == "detach":
                    return
                if kind == "kill":
                    self._request_stop()
                    return
                if kind == "submit":
                    request_id = action.get("request_id")
                    action_id = action.get("action_id")
                    try:
                        self._submit_attached(
                            str(action.get("text", "")),
                            source,
                            str(action_id) if action_id else None,
                        )
                    except ValueError as exc:
                        if request_id is None:
                            self.events.publish("warning", text=str(exc))
                        else:
                            send({
                                "type": "action_result", "request_id": request_id,
                                "ok": False, "error": str(exc),
                            })
                    else:
                        if request_id is not None:
                            send({
                                "type": "action_result", "request_id": request_id,
                                "ok": True,
                            })
                elif kind == "withdraw_pending":
                    request_id = action.get("request_id")
                    action_id = action.get("action_id")
                    item = self.inputs.withdraw(
                        action.get("id"),
                        action_id=str(action_id) if action_id else None,
                    )
                    if request_id is not None:
                        send({
                            "type": "action_result", "request_id": request_id,
                            "ok": item is not None,
                            **({} if item is not None else {
                                "error": "Pending message is no longer available"
                            }),
                        })
                elif kind == "prompt_response":
                    request_id = action.get("request_id")
                    resolved = self.prompts.resolve(
                        str(action.get("id", "")), str(action.get("answer", "")), source
                    )
                    if request_id is not None:
                        send({
                            "type": "action_result",
                            "request_id": request_id,
                            "ok": resolved,
                            **({} if resolved else {
                                "error": "This question was already answered."
                            }),
                        })
                elif kind == "prompt_cancel":
                    request_id = action.get("request_id")
                    cancelled = self.prompts.cancel(str(action.get("id", "")), source=source)
                    if request_id is not None:
                        send({
                            "type": "action_result",
                            "request_id": request_id,
                            "ok": cancelled,
                            **({} if cancelled else {
                                "error": "This question is no longer open."
                            }),
                        })
                elif kind == "cancel":
                    self.cancellation.cancel(action.get("operation_id"))
                elif kind == "fork_reply":
                    with send_lock:
                        if fork_in_flight:
                            send_frame(sock, {
                                "type": "action_result", "request_id": action.get("request_id"),
                                "ok": False, "error": "A fork is already in progress.",
                            })
                            continue
                        fork_in_flight = True
                    threading.Thread(
                        target=launch_fork, args=(action,), name="ene-live-fork", daemon=True,
                    ).start()
                elif kind == "fork_choices":
                    send({
                        "type": "action_result", "request_id": action.get("request_id"),
                        **self._fork_action(action),
                    })
                elif kind == "process_read":
                    result = self._read_process(action)
                    # Replies can overtake the event sender's identity marker.
                    if "share_epoch" in action and action["share_epoch"] != self._share_epoch:
                        result = {"ok": False, "error": "Share no longer valid."}
                    send({
                        "type": "action_result",
                        "request_id": action.get("request_id"),
                        **result,
                    })
                elif kind == "process_stop":
                    send({
                        "type": "action_result",
                        "request_id": action.get("request_id"),
                        **self._stop_process(str(action.get("process_id", ""))),
                    })
                elif kind == "ping":
                    # Heartbeat from the attached terminal; receiving it just
                    # proves the attachment is still alive.
                    continue
        finally:
            stopped.set()
            self.events.remove_listener(enqueue)
            sender.join(timeout=1)


def _install_stop_signals(worker: Worker) -> None:
    """Route SIGTERM/SIGHUP into the normal stop path.

    The default action would kill the worker without saving the last round or
    stopping tool processes, which run in their own sessions and would be
    orphaned. The handler only sets the stop event: the accept loop notices it
    within its poll interval and runs the same cleanup as a ``kill`` request.
    """
    if threading.current_thread() is not threading.main_thread():
        return
    for name in ("SIGTERM", "SIGHUP"):
        signum = getattr(signal, name, None)
        if signum is not None:
            signal.signal(signum, lambda *_: worker.stop_event.set())


def main(argv: list[str] | None = None) -> int:
    args = list(sys.argv[1:] if argv is None else argv)
    if len(args) != 1:
        return 2
    path = Path(args[0])
    record = read_record(path)
    if record is None:
        return 2
    worker = Worker(record)
    _install_stop_signals(worker)
    try:
        worker.start()
    except BaseException as exc:
        if not isinstance(exc, LiveError):
            # The launcher quotes the startup log in its error message.
            traceback.print_exc()
        try:
            update_record(str(record["runtime_id"]), status="error", error=str(exc))
        except Exception:
            pass
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
