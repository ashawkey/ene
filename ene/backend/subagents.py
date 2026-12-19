"""In-process subagent lifecycle management."""

from __future__ import annotations

import json
import os
import threading
import time
import uuid
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable

from ene.config import CONFIG_PATH, conf
from ene.models import (
    REASONING_EFFORTS,
    parse_configured_reasoning_efforts,
    resolve_model_alias,
)
from ene.personas import DEFAULT_PERSONA, discover_personas, get_persona
from ene.providers import provider_names
from ene.ui import AgentConsole
from ene.utils.interrupt import CancelWatcher, TurnOutcome
from ene.utils.io import AgentEvent, CancellationToken, EventHub, PromptBroker

MAX_DELEGATION_DEPTH = 1
MAX_CONCURRENT_SUBAGENTS = 8
MAX_RETAINED_SUBAGENTS = 16
# Same per-event line ceiling used by the Web UI conversation viewer.
MAX_EVENT_LINE_BYTES = 192 * 1024
# Keep inline inbox notifications comfortably below INBOX_EVENT_TEXT_LIMIT (8 KiB).
INBOX_RESPONSE_MAX_CHARS = 6000
_LABEL_MAX_CHARS = 60
_LAST_LINE_MAX_CHARS = 160


def _default_label(prompt: str, persona: str) -> str:
    first = " ".join(prompt.split())
    if not first:
        return persona
    if len(first) <= _LABEL_MAX_CHARS:
        return first
    return first[: _LABEL_MAX_CHARS - 1] + "…"


def _clip_line(text: str, limit: int = _LAST_LINE_MAX_CHARS) -> str:
    compact = " ".join(text.split())
    if len(compact) <= limit:
        return compact
    return compact[: limit - 1] + "…"


def _result_text(header: str, error: str | None, response: str | None) -> str:
    """Join a subagent status header, error, and response for the parent model."""
    parts = [header]
    if error:
        parts.append(f"Error: {error}")
    if response:
        parts.append(response)
    return "\n\n".join(parts)


class _SubagentEventLog:
    """Mirror child agent events to a JSONL event stream and a readable log."""

    def __init__(
        self,
        events_file: Path,
        log_file: Path,
        on_last_line: Callable[[str], None],
        on_activity: Callable[[], None] | None = None,
    ):
        self._lock = threading.Lock()
        self._events_handle = events_file.open("ab", buffering=0)
        self._log_handle = log_file.open("ab", buffering=0)
        try:
            events_file.chmod(0o600)
            log_file.chmod(0o600)
        except OSError:
            pass
        self._on_last_line = on_last_line
        self._on_activity = on_activity
        self._skip_echo = False

    def reset_turn(self) -> None:
        with self._lock:
            self._skip_echo = True

    def __call__(self, event: AgentEvent) -> None:
        with self._lock:
            events_handle = self._events_handle
            log_handle = self._log_handle
            if events_handle is None:
                return
            if (
                self._skip_echo
                and event.type == "system"
                and str(event.data.get("text", "")).startswith("Executing query: ")
            ):
                # The turn prompt was already recorded as a user_message event.
                self._skip_echo = False
                return
            line = json.dumps(event.to_dict(), ensure_ascii=False).encode("utf-8")
            if len(line) > MAX_EVENT_LINE_BYTES:
                line = json.dumps({
                    "seq": event.seq,
                    "type": "debug",
                    "data": {"text": f"({event.type} event too large to display)"},
                    "timestamp": event.timestamp,
                }).encode("utf-8")
            try:
                events_handle.write(line + b"\n")
            except OSError:
                self._close_locked()
                return
            log_text, preview = self._format_log_line(event)
            if log_text and log_handle is not None:
                try:
                    log_handle.write((log_text + "\n").encode("utf-8"))
                except OSError:
                    pass
        if preview:
            self._on_last_line(preview)
        if self._on_activity is not None:
            try:
                self._on_activity()
            except Exception:
                pass

    @staticmethod
    def _format_log_line(event: AgentEvent) -> tuple[str, str]:
        data = event.data
        etype = event.type
        if etype == "user_message":
            text = str(data.get("text", "")).strip()
            if text:
                return f"[task] {text}", f"task: {_clip_line(text)}"
        elif etype == "tool_call":
            name = str(data.get("name") or "")
            primary = str(data.get("primary") or "")
            summary = f"{name} {primary}".strip() or str(data.get("text") or "tool")
            return f"[tool] {summary}", _clip_line(summary)
        elif etype == "tool_result":
            ok = "ok" if data.get("success") else "failed"
            text = str(data.get("text") or "").strip()
            first = text.splitlines()[0] if text else ok
            return f"[tool {ok}] {first}", ""
        elif etype == "assistant_message":
            text = str(data.get("text", "")).strip()
            if text:
                return f"[assistant]\n{text}", _clip_line(text)
        elif etype == "error":
            text = str(data.get("text", "")).strip()
            if text:
                return f"[error] {text}", f"error: {_clip_line(text)}"
        elif etype == "subagent_result":
            outcome = str(data.get("outcome") or "done")
            usage = data.get("token_usage") or {}
            total = int(usage.get("total", 0)) if isinstance(usage, dict) else 0
            line = f"[result] {outcome} ({total:,} tokens)"
            err = data.get("error")
            if err:
                line += f" — {err}"
            return line, _clip_line(line)
        return "", ""

    def _close_locked(self) -> None:
        for attr in ("_events_handle", "_log_handle"):
            handle = getattr(self, attr)
            setattr(self, attr, None)
            if handle is not None:
                try:
                    handle.close()
                except OSError:
                    pass

    def close(self) -> None:
        with self._lock:
            self._close_locked()


@dataclass
class _SubagentRecord:
    agent_id: str
    label: str
    persona: str
    cwd: str
    model_alias: str
    reasoning_effort: str
    log_path: str
    events_path: str
    started_at: float
    ended_at: float | None = None
    running: bool = False
    background: bool = False
    watching: bool = False
    stop_requested: bool = False
    turns: int = 0
    exit_code: int | None = None
    outcome: str = "running"
    last_line: str = ""
    last_response: str | None = None
    last_error: str | None = None
    token_usage: dict[str, int] = field(default_factory=dict)
    agent: Any = None
    events: EventHub | None = None
    event_log: _SubagentEventLog | None = None
    cancellation: CancellationToken | None = None
    thread: threading.Thread | None = None
    done_event: threading.Event = field(default_factory=threading.Event)
    notify_lock: threading.Lock = field(default_factory=threading.Lock)


class SubagentManager:
    """Own in-process subagent instances, turns, events, and cancellation."""

    def __init__(
        self,
        parent: Any,
        *,
        on_status_change: Callable[[bool], None] | None = None,
        on_activity: Callable[[], None] | None = None,
        agent_factory: Callable[..., Any] | None = None,
        notify_timeout: float | None = None,
    ):
        self._parent = parent
        self._on_status_change = on_status_change
        self._on_activity = on_activity
        self._agent_factory = agent_factory
        self._notify_timeout = notify_timeout
        self._lock = threading.Lock()
        self._records: dict[str, _SubagentRecord] = {}
        self._next_number = 1
        # Slots reserved by new subagents still being constructed, so parallel
        # launches cannot all pass the concurrency check at once.
        self._starting = 0

    # -- lifecycle & queries ------------------------------------------------

    def _active_count_locked(self) -> int:
        running = sum(1 for item in self._records.values() if item.running)
        return running + self._starting

    def has_agent(self, agent_id: str) -> bool:
        with self._lock:
            return str(agent_id) in self._records

    def counts(self) -> tuple[int, int]:
        """Return ``(running, finished)`` subagent counts."""
        with self._lock:
            records = list(self._records.values())
        running = sum(1 for record in records if record.running)
        return running, len(records) - running

    def background_counts(self) -> tuple[int, int]:
        """Return ``(watchers, background)`` for background subagents."""
        with self._lock:
            records = list(self._records.values())
        watchers = sum(
            1 for record in records if record.watching and not record.stop_requested
        )
        return watchers, 0

    def has_pending_notifications(self) -> bool:
        """Whether a background subagent may still post an inbox notification."""
        with self._lock:
            return any(
                record.watching and not record.stop_requested
                for record in self._records.values()
            )

    def _file_size(self, relative: str) -> int:
        if not relative:
            return 0
        try:
            return (Path(self._parent.work_dir) / relative).stat().st_size
        except OSError:
            return 0

    def record_info(self, agent_id: str) -> dict[str, Any] | None:
        """Return process-shaped metadata for one subagent (for ``/ps`` and UI)."""
        with self._lock:
            record = self._records.get(str(agent_id))
            if record is None:
                return None
            return self._snapshot_record_locked(record)

    def activity(self) -> list[dict[str, Any]]:
        """Return activity records compatible with ``process_activity()``."""
        with self._lock:
            records = list(self._records.values())
            snapshots = [self._snapshot_record_locked(record) for record in records]
        return snapshots

    def _snapshot_record_locked(self, record: _SubagentRecord) -> dict[str, Any]:
        status = "running" if record.running else "exited"
        return {
            "process_id": record.agent_id,
            "pid": os.getpid(),
            "status": status,
            "exit_code": None if record.running else record.exit_code,
            "command": f"subagent ({record.persona})",
            "label": record.label,
            "cwd": record.cwd,
            "notify": "exit" if record.background else "none",
            "log_path": record.log_path,
            "events_path": record.events_path,
            "started_at": record.started_at,
            "ended_at": record.ended_at,
            "elapsed_seconds": (record.ended_at or time.time()) - record.started_at,
            "last_line": record.last_line,
            "watching": bool(record.watching and not record.stop_requested),
            "log_bytes": self._file_size(record.log_path),
            "events_bytes": self._file_size(record.events_path),
            "kind": "agent",
            "persona": record.persona,
            "outcome": record.outcome,
            "turns": record.turns,
        }

    # -- launching & continuing ---------------------------------------------

    def run(
        self,
        prompt: str,
        *,
        agent_id: str | None = None,
        label: str | None = None,
        persona: str | None = None,
        background: bool = False,
        cwd: str | None = None,
        model_alias: str | None = None,
        reasoning_effort: str | None = None,
    ) -> dict[str, Any]:
        """Start a new subagent or continue an existing one."""
        if not isinstance(prompt, str) or not prompt.strip():
            return {"error": "prompt must be a non-empty string.", "success": False}
        if not isinstance(background, bool):
            return {"error": "background must be a boolean.", "success": False}
        if reasoning_effort is not None and reasoning_effort not in REASONING_EFFORTS:
            return {
                "error": f"reasoning_effort must be one of: {', '.join(REASONING_EFFORTS)}",
                "success": False,
            }

        if agent_id is not None:
            record, error = self._prepare_resume(
                str(agent_id).strip(),
                label=label,
                persona=persona,
                cwd=cwd,
                model_alias=model_alias,
                reasoning_effort=reasoning_effort,
                background=background,
            )
            if error is not None or record is None:
                return {"error": error or "Could not resume subagent.", "success": False}
        else:
            record, error = self._prepare_new(
                prompt,
                label=label,
                persona=persona,
                cwd=cwd,
                model_alias=model_alias,
                reasoning_effort=reasoning_effort,
                background=background,
            )
            if error is not None or record is None:
                return {"error": error or "Could not start subagent.", "success": False}

        assert record.events is not None
        assert record.event_log is not None
        record.event_log.reset_turn()
        record.events.publish("user_message", text=prompt, source="task")

        thread = threading.Thread(
            target=self._run_turn,
            args=(record, prompt, background),
            name=f"ene-subagent-{record.agent_id}",
            daemon=True,
        )
        with self._lock:
            record.thread = thread
        thread.start()
        self._emit_status(force=True)

        if background:
            return {
                "success": True,
                "agent_id": record.agent_id,
                "status": "running",
                "label": record.label,
                "persona": record.persona,
                "cwd": record.cwd,
                "turns": record.turns,
            }

        return self._wait_foreground(record)

    def _prepare_resume(
        self,
        agent_id: str,
        *,
        label: str | None,
        persona: str | None,
        cwd: str | None,
        model_alias: str | None,
        reasoning_effort: str | None,
        background: bool,
    ) -> tuple[_SubagentRecord | None, str | None]:
        with self._lock:
            record = self._records.get(agent_id)
            if record is None:
                return None, f"Unknown subagent: {agent_id}"
            if record.running:
                return None, f"Subagent '{agent_id}' is still running."
            if record.agent is None:
                return (
                    None,
                    f"Subagent '{agent_id}' is closed and cannot be continued. "
                    "Omit agent_id to start a new subagent.",
                )
            if persona is not None and persona != record.persona:
                return (
                    None,
                    f"Cannot change persona on existing subagent '{agent_id}' "
                    f"(current: '{record.persona}').",
                )
            if cwd is not None:
                resolved = str(self._resolve_cwd(cwd))
                if resolved != record.cwd:
                    return (
                        None,
                        f"Cannot change cwd on existing subagent '{agent_id}' "
                        f"(current: '{record.cwd}').",
                    )
            if model_alias is not None and model_alias != record.model_alias:
                return (
                    None,
                    f"Cannot change model_alias on existing subagent '{agent_id}' "
                    f"(current: '{record.model_alias}').",
                )
            if self._active_count_locked() >= MAX_CONCURRENT_SUBAGENTS:
                return (
                    None,
                    f"Too many concurrent subagents running (limit: {MAX_CONCURRENT_SUBAGENTS}).",
                )
            if reasoning_effort is not None:
                record.reasoning_effort = reasoning_effort
                record.agent.reasoning_effort = reasoning_effort
            if label:
                record.label = _clip_line(label, _LABEL_MAX_CHARS)
            record.running = True
            record.background = background
            record.watching = background
            record.stop_requested = False
            record.ended_at = None
            record.exit_code = None
            record.outcome = "running"
            record.turns += 1
            record.done_event = threading.Event()
        return record, None

    def _prepare_new(
        self,
        prompt: str,
        *,
        label: str | None,
        persona: str | None,
        cwd: str | None,
        model_alias: str | None,
        reasoning_effort: str | None,
        background: bool,
    ) -> tuple[_SubagentRecord | None, str | None]:
        resolved_cwd = self._resolve_cwd(cwd)
        if not resolved_cwd.exists() or not resolved_cwd.is_dir():
            return None, f"Working directory does not exist: {resolved_cwd}"

        try:
            personas = discover_personas(str(resolved_cwd))
            resolved_persona = get_persona(persona or DEFAULT_PERSONA, personas=personas).name
        except ValueError as exc:
            return None, str(exc)

        try:
            model_kwargs, resolved_alias, resolved_effort = self._resolve_model(
                model_alias, reasoning_effort
            )
        except ValueError as exc:
            return None, str(exc)

        with self._lock:
            if self._active_count_locked() >= MAX_CONCURRENT_SUBAGENTS:
                return (
                    None,
                    f"Too many concurrent subagents running (limit: {MAX_CONCURRENT_SUBAGENTS}).",
                )
            agent_id = f"a{self._next_number}"
            self._next_number += 1
            self._starting += 1
        registered = False
        try:
            record, error = self._create_record(
                agent_id,
                prompt,
                label=label,
                persona=resolved_persona,
                cwd=resolved_cwd,
                model_kwargs=model_kwargs,
                model_alias=resolved_alias,
                reasoning_effort=resolved_effort,
                background=background,
            )
            registered = record is not None
            return record, error
        finally:
            if not registered:
                with self._lock:
                    self._starting -= 1

    def _create_record(
        self,
        agent_id: str,
        prompt: str,
        *,
        label: str | None,
        persona: str,
        cwd: Path,
        model_kwargs: dict[str, Any],
        model_alias: str,
        reasoning_effort: str,
        background: bool,
    ) -> tuple[_SubagentRecord | None, str | None]:
        """Build and register a new subagent in its reserved slot."""
        resolved_persona = persona
        resolved_cwd = cwd
        resolved_alias = model_alias
        resolved_effort = reasoning_effort
        parent_dir = Path(self._parent.work_dir)
        proc_dir = parent_dir / ".ene" / "processes"
        proc_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
        try:
            proc_dir.chmod(0o700)
        except OSError:
            pass
        stem = f"{agent_id}-{uuid.uuid4().hex[:8]}"
        events_file = proc_dir / f"{stem}.events.jsonl"
        log_file = proc_dir / f"{stem}.log"
        display_label = (
            _clip_line(label, _LABEL_MAX_CHARS)
            if label and label.strip()
            else _default_label(prompt, resolved_persona)
        )

        record = _SubagentRecord(
            agent_id=agent_id,
            label=display_label,
            persona=resolved_persona,
            cwd=str(resolved_cwd),
            model_alias=resolved_alias,
            reasoning_effort=resolved_effort,
            log_path=str(log_file.relative_to(parent_dir)),
            events_path=str(events_file.relative_to(parent_dir)),
            started_at=time.time(),
            running=True,
            background=background,
            watching=background,
            turns=1,
        )

        def set_last_line(text: str) -> None:
            with self._lock:
                record.last_line = text

        child_events = EventHub()
        event_log = _SubagentEventLog(
            events_file, log_file, set_last_line, self._on_activity
        )
        child_events.add_listener(event_log)
        child_prompts = PromptBroker(child_events)
        child_cancellation = CancellationToken(child_events, child_prompts)
        child_cancellation.watch_keyboard = False
        child_console = AgentConsole(events=child_events, render_terminal=False)

        factory = self._agent_factory
        if factory is None:
            from ene.backend import LLMAgent
            factory = LLMAgent

        try:
            child_agent = factory(
                **model_kwargs,
                verbose=False,
                stream=True,
                reasoning_effort=resolved_effort,
                persona=resolved_persona,
                exec_mode=True,
                delegation_depth=getattr(self._parent, "delegation_depth", 0) + 1,
                work_dir=str(resolved_cwd),
                console=child_console,
                events=child_events,
                prompt_broker=child_prompts,
                cancellation=child_cancellation,
                terminal_prompts=False,
            )
        except Exception as exc:
            event_log.close()
            return None, f"Failed to start subagent: {exc}"

        record.agent = child_agent
        record.events = child_events
        record.event_log = event_log
        record.cancellation = child_cancellation

        to_evict: list[tuple[Any, _SubagentEventLog | None]] = []
        with self._lock:
            self._records[agent_id] = record
            self._starting -= 1
            retained = [
                item for item in self._records.values()
                if item.agent is not None and not item.running
            ]
            if len(retained) > MAX_RETAINED_SUBAGENTS:
                retained.sort(key=lambda item: item.ended_at or item.started_at)
                for old in retained[: len(retained) - MAX_RETAINED_SUBAGENTS]:
                    to_evict.append((old.agent, old.event_log))
                    old.agent = None
                    old.event_log = None

        for old_agent, old_log in to_evict:
            self._close_handles(old_agent, old_log)

        return record, None

    def _resolve_cwd(self, cwd: str | None) -> Path:
        base = Path(self._parent.work_dir)
        if not cwd:
            return base
        path = Path(cwd).expanduser()
        if not path.is_absolute():
            path = base / path
        return path.resolve()

    def _resolve_model(
        self,
        model_alias: str | None,
        reasoning_effort: str | None,
    ) -> tuple[dict[str, Any], str, str]:
        parent = self._parent
        parent_alias = getattr(parent, "model_alias", "") or ""
        if not model_alias or model_alias == parent_alias:
            settings = parent._provider_settings
            effort = reasoning_effort or parent.reasoning_effort
            return (
                {
                    "model": parent.model,
                    "api_key": settings.api_key,
                    "base_url": settings.base_url,
                    "api": settings.api,
                    "provider_name": parent.provider_name,
                    "model_alias": parent_alias,
                    "context_length": parent.context_length,
                    "max_output_tokens": parent.max_output_tokens,
                    "compaction_ratio": parent.compaction_ratio,
                    "model_profile": getattr(parent, "model_profile", None),
                    "reasoning_efforts": getattr(parent, "_configured_reasoning_efforts", None),
                },
                parent_alias,
                effort,
            )

        model_configs = conf.get("openai", {})
        if not isinstance(model_configs, dict) or not model_configs:
            raise ValueError(f"No models found in config: {CONFIG_PATH}")
        resolved_alias = resolve_model_alias(model_alias, model_configs)
        model_conf = model_configs[resolved_alias]
        provider_name = model_conf.get("provider", "openai")
        if provider_name not in provider_names():
            available = ", ".join(provider_names())
            raise ValueError(f"Unknown provider '{provider_name}'. Available: {available}")
        effort = reasoning_effort or model_conf.get("reasoning_effort", parent.reasoning_effort)
        return (
            {
                "model": model_conf.get("model", resolved_alias),
                "api_key": model_conf.get("api_key", ""),
                "base_url": model_conf.get("base_url", ""),
                "api": model_conf.get("api", "chat_completions"),
                "provider_name": provider_name,
                "model_alias": resolved_alias,
                "context_length": model_conf.get("context_length"),
                "max_output_tokens": model_conf.get("max_output_tokens"),
                "compaction_ratio": model_conf.get("compaction_ratio"),
                "model_profile": model_conf.get("model_profile"),
                "reasoning_efforts": parse_configured_reasoning_efforts(
                    model_conf.get("reasoning_efforts")
                ),
            },
            resolved_alias,
            effort,
        )

    # -- execution & waiting ------------------------------------------------

    def _effective_notify_timeout(self) -> float:
        if self._notify_timeout is not None:
            return float(self._notify_timeout)
        from ene.api import _valid_timeout
        from ene.backend import DEFAULT_NOTIFY_TIMEOUT

        configured = conf.get("notify_timeout")
        return float(configured) if _valid_timeout(configured) else DEFAULT_NOTIFY_TIMEOUT

    def _run_turn(self, record: _SubagentRecord, prompt: str, notify_inbox: bool) -> None:
        child = record.agent
        cancellation = record.cancellation
        response: str | None = None
        outcome = TurnOutcome.FAILED.value
        error: str | None = None
        token_usage: dict[str, int] = {}

        try:
            assert child is not None and cancellation is not None
            if record.turns > 1:
                child.round_id += 1
            child._last_error = None
            child._last_turn_outcome = TurnOutcome.COMPLETED
            child._last_interrupted = False

            with cancellation.operation("subagent"):
                if record.stop_requested:
                    outcome = TurnOutcome.USER_INTERRUPTED.value
                    error = "Subagent stopped."
                else:
                    response = child.execute(
                        prompt,
                        manage_operation=False,
                        notify_timeout=self._effective_notify_timeout(),
                        allow_shell_shortcut=False,
                    )
                    outcome = child._last_turn_outcome.value
                    error = child._last_error
                    if record.stop_requested:
                        outcome = TurnOutcome.USER_INTERRUPTED.value
                        error = error or "Subagent stopped."
            token_usage = dict(child.token_totals)
        except Exception as exc:
            outcome = TurnOutcome.FAILED.value
            error = f"{type(exc).__name__}: {exc}"
            if child is not None:
                token_usage = dict(getattr(child, "token_totals", {}) or {})

        success = outcome == TurnOutcome.COMPLETED.value
        exit_code = 0 if success else (130 if outcome == TurnOutcome.USER_INTERRUPTED.value else 1)

        if record.events is not None:
            event_payload: dict[str, Any] = {
                "success": success,
                "outcome": outcome,
                "error": error[:4000] if isinstance(error, str) else error,
                "token_usage": token_usage,
            }
            record.events.publish("subagent_result", **event_payload)

        with self._lock:
            record.running = False
            record.ended_at = time.time()
            record.exit_code = exit_code
            record.outcome = outcome
            record.last_response = response
            record.last_error = error
            record.token_usage = token_usage
        if child is not None:
            try:
                child.presence.close()
            except Exception:
                pass

        if notify_inbox:
            self._post_completion_inbox(record, outcome, response, error, token_usage)

        with self._lock:
            record.watching = False
            should_close = record.stop_requested
            agent_to_close = record.agent if should_close else None
            log_to_close = record.event_log if should_close else None
            if should_close:
                record.agent = None
                record.event_log = None

        if should_close:
            self._close_handles(agent_to_close, log_to_close)

        record.done_event.set()
        self._emit_status(force=True)

    def _post_completion_inbox(
        self,
        record: _SubagentRecord,
        outcome: str,
        response: str | None,
        error: str | None,
        token_usage: dict[str, int],
    ) -> None:
        sink = getattr(self._parent.tool_executor, "inbox_sink", None)
        if sink is None:
            return
        total = int(token_usage.get("total", 0)) if token_usage else 0
        header = (
            f"Subagent {record.agent_id} ({record.persona}) {outcome} "
            f"(turn {record.turns}, {total:,} tokens)."
        )
        if response and len(response) > INBOX_RESPONSE_MAX_CHARS:
            response = (
                response[:INBOX_RESPONSE_MAX_CHARS]
                + f"\n... (truncated; full transcript in {record.log_path})"
            )
        body = _result_text(header, error, response)
        source = f"agent:{record.agent_id}" + (f" {record.label}" if record.label else "")
        with record.notify_lock:
            if not record.stop_requested:
                try:
                    sink(body, source)
                except Exception:
                    pass

    def _wait_foreground(self, record: _SubagentRecord) -> dict[str, Any]:
        cancelled = False
        try:
            with CancelWatcher(self._parent.cancellation) as watcher:
                while not record.done_event.wait(0.1):
                    if watcher.is_cancelled:
                        cancelled = True
                        break
        except KeyboardInterrupt:
            cancelled = True

        if cancelled:
            self.stop(record.agent_id)
            with self._lock:
                outcome = TurnOutcome.USER_INTERRUPTED.value
                response = record.last_response
                error = "Subagent interrupted."
                usage = dict(record.token_usage)
                turns = record.turns
        else:
            with self._lock:
                outcome = record.outcome
                response = record.last_response
                error = record.last_error
                usage = dict(record.token_usage)
                turns = record.turns
        success = outcome == TurnOutcome.COMPLETED.value
        if not success and not error:
            error = f"Subagent {outcome}."
        result: dict[str, Any] = {
            "success": success,
            "agent_id": record.agent_id,
            "status": "exited",
            "outcome": outcome,
            "label": record.label,
            "persona": record.persona,
            "response": response,
            "error": error,
            "token_usage": usage,
            "turns": turns,
        }
        if outcome == TurnOutcome.USER_INTERRUPTED.value:
            result["interrupted"] = True
        # The parent model reads one plain-text block: a status header, any
        # error, then the child's (possibly partial) response verbatim.
        total = int(usage.get("total", 0)) if usage else 0
        header = (
            f"Subagent {record.agent_id} ({record.persona}) {outcome} "
            f"(turn {turns}, {total:,} tokens). Continue it with agent_id=\"{record.agent_id}\"."
        )
        if success:
            result["content"] = _result_text(header, None, response or "(no response)")
        else:
            # Failed results are rendered from ``error``; keep the partial
            # response there so the parent does not lose the child's findings.
            parts = [header, error]
            if response:
                parts.append(f"Partial response:\n{response}")
            result["error"] = "\n\n".join(parts)
        return result

    # -- stopping & shutdown ------------------------------------------------

    def stop(self, agent_id: str) -> dict[str, Any]:
        """Stop a running subagent or close an idle one."""
        with self._lock:
            record = self._records.get(str(agent_id))
        if record is None:
            return {"error": f"Unknown subagent: {agent_id}", "success": False}

        with record.notify_lock:
            record.stop_requested = True
            record.watching = False

        if record.cancellation is not None:
            record.cancellation.cancel()
        child = record.agent
        if child is not None:
            try:
                child.cancel_batch_completions()
            except Exception:
                pass
            try:
                child.tool_executor.shutdown_processes()
            except Exception:
                pass

        thread = record.thread
        if thread is not None and thread is not threading.current_thread() and thread.is_alive():
            thread.join(timeout=5.0)

        agent_to_close = None
        log_to_close = None
        with self._lock:
            if not record.running:
                agent_to_close = record.agent
                log_to_close = record.event_log
                record.agent = None
                record.event_log = None
            status = "running" if record.running else "exited"
            outcome = record.outcome
            label = record.label
            closed = record.agent is None

        self._close_handles(agent_to_close, log_to_close)
        self._emit_status(force=True)
        return {
            "success": True,
            "agent_id": record.agent_id,
            "status": status,
            "outcome": outcome,
            "label": label,
            "closed": closed,
        }

    def shutdown(self, clear: bool = False) -> None:
        """Stop and close every subagent owned by this manager."""
        with self._lock:
            records = list(self._records.values())
        for record in records:
            with record.notify_lock:
                record.stop_requested = True
                record.watching = False
            if record.cancellation is not None:
                record.cancellation.cancel()
            if record.agent is not None:
                try:
                    record.agent.cancel_batch_completions()
                except Exception:
                    pass
                try:
                    record.agent.tool_executor.shutdown_processes()
                except Exception:
                    pass
        for record in records:
            thread = record.thread
            if thread is not None and thread is not threading.current_thread() and thread.is_alive():
                thread.join(timeout=5.0)
        for record in records:
            with self._lock:
                agent = record.agent
                log = record.event_log
                record.agent = None
                record.event_log = None
                if record.running:
                    record.running = False
                    record.ended_at = record.ended_at or time.time()
                    record.exit_code = 130
                    record.outcome = TurnOutcome.USER_INTERRUPTED.value
            self._close_handles(agent, log)
        if clear:
            with self._lock:
                self._records.clear()
        self._emit_status(force=True)

    @staticmethod
    def _close_handles(agent: Any, event_log: _SubagentEventLog | None) -> None:
        if agent is not None:
            try:
                agent.close()
            except Exception:
                pass
        if event_log is not None:
            event_log.close()

    def _emit_status(self, *, force: bool = False) -> None:
        if self._on_status_change is not None:
            try:
                self._on_status_change(force)
            except Exception:
                pass
