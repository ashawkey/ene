"""Standalone web hub for ene live sessions.

A single ``ene hub`` process owns the public port (the one exposed via a
Cloudflare tunnel), serves the browser UI, and manages live sessions directly:
it can start new workers, attach to existing ones, and detach from them again.

The hub is a *client* of each live worker, exactly like a terminal: attaching
takes the worker's single attachment slot over the framed loopback protocol in
:mod:`ene.live` (see :class:`~ene.hub.link.WorkerLink`). A session therefore has
exactly one owner — a terminal or the hub, never both.

Client surface: browsers authenticate with the shared token (``/api/login``),
call the ``/api/*`` endpoints to list, create, attach, and detach sessions, and
open ``/api/ws`` — either as a control channel (session list) or, with a
``session=<id>`` query param, as a per-session event stream.
Browser terminals (:mod:`ene.hub.terminal`) are created over REST and
streamed over ``/api/sessions/<id>/terminals/<terminal>/ws``.

Note: no ``from __future__ import annotations`` here — FastAPI must evaluate
endpoint annotations eagerly, and ``fastapi`` types are only imported inside
``_create_app``.
"""

import asyncio
import errno
import hmac
import json
import math
import os
import secrets
import socket
import threading
import time
from collections import OrderedDict, defaultdict, deque
from concurrent.futures import ThreadPoolExecutor
from contextlib import asynccontextmanager
from pathlib import Path
from urllib.parse import quote, urlsplit

from prompt_toolkit.document import Document
from starlette.websockets import WebSocketDisconnect, WebSocketState

from ene.hub import files as hubfiles
from ene.hub import git_ops as hubgit
from ene.hub import library as hublibrary
from ene.hub import transfers as hubtransfers
from ene.hub.link import WorkerLink
from ene.hub.sharing import MAX_SHARE_MEMBERS, ShareGrant, ShareLimitError, ShareMode, ShareStore
from ene.hub.terminal import SUPPORTED as TERMINALS_SUPPORTED
from ene.hub.terminal import TerminalError, TerminalManager, clamp_size
from ene.live import (
    LiveBusyError,
    LiveError,
    REQUEST_TIMEOUT,
    _atomic_write,
    find_conversation,
    kill_session,
    list_records,
    merge_indicator_update,
    start_session,
    wait_session_stopped,
)
from ene.plan import normalize_plan
from ene.starred import (
    StarredError,
    build_resume_launch,
    canonical_workspace,
    describe_starred,
    list_starred,
    star_from_record,
    star_session,
    starred_stat,
    sync_starred_metadata,
    unstar_session,
    validate_conversation_id,
)
from ene.terminal import AtFileCompleter
from ene.translate import (
    MAX_TRANSLATE_TEXT_CHARS,
    TRANSLATION_LANGUAGES,
    TranslationCache,
    translate_text,
)
from ene.utils.io import (
    OWNER_ONLY_COMMANDS as _OWNER_ONLY_COMMANDS,
    AgentEvent, EventHub, is_slash_command, shared_input_error,
)
from ene.utils.persistence import atomic_write_json


COOKIE_NAME = "ene_web_session"
SESSION_TTL = 12 * 60 * 60
MAX_SESSIONS = 32               # browser login sessions (not live sessions)
LOGIN_EXPIRED = (
    "Your sign-in has expired or the hub restarted. Reload the page and sign in again."
)
CSRF_MISMATCH = (
    "This page's security token is out of date, possibly from signing in "
    "in another tab. Reload the page and try again."
)
# Concurrent browser websockets. Each open browser page holds one control
# socket plus one socket per attached session (all kept open so tab switching
# is instant), so this must comfortably exceed (sessions + 1) * pages across
# multiple devices.
MAX_CLIENTS = 512
LOGIN_RATE_WINDOW = 60          # seconds
LOGIN_RATE_LIMIT = 8            # attempts per window per IP
EVENT_WAIT_TIMEOUT = 1.0        # fallback re-check interval for browser readers
# Events replayed when a browser opens a session, and per older page it
# requests while scrolling back (pages are extended to a turn boundary).
HISTORY_PAGE_EVENTS = 300
PREVIEW_LIMIT = 160             # longest last-user-message preview sent to browsers
MAX_BODY_BYTES = 4096
MAX_ORDER_IDS = 1000            # session ids kept in the saved sidebar order
MAX_ORDER_BODY_BYTES = 64 * 1024
MAX_ANSWER_BYTES = 128 * 1024
LOOPBACK_HOST = "127.0.0.1"
HUB_BIND_HOST = "0.0.0.0"
DEFAULT_HUB_PORT = 8765
REGISTRY_POLL_INTERVAL = 2.0    # live-session registry refresh period
MAX_CREATE_BODY_BYTES = 8192
MAX_UPLOAD_CHECK_BYTES = 512 * 1024
# Uploads streaming at once across all browsers; more are refused with 429.
MAX_ACTIVE_UPLOADS = 8
# Upload bytes gathered before each disk write (writes run off the loop).
UPLOAD_WRITE_BYTES = 1024 * 1024
# Browser actions remembered per session so a client that re-sends after a
# dropped connection gets the original verdict instead of a duplicate submit.
MAX_REMEMBERED_ACTIONS = 512
MAX_ACTION_ID_LENGTH = 128
MAX_ROUNDS = 500                # round statistics kept per attached session
MAX_TERMINAL_INPUT = 64 * 1024  # largest keyboard/paste frame from a browser
MAX_TERMINAL_BACKLOG = 4 * 1024 * 1024  # unsent output before a slow viewer is dropped
TERMINAL_REDRAW_NUDGE = 0.1  # seconds a reconnect shifts a busy terminal's size
# Largest websocket frame a browser may send; a bigger one closes its socket
# with 1009, so the state frame reports this limit for the UI to check first.
MAX_WS_FRAME_BYTES = 256 * 1024
# Close code for a websocket whose Origin does not match its Host — usually a
# reverse proxy that rewrites Host. Distinct from 4403 (signed out), which
# sends the browser back to the sign-in page.
CLOSE_BAD_ORIGIN = 4400
ORIGIN_WARNING_INTERVAL = 60.0  # seconds between logged origin rejections
# Threads that relay browser actions to workers, kept apart from the default
# executor so slow file, git, or index work cannot delay a submit.
ACTION_THREADS = 8
# Independent hub-side reply translation workers & request body limit
# (1 MiB comfortably accommodates 200k CJK UTF-8 chars + JSON framing).
TRANSLATE_THREADS = 4
MAX_TRANSLATE_BODY_BYTES = 1024 * 1024
# Events that can change an attached session's list entry (state, title, preview).
_SUMMARY_EVENTS = frozenset({
    "operation_start", "operation_end", "pending_set", "pending_cleared",
    "background_status", "session_meta", "model_changed", "user_message",
    "prompt_open", "prompt_resolved", "timeline_reset",
})

# A read-only stream is the conversation, not the whole worker event bus.
# Use the same projection for replay, live events and paged history. In
# particular, draft text and background process commands/logs are not public.
_READ_TIMELINE_EVENTS = frozenset({
    "user_message", "assistant_message", "assistant_delta", "thinking", "thinking_delta",
    "tool_start", "tool_result", "diff", "output", "system", "warning", "error",
    "timeline_reset", "operation_start", "operation_end", "round_stats", "round_history",
    "plan_update",
})

# Slash commands handled by the hub itself rather than forwarded to the worker
# (mirrors LiveTerminal.LOCAL_COMMANDS for browser clients).
HUB_COMMANDS = {
    "clear": "Close the current session and start a new unnamed live session",
}


def _collab_submit_error(text: str) -> str | None:
    return shared_input_error(text, _OWNER_ONLY_COMMANDS)


def _guest_input_visible(data: dict) -> bool:
    # Status snapshots and older journal records need not carry provenance.
    # Inspect the whole input, never a truncated preview or a source label.
    text = data.get("text", "")
    return not data.get("owner_only") and isinstance(text, str) and _collab_submit_error(text) is None


def _guest_round(record: dict) -> dict:
    # Statistics can outlive a withdrawn turn. Its opener is not authoritative
    # transcript text, even in an otherwise current worker snapshot.
    return {**record, "prompt": ""}


def _guest_rounds(records: object) -> list[dict]:
    return [_guest_round(r) for r in records if isinstance(r, dict)] if isinstance(records, list) else []


def _collab_summary(summary: dict) -> dict:
    # A truncated worker preview has neither provenance nor a transcript cursor.
    result = {**summary, "preview": ""}
    result.pop("starred", None)
    result.pop("share_epoch", None)
    return result


def _browser_event(event: AgentEvent, mode: ShareMode | None) -> dict | None:
    """One projection for live delivery, reconnect replay and older pages."""
    if mode is not None:
        if event.data.get("owner_only"):
            return None
        if event.type in {"user_message", "pending_set", "pending_cleared", "draft_set"}:
            if not _guest_input_visible(event.data):
                return None
        command = event.data.get("command")
        if command is True or "command_name" in event.data:
            name = event.data.get("command_name")
            if (mode == "read" or command is not True or not isinstance(name, str)
                    or not is_slash_command(name) or len(name.split()) != 1
                    or name.strip().lower() in _OWNER_ONLY_COMMANDS):
                return None
        elif event.type in {"output", "system", "error", "warning", "debug"} and command is not False:
            # Older workers didn't classify every free-form notice. Even a
            # plain system line may be an auth result, not conversation text.
            return None
        if mode == "read" and event.type not in _READ_TIMELINE_EVENTS:
            return None
        if event.type in {"round_stats", "round_progress"}:
            return {**event.to_dict(), "data": _guest_round(event.data)}
        if event.type == "round_history":
            return {**event.to_dict(), "data": {"rounds": _guest_rounds(event.data.get("rounds"))}}
        if event.type == "session_forked":
            return None
        if event.type == "prompt_open" and event.data.get("kind") != "choice":
            return None
        if event.type == "prompt_resolved":
            # Closing a prompt doesn't require relaying the owner's typed answer.
            return {**event.to_dict(), "data": {"id": event.data.get("id", "")}}
    return event.to_dict()


def _is_clear_command(text: str) -> bool:
    """Whether *text* invokes the hub-local ``/clear`` command."""
    stripped = text.strip()
    if not is_slash_command(stripped):
        return False
    return stripped.split(maxsplit=1)[0].lower() == "/clear"


# Discovery file: written by the hub so a second ``ene hub`` can detect that
# one is already running on this machine.
HUB_INFO_PATH = Path.home() / ".ene" / "hub.json"
# The browser-arranged sidebar order, kept across hub restarts.
HUB_ORDER_PATH = Path.home() / ".ene" / "hub-order.json"


def _clean_order(ids: object) -> list[str]:
    """Distinct non-empty string ids, in order, capped at MAX_ORDER_IDS."""
    if not isinstance(ids, list):
        return []
    return list(dict.fromkeys(i for i in ids if isinstance(i, str) and i))[:MAX_ORDER_IDS]


def _load_order() -> list[str]:
    """The saved sidebar order; a missing or malformed file is no order."""
    try:
        data = json.loads(HUB_ORDER_PATH.read_text(encoding="utf-8"))
    except (OSError, UnicodeError, json.JSONDecodeError):
        return []
    return _clean_order(data.get("order")) if isinstance(data, dict) else []


def _local_ipv4() -> str:
    """Return the IPv4 address used by this machine's default route."""
    try:
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as sock:
            # UDP connect only selects a route; it sends no traffic.
            sock.connect(("8.8.8.8", 80))
            return str(sock.getsockname()[0])
    except OSError:
        try:
            return socket.gethostbyname(socket.gethostname())
        except OSError:
            return LOOPBACK_HOST


def read_hub_info() -> dict | None:
    """Return the hub info file's contents, or ``None`` if absent/corrupt.

    This is a plain file read with no liveness check — the file can be stale if
    a previous hub crashed without cleaning up. Callers should use
    :func:`discover_hub`; the hub itself uses this to reclaim its own file.
    """
    try:
        info = json.loads(HUB_INFO_PATH.read_text(encoding="utf-8"))
        return info if isinstance(info, dict) else None
    except (OSError, json.JSONDecodeError):
        return None


def _hub_reachable(host: str, port: int, timeout: float = 0.5) -> bool:
    try:
        with socket.create_connection((host, int(port)), timeout=timeout):
            return True
    except (OSError, ValueError, OverflowError):
        return False


def discover_hub(port: int = DEFAULT_HUB_PORT) -> dict | None:
    """Return a *reachable* hub's connection info, or ``None``.

    Guards against a stale ``hub.json`` left by a crashed hub: the recorded
    endpoint is probed and ignored if nothing is listening. A cross-platform
    TCP probe is used deliberately — ``os.kill(pid, 0)`` is not a safe liveness
    check on Windows, where it terminates the target process.
    """
    info = read_hub_info()
    if not info:
        return None
    if not _hub_reachable(info.get("host", LOOPBACK_HOST), info.get("port", 0)):
        return None
    return info


def _context_snapshot(data: dict | None) -> dict | None:
    if not isinstance(data, dict):
        return None
    raw_efforts = data.get("reasoning_efforts")
    efforts = (
        [item for item in raw_efforts if isinstance(item, str) and item]
        if isinstance(raw_efforts, list)
        else []
    )
    return {
        **{
            key: int(data.get(key, 0))
            for key in (
                "context_tokens", "context_limit", "input_tokens",
                "output_tokens", "cached_tokens",
            )
        },
        **{
            key: data[key]
            for key in ("model", "model_icon", "reasoning_effort")
            if isinstance(data.get(key), str)
        },
        **({"reasoning_efforts": efforts} if efforts else {}),
    }


def _record_state(record: dict) -> str:
    """Describe a live record the same way the terminal session picker does."""
    if record.get("status", "ready") != "ready":
        return str(record.get("status", "starting"))
    if record.get("awaiting_input"):
        return "input"
    if record.get("busy"):
        return "working"
    if record.get("needs_attention", not record.get("busy")):
        return "done"
    return "waiting"


def _count(value: object) -> int:
    """Non-negative integer count from untrusted worker data."""
    return max(0, int(value)) if isinstance(value, (int, float)) and not isinstance(value, bool) else 0


def _registry_digest(records: list[dict]) -> list[tuple]:
    """Reduce records to the fields the browser session list actually shows."""
    return [
        (
            record.get("runtime_id", ""),
            record.get("name", ""),
            record.get("workspace", ""),
            record.get("model", ""),
            record.get("conversation_id", ""),
            record.get("share_epoch"),
            record.get("share_mutations_v1") is True,
            "unreachable_since" in record,
            record.get("status", ""),
            bool(record.get("attached")),
            record.get("attached_by", ""),
            record.get("last_user_message", ""),
            _record_state(record),
            _count(record.get("watchers")),
            _count(record.get("background")),
        )
        for record in records
    ]


def _prompt_summary(data: dict) -> dict:
    """An open agent question, from a status snapshot or ``prompt_open``."""
    prompt = {
        "id": data.get("id", ""),
        "kind": data.get("kind", "text"),
        "message": data.get("message", ""),
        "choices": list(data.get("choices", []) or []),
        "default": data.get("default", ""),
    }
    if prompt["kind"] == "choice":
        prompt["options"] = [
            {
                "label": option["label"],
                **(
                    {"description": option["description"]}
                    if isinstance(option.get("description"), str) else {}
                ),
            }
            for option in data.get("options", []) or []
            if isinstance(option, dict) and isinstance(option.get("label"), str)
        ]
        prompt["multiple"] = bool(data.get("multiple"))
        prompt["allow_other"] = bool(data.get("allow_other"))
    return prompt


def _plan_snapshot(value: object) -> list[dict]:
    """The live task plan, from untrusted worker data."""
    plan = normalize_plan(value)
    return plan if isinstance(plan, list) else []


def _pending_summary(data: dict) -> dict:
    """The queued-message fields the browser needs, from a status or event."""
    ready_at = data.get("ready_at")
    return {
        "id": data.get("id", ""),
        "text": data.get("text", ""),
        "source": data.get("source", ""),
        "action_id": data.get("action_id"),
        "appendable": bool(data.get("appendable")),
        **({"owner_only": True} if data.get("owner_only") else {}),
        "steer": data.get("steer") is not False,
        "ready_at": ready_at if isinstance(ready_at, (int, float)) else None,
    }


def _process_snapshot(value: object) -> dict:
    """Normalize structured process activity received from a live worker."""
    if not isinstance(value, dict):
        return {"running": 0, "finished": 0, "processes": []}
    items = value.get("processes")
    return {
        "running": int(value.get("running", 0))
        if isinstance(value.get("running"), (int, float)) else 0,
        "finished": int(value.get("finished", 0))
        if isinstance(value.get("finished"), (int, float)) else 0,
        "processes": [
            {
                "process_id": item.get("process_id", ""),
                "label": item.get("label", ""),
                "command": item.get("command") if isinstance(item.get("command"), str) else "",
                "elapsed_seconds": item.get("elapsed_seconds", 0),
                "last_line": item.get("last_line", ""),
                "watching": item.get("watching") is True,
                "status": "exited" if item.get("status") == "exited" else "running",
                "exit_code": item.get("exit_code")
                if isinstance(item.get("exit_code"), int) else None,
                "log_bytes": _count(item.get("log_bytes")),
                "events_bytes": _count(item.get("events_bytes")),
                "kind": "agent" if item.get("kind") == "agent" else "shell",
            }
            for item in items or []
            if isinstance(item, dict)
            and isinstance(item.get("process_id"), str)
            and isinstance(item.get("label"), str)
            and isinstance(item.get("elapsed_seconds"), (int, float))
            and isinstance(item.get("last_line"), str)
        ] if isinstance(items, list) else [],
    }


class RemoteSession:
    """A live worker currently attached by the hub.

    Holds a hub-local :class:`EventHub` that browsers subscribe to. Incoming
    worker events are *re-published* here (re-sequenced with hub-local seqs),
    so all of the browser-facing replay/reconnect logic is reused unchanged.
    The worker's own seq/stream_id never reach the browser.
    """

    def __init__(self, session_id: str, meta: dict):
        self.id = session_id
        self.meta = meta                 # {title, name, cwd, model}
        self.link: WorkerLink | None = None
        self.share_epoch = ""  # never invent an identity on behalf of a worker
        self.share_mutations_v1 = False
        self.on_share_ready = None
        self.on_timeline_reset = None
        # Replaced with the Hub registry lock before a worker reader starts.
        self._identity_lock = threading.RLock()
        self.on_share_boundary = None
        # The transcript lets browsers scroll back through the conversation
        # after its tool activity has left the bounded buffer.
        self.events = EventHub(keep_transcript=True)
        # Derived UI state, tracked from the event stream (mirrors what the
        # single-agent server pulls from its brokers).
        self.prompt: dict | None = None
        self.plan: list[dict] = []
        self.pending: dict | None = None
        self.operation_id: str | None = None
        self.process_status = ""
        self.processes = _process_snapshot(None)
        self.watchers = 0
        self.background = 0
        self.context_status: dict | None = None
        self.active_indicator: dict | None = None
        self.commands: dict[str, str] = dict(HUB_COMMANDS)
        self.info: dict[str, str] = {}
        # Per-round statistics, owned and persisted by the agent; the hub only
        # relays them (see ``round_stats`` / ``round_history`` events).
        # ``active_round`` is the running round's latest ``round_progress``
        # snapshot (just ``started_at`` before the first one).
        self.rounds: list[dict] = []
        self.active_round: dict | None = None
        # Called when the summary shown in session lists may have changed, so
        # browsers see working/waiting/done flips at once rather than on the
        # next registry poll.
        self.on_summary_change = None
        # Called with a runtime ID when the worker forks into a new live
        # session (``session_forked``), so the hub can open it.
        self.on_forked = None
        # action key -> future resolving to the forwarded verdict (see
        # Hub._deduplicated_forward). Lives on the event loop only.
        self.actions: OrderedDict[tuple, asyncio.Future] = OrderedDict()
        # Browser sockets currently viewing this session (active pane, visible
        # tab). Guarded by _viewers_lock so summary() can read it safely from
        # any thread.
        self._active_viewers: set[object] = set()
        self._viewers_lock = threading.Lock()
        # Async wakeup for browser readers. Events are published on the event
        # loop (via ingest), so browsers wait on this instead of parking a
        # thread-pool worker per open session.
        self._notify = asyncio.Event()
        self._loop: asyncio.AbstractEventLoop | None = None

    def set_viewer(self, token: object, active: bool) -> bool:
        """Mark *token* as actively viewing this session (or not); return True
        when the viewer count changed."""
        with self._viewers_lock:
            before = len(self._active_viewers)
            if active:
                self._active_viewers.add(token)
            else:
                self._active_viewers.discard(token)
            changed = len(self._active_viewers) != before
        return changed

    @property
    def viewers(self) -> int:
        with self._viewers_lock:
            return len(self._active_viewers)

    def reset(self) -> None:
        """Start a fresh event stream (new stream_id) on (re)attach."""
        self.events = EventHub(keep_transcript=True)
        self.prompt = None
        self.plan = []
        self.pending = None
        self.operation_id = None
        self.process_status = ""
        self.processes = _process_snapshot(None)
        self.watchers = 0
        self.background = 0
        self.context_status = None
        self.active_indicator = None
        self.commands = dict(HUB_COMMANDS)
        self.info = {}
        self.rounds = []
        self.active_round = None
        self.actions.clear()

    def touch(self) -> None:
        """Wake browser readers (safe to call from any thread)."""
        loop = self._loop
        if loop is None:
            return
        try:
            loop.call_soon_threadsafe(self._notify.set)
        except RuntimeError:
            # The server loop can close between this check and the call; a
            # wakeup for readers that no longer exist is simply dropped.
            pass

    async def wait_events(self, after_seq: int, timeout: float) -> list:
        """Return events with ``seq > after_seq``, waiting up to *timeout*.

        Uses a clear-then-recheck sequence so a publish that races the wait is
        never lost; the *timeout* is only a fallback re-check, not the norm.
        """
        events = self.events.after(after_seq)
        if events:
            return events
        self._notify.clear()
        events = self.events.after(after_seq)
        if events:
            return events
        try:
            await asyncio.wait_for(self._notify.wait(), timeout)
        except asyncio.TimeoutError:
            pass
        return self.events.after(after_seq)

    def attach_status(self, status: dict) -> None:
        with self._identity_lock:
            self.hydrate(status)
            self.share_mutations_v1 = status.get("share_mutations_v1") is True
            epoch = status.get("share_epoch")
            self.share_epoch = epoch if self.share_mutations_v1 and isinstance(epoch, str) and epoch.strip() else ""

    def hydrate(self, status: dict) -> None:
        """Seed derived state from a worker's attach payload.

        The worker reports its live state (open prompt, queued message, running
        operation, indicator, context) before replaying history, so a browser
        that connects mid-round sees the truth immediately rather than waiting
        for the next event of each kind.
        """
        operation_id = status.get("operation_id")
        self.operation_id = operation_id if isinstance(operation_id, str) else None
        process_status = status.get("process_status", "")
        self.process_status = process_status if isinstance(process_status, str) else ""
        self.processes = _process_snapshot(status.get("processes"))
        self.watchers = _count(status.get("watchers"))
        self.background = _count(status.get("background"))
        self.context_status = _context_snapshot(status.get("context_status"))
        rounds = status.get("rounds")
        self.rounds = (
            [item for item in rounds if isinstance(item, dict)][-MAX_ROUNDS:]
            if isinstance(rounds, list)
            else []
        )
        active_round = status.get("active_round")
        self.active_round = dict(active_round) if isinstance(active_round, dict) else None
        indicator = status.get("active_indicator")
        self.active_indicator = dict(indicator) if isinstance(indicator, dict) else None
        commands = status.get("commands")
        self.commands = {
            **(
                {
                    name: description
                    for name, description in commands.items()
                    if isinstance(name, str) and isinstance(description, str)
                }
                if isinstance(commands, dict)
                else {}
            ),
            **HUB_COMMANDS,
        }
        model = status.get("model")
        if isinstance(model, str) and model:
            self.meta["model"] = model
        startup = status.get("startup")
        self.info = (
            {key: value for key, value in startup.items() if isinstance(value, str)}
            if isinstance(startup, dict)
            else {}
        )
        prompt = status.get("active_prompt")
        self.prompt = _prompt_summary(prompt) if isinstance(prompt, dict) else None
        self.plan = _plan_snapshot(status.get("plan"))
        pending = status.get("pending")
        self.pending = _pending_summary(pending) if isinstance(pending, dict) else None
        preview = status.get("last_user_message")
        if isinstance(preview, str):
            self.meta["preview"] = preview[:PREVIEW_LIMIT]
        name = status.get("name")
        if isinstance(name, str):
            self.meta["name"] = name
            self.meta["title"] = name or self.id[:8]
        conversation_id = status.get("conversation_id")
        if isinstance(conversation_id, str):
            self.meta["conversation_id"] = conversation_id

    def ingest(self, event: dict) -> bool:
        """Consume one worker event: update derived state and re-publish it."""
        etype = event.get("type", "")
        data = event.get("data", {}) or {}
        if etype in {"share_boundary", "share_ready", "session_meta", "timeline_reset"}:
            # Serialize identity/title changes with owner snapshots and grant
            # compare-and-bind, but don't lock ordinary transcript traffic.
            with self._identity_lock:
                if etype == "share_ready":
                    epoch, cid, name = (data.get(k) for k in ("share_epoch", "conversation_id", "name"))
                    if (not self.share_mutations_v1 or not isinstance(epoch, str) or not epoch.strip()
                            or not isinstance(cid, str) or not isinstance(name, str)):
                        return False
                    if self.share_epoch and self.share_epoch != epoch and self.on_share_boundary:
                        self.on_share_boundary(self)
                    if self.share_epoch != epoch:
                        self.meta["preview"] = ""
                    self.share_epoch = epoch
                    self.meta.update(conversation_id=cid, name=name, title=name or self.id[:8])
                    if self.on_share_ready:
                        self.on_share_ready(self)
                elif etype == "timeline_reset":
                    self.meta["preview"] = ""
                    if self.on_timeline_reset:
                        self.on_timeline_reset(self)
                elif etype == "share_boundary" or (
                    "conversation_id" in data and data["conversation_id"] != self.meta.get("conversation_id")
                ):
                    self.share_epoch = ""
                    self.meta["preview"] = ""
                    if self.on_share_boundary is not None:
                        self.on_share_boundary(self)
                if etype == "session_meta":
                    for key in ("conversation_id", "name", "title"):
                        if isinstance(data.get(key), str):
                            self.meta[key] = data[key]
            if etype in {"share_ready", "share_boundary"}:
                if self.on_summary_change is not None:
                    self.on_summary_change()
                return False  # worker/Hub control, never a transcript event
        if etype == "prompt_open":
            self.prompt = _prompt_summary(data)
        elif etype == "prompt_resolved":
            self.prompt = None
        elif etype == "plan_update":
            self.plan = _plan_snapshot(data.get("plan"))
        elif etype == "pending_set":
            self.pending = _pending_summary(data)
        elif etype == "pending_cleared":
            if self.pending is not None and self.pending["id"] == data.get("id"):
                self.pending = None
        elif etype == "operation_start":
            self.operation_id = data.get("id")
        elif etype == "operation_end":
            if self.operation_id == data.get("id"):
                self.operation_id = None
        elif etype == "process_status":
            text = data.get("text", "")
            self.process_status = text if isinstance(text, str) else ""
            self.processes = _process_snapshot(data)
        elif etype == "background_status":
            self.watchers = _count(data.get("watchers"))
            self.background = _count(data.get("background"))
        elif etype == "thinking_start":
            self.active_indicator = dict(data)
        elif etype == "thinking_update" and self.active_indicator is not None:
            merge_indicator_update(self.active_indicator, data)
        elif etype == "thinking_stop":
            self.active_indicator = None
        elif etype == "commands":
            commands = data.get("commands")
            if isinstance(commands, dict):
                merged = {
                    **{
                        name: description
                        for name, description in commands.items()
                        if isinstance(name, str) and isinstance(description, str)
                    },
                    **HUB_COMMANDS,
                }
                self.commands = merged
                data = {**data, "commands": merged}
        if etype in {"context_status", "thinking_start"} and isinstance(
            data.get("context_tokens"), (int, float)
        ):
            self.context_status = _context_snapshot(data)
        elif etype == "model_changed":
            model = data.get("model")
            if isinstance(model, str) and model:
                self.meta["model"] = model
        elif etype == "user_message":
            text = data.get("text")
            if isinstance(text, str):
                self.meta["preview"] = " ".join(text.split())[:PREVIEW_LIMIT]
        timestamp = event.get("timestamp")
        if not isinstance(timestamp, (int, float)) or isinstance(timestamp, bool):
            timestamp = time.time()
        if etype == "operation_start":
            self.active_round = {"started_at": float(timestamp)}
        elif etype == "operation_end":
            self.active_round = None
        elif etype == "round_progress" and isinstance(data.get("id"), str):
            self.active_round = dict(data)
        elif etype == "round_stats" and isinstance(data.get("id"), str):
            self.rounds = [item for item in self.rounds if item.get("id") != data["id"]]
            self.rounds = [*self.rounds, dict(data)][-MAX_ROUNDS:]
        elif etype == "round_history":
            rounds = data.get("rounds")
            if isinstance(rounds, list):
                self.rounds = [item for item in rounds if isinstance(item, dict)][-MAX_ROUNDS:]
        if etype == "session_forked" and self.on_forked is not None:
            runtime_id = data.get("runtime_id")
            if isinstance(runtime_id, str) and runtime_id:
                try:
                    self.on_forked(runtime_id)
                except Exception:
                    pass
        self.events.publish_at(etype, dict(data), float(timestamp))
        self.touch()
        if etype in _SUMMARY_EVENTS and self.on_summary_change is not None:
            try:
                self.on_summary_change()
            except Exception:
                pass
        return etype == "session_meta"

    def summary(self) -> dict:
        return {
            "id": self.id,
            "title": self.meta.get("title", self.id),
            "name": self.meta.get("name", ""),
            "cwd": self.meta.get("cwd", ""),
            "model": self.meta.get("model", ""),
            "host": self.meta.get("host", ""),
            "conversation_id": self.meta.get("conversation_id", ""),
            "preview": self.meta.get("preview", ""),
            "attached_by": "web",
            # Mirrors Worker._derive_state: a question awaits an answer; a
            # round is running; nothing runs in the foreground but background
            # work or queued input remains; or the session waits for the user.
            "state": (
                "input" if self.prompt is not None
                else "working" if self.operation_id is not None
                else "waiting"
                if self.pending is not None or self.watchers or self.background
                else "done"
            ),
            "watchers": self.watchers,
            "background": self.background,
            "viewers": self.viewers,
        }


class Hub:
    def __init__(
        self,
        *,
        port: int = 8765,
        token: str | None = None,
        console=None,
    ):
        self.host = HUB_BIND_HOST
        self.local_ipv4 = _local_ipv4()
        self.fqdn = socket.getfqdn()
        # Shown in the browser header and tab title to tell hubs apart.
        self.hostname = socket.gethostname() or self.local_ipv4
        self.port = port
        self.token = token or secrets.token_urlsafe(32)
        self.console = console

        # Sessions this hub has attached, keyed by worker runtime_id.
        self._sessions: dict[str, RemoteSession] = {}
        # Sessions currently executing a hub-side /clear replacement.
        self._clearing: set[str] = set()
        self._registry_lock = threading.RLock()
        self._refresh_lock = threading.Lock()
        # Serialized polls consume this set under _registry_lock. Changes to
        # a slot during sampling outrank that slot's probe (even its absence).
        self._poll_changes: set[str] = set()
        self._shares = ShareStore(self._registry_lock, self._share_epoch_locked, self._notify_control)
        # Last polled snapshot of every live session on this machine, attached
        # by this hub or not.
        self._records: list[dict] = []
        # Global starred-session index snapshot and stat marker, kept in sync
        # with ~/.ene/starred.json by the registry poller and mutations.
        self._starred: list[dict] = []
        self._starred_stat: tuple[int, int] | None = None
        self._poll_stop = threading.Event()
        self._poll_thread: threading.Thread | None = None
        # Serializes attach/detach so two concurrent browser requests cannot
        # both open a link to the same worker (the second would take the slot
        # the first just registered, and leak a connection).
        self._attach_lock = threading.Lock()
        # Sidebar order shared by every browser (runtime ids; guarded by the
        # registry lock). Loaded at app startup; writes are serialized.
        self._order: list[str] = []
        self._order_lock = threading.Lock()
        # Published on every registry change so control-channel browsers refresh.
        self._control = EventHub()
        self._control_notify = asyncio.Event()
        # The uvicorn event loop, captured at startup; used to wake async
        # browser readers from any thread.
        self._loop: asyncio.AbstractEventLoop | None = None

        # Browser auth state.
        self._logins: dict[str, tuple[float, str]] = {}
        self._login_attempts: dict[str, deque] = defaultdict(deque)
        self._login_lock = threading.Lock()
        self._clients = 0
        self._client_lock = threading.Lock()
        self._path_completers: dict[str, AtFileCompleter] = {}
        self._path_completion_lock = threading.Lock()
        self._text_search = hubfiles.TextSearch()
        self._action_executor = ThreadPoolExecutor(
            max_workers=ACTION_THREADS, thread_name_prefix="ene-hub-action"
        )
        self._translate_executor = ThreadPoolExecutor(
            max_workers=TRANSLATE_THREADS, thread_name_prefix="ene-hub-translate"
        )
        self._translate_cache = TranslationCache()
        # Browser terminals, owned by the hub and closed with their session.
        self.terminals = TerminalManager()
        # Message attachments not yet referenced by a delivered message, per
        # session: (workspace, relative path). Deleted when the session ends.
        self._attachments: dict[str, set[tuple[str, str]]] = {}
        self._attachment_lock = threading.Lock()
        self._active_uploads = 0
        # Rejection reasons for in-flight prompt_response / prompt_cancel frames
        # (keyed by payload id on the event loop) so prompt_ack carries them.
        self._prompt_errors: dict[int, str] = {}

        self._thread: threading.Thread | None = None
        self._server = None
        self._lifecycle_lock = threading.Lock()
        self.app = self._create_app()

    @property
    def ipv4_url(self) -> str:
        return f"http://{self.local_ipv4}:{self.port}"

    @property
    def fqdn_url(self) -> str:
        return f"http://{self.fqdn}:{self.port}"

    # -- logging ------------------------------------------------------------

    def _log(self, msg: str) -> None:
        # Logging must never break a connection (e.g. a console encoding error).
        if self.console is not None:
            try:
                self.console.system(msg)
            except Exception:
                pass

    def _log_dim(self, msg: str) -> None:
        if self.console is not None:
            try:
                self.console.debug(msg)
            except Exception:
                pass

    # -- registry -----------------------------------------------------------

    def _session_list(self) -> list[dict]:
        """Every live session on this machine, attached by this hub or not.

        Sessions this hub has attached report their live derived state; the
        rest are described from their registry record, which already tracks
        worker-side state and terminal ownership.
        """
        with self._registry_lock:
            records = list(self._records)
            by_id = {r.get("runtime_id"): r for r in records}
            attached = {
                sid: {**s.summary(), "share_epoch": self._snapshot_epoch(by_id.get(sid), s)}
                for sid, s in self._sessions.items()
            }
            order = list(self._order)
            starred = list(self._starred)
        starred_set = {
            (item.get("workspace", ""), item.get("conversation_id", ""))
            for item in starred
        }
        listing: list[dict] = []
        seen: set[str] = set()
        for record in records:
            runtime_id = str(record.get("runtime_id", ""))
            seen.add(runtime_id)
            summary = attached.get(runtime_id)
            if summary is not None:
                # Keep the record's workspace, which the worker owns. The
                # model follows live `model_changed` events, which arrive
                # before the next registry poll.
                cwd = record.get("workspace", summary["cwd"])
                cid = summary.get("conversation_id", "") or record.get("conversation_id", "")
                summary = {
                    **summary,
                    "cwd": cwd,
                    "conversation_id": cid,
                    "model": summary["model"] or record.get("model", ""),
                    "starred": (cwd, cid) in starred_set,
                }
                listing.append(summary)
                continue
            name = record.get("name") or runtime_id[:8]
            cwd = record.get("workspace", "")
            cid = record.get("conversation_id", "")
            listing.append({
                "id": runtime_id,
                "title": name,
                "share_epoch": self._snapshot_epoch(record, None),
                "name": record.get("name", ""),
                "cwd": cwd,
                "model": record.get("model", ""),
                "host": "",
                "conversation_id": cid,
                "preview": str(record.get("last_user_message", ""))[:PREVIEW_LIMIT],
                "attached_by": (
                    record.get("attached_by", "terminal")
                    if record.get("attached")
                    else ""
                ),
                "state": _record_state(record),
                "watchers": _count(record.get("watchers")),
                "background": _count(record.get("background")),
                "starred": (cwd, cid) in starred_set,
            })
        # A session attached by this hub is authoritative even if the poll
        # snapshot predates it.
        for runtime_id, summary in attached.items():
            if runtime_id not in seen:
                cwd = summary.get("cwd", "")
                cid = summary.get("conversation_id", "")
                listing.append({**summary, "starred": (cwd, cid) in starred_set})
        # Arranged sessions first, in their saved order; the rest keep
        # registry (creation) order after them.
        rank = {runtime_id: index for index, runtime_id in enumerate(order)}
        listing.sort(key=lambda item: rank.get(item["id"], len(rank)))
        return listing

    def _starred_list(self) -> list[dict]:
        """Stopped starred sessions, newest starred first.

        Live starred sessions stay in their regular live group with a star
        marker rather than being listed twice.
        """
        with self._registry_lock:
            starred = list(self._starred)
            records = list(self._records)
            attached = list(self._sessions.values())
        live_keys: set[tuple[str, str]] = set()
        for record in records:
            ws = record.get("workspace", "")
            cid = record.get("conversation_id", "")
            if ws and cid:
                live_keys.add((ws, cid))
        for session in attached:
            ws = str(session.meta.get("cwd", ""))
            cid = str(session.meta.get("conversation_id", ""))
            if ws and cid:
                live_keys.add((ws, cid))
        return [
            {
                "workspace": item["workspace"],
                "conversation_id": item["conversation_id"],
                "name": item.get("name", ""),
                "model": item.get("model", ""),
                "persona": item.get("persona", ""),
                "reasoning_effort": item.get("reasoning_effort", ""),
                "starred_at": item.get("starred_at", 0.0),
                "updated_at": item.get("updated_at", 0.0),
                "preview": item.get("preview", ""),
                "available": bool(item.get("available")),
            }
            for item in starred
            if (item["workspace"], item["conversation_id"]) not in live_keys
        ]

    def _owner_summary(self, session: RemoteSession) -> dict:
        with self._registry_lock:
            summary = session.summary()
            # An attach/create result may already have been unpublished. Don't
            # label that old title with its replacement's current epoch.
            summary["share_epoch"] = (
                self._share_epoch_locked(session.id) if self._sessions.get(session.id) is session else ""
            )
            starred_set = {
                (item.get("workspace", ""), item.get("conversation_id", ""))
                for item in self._starred
            }
        key = (summary.get("cwd", ""), summary.get("conversation_id", ""))
        return {**summary, "starred": key in starred_set}

    def _refresh_starred(self, *, force: bool = False) -> bool:
        """Reload the starred-session cache when ``starred.json`` changed."""
        stat = starred_stat()
        with self._registry_lock:
            same = stat == self._starred_stat
        if not force and same:
            return False
        try:
            entries = describe_starred()
        except Exception:
            return False
        with self._registry_lock:
            changed = entries != self._starred or stat != self._starred_stat
            self._starred = entries
            self._starred_stat = stat
        return changed

    def reorder_sessions(self, ids: list[str]) -> None:
        """Put ``ids`` first in the shared order and save it.

        Ids not given keep their relative order after them; sessions no
        longer live are dropped. Raises :class:`OSError` when saving fails,
        in which case the new order still applies until the hub stops.
        """
        live = {item["id"] for item in self._session_list()}
        with self._order_lock:
            with self._registry_lock:
                merged = _clean_order([*ids, *self._order])
                self._order = [i for i in merged if i in live]
                order = list(self._order)
            self._notify_control()
            atomic_write_json(HUB_ORDER_PATH, {"order": order})

    def _replace_in_order(self, old_id: str, new_id: str) -> None:
        """Keep a cleared session's sidebar slot for its replacement."""
        with self._order_lock:
            with self._registry_lock:
                if old_id not in self._order:
                    return
                self._order = _clean_order(
                    [new_id if item == old_id else item for item in self._order]
                )
                order = list(self._order)
            try:
                atomic_write_json(HUB_ORDER_PATH, {"order": order})
            except OSError:
                pass

    @staticmethod
    def _snapshot_epoch(record: dict | None, session: RemoteSession | None) -> str:
        """Use an epoch only if all sources of this summary agree on it."""
        epoch = session.share_epoch if session is not None else (record or {}).get("share_epoch")
        if record is not None and (record.get("share_mutations_v1") is not True
                                   or "unreachable_since" in record or record.get("share_epoch") != epoch):
            return ""
        return epoch if isinstance(epoch, str) and epoch.strip() else ""

    def _share_epoch_locked(self, runtime_id: str) -> str | None:
        record = next((r for r in self._records if r.get("runtime_id") == runtime_id), None)
        session = self._sessions.get(runtime_id)
        if session is None and record is None:
            return None
        return self._snapshot_epoch(record, session)

    def refresh_records(self) -> list[dict]:
        """Re-poll the live-session registry and publish any change.

        ``list_records`` probes each worker over TCP, so this must never run on
        the event loop.
        """
        with self._refresh_lock:
            return self._refresh_records()

    def _refresh_records(self) -> list[dict]:
        with self._registry_lock:
            self._poll_changes.clear()
        try:
            records = list_records()
        except Exception:
            # Retain discovery, but do not authorize from a stale status.
            with self._registry_lock:
                records = [{k: v for k, v in r.items() if k != "share_epoch"} for r in self._records]
        with self._registry_lock:
            overtaken = self._poll_changes
            if overtaken:
                records = [r for r in records if r.get("runtime_id") not in overtaken]
                records.extend(r for r in self._records if r.get("runtime_id") in overtaken)
                # list_records supplies creation order for the unarranged sidebar.
                records.sort(key=lambda r: float(r.get("created_at", 0)))
            changed = _registry_digest(records) != _registry_digest(self._records)
            removed = {str(r.get("runtime_id", "")) for r in self._records} - {
                str(r.get("runtime_id", "")) for r in records
            }
            for sid in removed:
                self._shares.clear(sid)
            self._records = records
            for r in records:
                sid = r.get("runtime_id")
                epoch = r.get("share_epoch")
                if sid not in overtaken and isinstance(epoch, str) and "unreachable_since" not in r:
                    # A missing probe isn't evidence of loss.
                    self._shares.observe(sid, epoch)
            self._shares.prune()
            has_starred = bool(self._starred)
        starred_changed = self._refresh_starred(force=changed and has_starred)
        if changed or starred_changed:
            self._notify_control()
        return records

    def _poll_loop(self) -> None:
        while not self._poll_stop.is_set():
            self.refresh_records()
            self._poll_stop.wait(REGISTRY_POLL_INTERVAL)

    # -- attachments --------------------------------------------------------

    def _reset_record_preview(self, session: RemoteSession) -> dict | None:
        # Ordered link callbacks hold _registry_lock; ignore unpublished links.
        if self._sessions.get(session.id) is session:
            self._poll_changes.add(session.id)
            for record in self._records:
                if record.get("runtime_id") == session.id:
                    record["last_user_message"] = ""
                    return record
        return None

    def _share_boundary(self, session: RemoteSession) -> None:
        if self._sessions.get(session.id) is session:
            record = self._reset_record_preview(session)
            if record is not None and "share_epoch" in record:
                record["share_epoch"] = ""
            self._shares.clear(session.id)

    def _share_ready(self, session: RemoteSession) -> None:
        # Keep the new title and epoch together. Missing status stays uncertain.
        record = self._reset_record_preview(session)
        if record is not None and "share_epoch" in record:
            record.update(share_epoch=session.share_epoch, name=session.meta["name"],
                          conversation_id=session.meta["conversation_id"])

    def _member_epoch(self, grant: ShareGrant, sid: str) -> str:
        current = self._shares.get(grant.id, sid)
        if current is None or current.mode != "collab" or current.members[sid] is not grant.members.get(sid):
            raise LiveError("Share no longer valid.")
        return current.members[sid].epoch

    def _member_request(self, grant: ShareGrant, sid: str, link: WorkerLink, action: dict) -> dict:
        # Runs on the dispatch thread, after executor/attachment lock waits.
        with self._registry_lock:
            epoch = self._member_epoch(grant, sid)
            session = self._sessions.get(sid)
            if session is None or session.link is not link:
                raise LiveError("The session is no longer attached.")
            if action.get("type") == "submit":
                # Once dispatched, a disconnect cannot prove non-delivery. Pin
                # references before end/revocation can race the worker's ACK.
                self._keep_attachments(sid, str(action.get("text", "")))
        return link.request({"type": "share_action", "share_epoch": epoch, "action": action})

    def attach_session(self, runtime_id: str, grant: ShareGrant | None = None) -> RemoteSession:
        """Take the worker's attachment slot and stream it to browsers.

        Raises :class:`~ene.live.LiveBusyError` when a terminal owns the
        session and :class:`~ene.live.LiveError` when it cannot be reached.
        """
        with self._attach_lock:
            return self._attach_session(runtime_id, grant)

    def _attach_session(self, runtime_id: str, grant: ShareGrant | None = None) -> RemoteSession:
        with self._registry_lock:
            if grant is not None:
                self._member_epoch(grant, runtime_id)
            existing = self._sessions.get(runtime_id)
            records = list(self._records)
        if existing is not None:
            return existing
        record = next(
            (r for r in records if str(r.get("runtime_id", "")) == runtime_id), None
        )
        if record is None or record.get("status", "ready") != "ready":
            record = next(
                (
                    r for r in self.refresh_records()
                    if str(r.get("runtime_id", "")) == runtime_id
                ),
                None,
            )
        if record is None:
            raise LiveError(f"Live session not found: {runtime_id}")
        if record.get("status", "ready") != "ready":
            raise LiveError(
                f"Live session is still {record.get('status', 'starting')}"
            )

        name = record.get("name") or runtime_id[:8]
        session = RemoteSession(runtime_id, {
            "peer_api": record.get("peer_api"),
            "title": name,
            "name": record.get("name", ""),
            "cwd": record.get("workspace", ""),
            "model": record.get("model", ""),
            "conversation_id": record.get("conversation_id", ""),
            "preview": str(record.get("last_user_message", ""))[:PREVIEW_LIMIT],
        })
        session._loop = self._loop
        session._identity_lock = self._registry_lock
        session.on_summary_change = self._notify_control
        session.on_share_boundary = self._share_boundary
        session.on_share_ready = self._share_ready
        session.on_timeline_reset = self._reset_record_preview
        session.on_forked = lambda fork_id: self._open_fork(runtime_id, fork_id)
        session.link = WorkerLink(
            record,
            on_status=session.attach_status,
            on_event=session.ingest,
            on_closed=lambda: self._on_link_closed(runtime_id, session),
        )
        if grant is None:
            session.link.attach()
        else:
            epoch = self._member_epoch(grant, runtime_id)
            try:
                session.link.attach(epoch)
            except LiveError:
                self.refresh_records()  # a stale probe may have admitted this request
                raise
        with self._registry_lock:
            self._sessions[runtime_id] = session
            self._poll_changes.add(runtime_id)
            self._shares.observe(runtime_id, session.share_epoch)
            self._shares.prune()
            count = len(self._sessions)
        if session.link.stopped.is_set():
            # The worker closed before registration, so _on_link_closed found
            # nothing to drop; undo the registration instead of keeping a ghost.
            with self._registry_lock:
                if self._sessions.get(runtime_id) is session:
                    self._forget_link_status(runtime_id)
            session.link.detach()
            self.refresh_records()
            raise LiveError("Live session closed while attaching")
        self.refresh_records()
        self._notify_control()
        session.touch()
        cwd = record.get("workspace", "")
        self._log(
            f"attached: {name}{f' [{cwd}]' if cwd else ''} "
            f"(session {runtime_id[:8]}, {count} attached)"
        )
        return session

    def detach_session(self, runtime_id: str, grant: ShareGrant | None = None) -> bool:
        """Release the worker's attachment slot, leaving the session running."""
        with self._attach_lock:
            return self._detach_session(runtime_id, grant)

    def _detach_session(self, runtime_id: str, grant: ShareGrant | None = None) -> bool:
        session = self.get_session(runtime_id)
        if session is None:
            return False
        if grant is not None:
            self._release_member_link(session, grant, "detach")
        with self._registry_lock:
            self._sessions.pop(runtime_id, None)
            self._poll_changes.add(runtime_id)
            count = len(self._sessions)
        self.terminals.close_session(runtime_id)
        if grant is None and session.link is not None:
            session.link.detach()
        session.touch()  # unblock browser readers so they re-check
        self._log(
            f"detached: {session.meta.get('title', runtime_id)} "
            f"(session {runtime_id[:8]}, {count} attached)"
        )
        self.refresh_records()
        self._notify_control()
        return True

    def _release_member_link(self, session: RemoteSession, grant: ShareGrant, action: str) -> None:
        link = session.link
        if link is None:
            raise LiveError("The session is no longer attached.")
        result = self._member_request(grant, session.id, link, {"type": action})
        if result.get("ok") is not True:
            raise LiveError(str(result.get("error") or "Shared action rejected."))
        if not link.stopped.wait(REQUEST_TIMEOUT):
            raise LiveError("The worker did not release the attachment.")

    def _on_link_closed(self, runtime_id: str, expected: RemoteSession | None = None) -> None:
        """Drop a session whose worker closed the connection (``/exit``, crash).

        Runs on the link's reader thread, so registry refresh is safe here but
        must stay off the event loop.
        """
        # Owner detach has already unpublished the link and may be joining
        # this reader. Scoped release waits for its verdict before unpublishing.
        if self.get_session(runtime_id) is None:
            return
        with self._attach_lock:
            self._drop_closed_session(runtime_id, expected)

    def _forget_link_status(self, runtime_id: str) -> None:
        # Called under _registry_lock. EOF proves loss of the slot, not the
        # worker. Suspend until a fresh probe establishes which one it was.
        self._sessions.pop(runtime_id)
        self._poll_changes.add(runtime_id)
        for record in self._records:
            if record.get("runtime_id") == runtime_id:
                record.pop("share_epoch", None)
        self._shares.prune()

    def _drop_closed_session(self, runtime_id: str, expected: RemoteSession | None) -> None:
        with self._registry_lock:
            session = self._sessions.get(runtime_id)
            if session is None or (expected is not None and session is not expected):
                return
            self._forget_link_status(runtime_id)
        self.terminals.close_session(runtime_id)
        session.touch()
        self._discard_attachments(runtime_id)
        self._log(
            f"session ended: {session.meta.get('title', runtime_id)} "
            f"(session {runtime_id[:8]})"
        )
        self.refresh_records()
        self._notify_control()

    def create_session(self, options: dict) -> RemoteSession:
        """Start a new live worker and attach to it.

        ``start_session`` blocks until the worker is ready, so callers on the
        event loop must run this in an executor.
        """
        record = start_session(
            name=str(options.get("name", "")),
            workspace=str(options["workspace"]),
            options={
                "model": options.get("model", ""),
                "persona": options.get("persona", ""),
                "verbose": False,
                "stream": True,
                "reasoning_effort": options.get("reasoning_effort") or None,
                "resume": options.get("resume") or None,
            },
        )
        self.refresh_records()
        return self.attach_session(str(record["runtime_id"]))

    def star_live_or_conversation(
        self,
        *,
        runtime_id: str = "",
        workspace: str = "",
        conversation_id: str = "",
    ) -> None:
        """Star a live session (by runtime ID) or a persisted conversation."""
        if runtime_id:
            with self._registry_lock:
                session = self._sessions.get(runtime_id)
                record = next(
                    (r for r in self._records if str(r.get("runtime_id", "")) == runtime_id),
                    None,
                )
            if record is not None:
                star_from_record(record)
            elif session is not None:
                ws = str(session.meta.get("cwd", ""))
                cid = str(session.meta.get("conversation_id", ""))
                if not ws or not cid:
                    raise StarredError("Session has no persisted conversation to star yet")
                star_session(
                    workspace=ws,
                    conversation_id=cid,
                    name=str(session.meta.get("name", "")),
                    model=str(session.meta.get("model", "")),
                )
            else:
                raise LiveError(f"Live session not found: {runtime_id}")
        else:
            star_session(workspace=workspace, conversation_id=conversation_id)
        self._refresh_starred(force=True)
        self._notify_control()

    def unstar_live_or_conversation(
        self,
        *,
        runtime_id: str = "",
        workspace: str = "",
        conversation_id: str = "",
    ) -> bool:
        """Unstar a live session (by runtime ID) or a persisted conversation."""
        if runtime_id:
            with self._registry_lock:
                session = self._sessions.get(runtime_id)
                record = next(
                    (r for r in self._records if str(r.get("runtime_id", "")) == runtime_id),
                    None,
                )
            if record is not None:
                workspace = str(record.get("workspace", ""))
                conversation_id = str(record.get("conversation_id", ""))
            elif session is not None:
                workspace = str(session.meta.get("cwd", ""))
                conversation_id = str(session.meta.get("conversation_id", ""))
            else:
                raise LiveError(f"Live session not found: {runtime_id}")
        removed = unstar_session(workspace, conversation_id)
        self._refresh_starred(force=True)
        self._notify_control()
        return removed

    def resume_starred_session(self, workspace: str, conversation_id: str) -> RemoteSession:
        """Start (or attach if already live) a starred session and attach the hub."""
        ws = canonical_workspace(workspace)
        cid = validate_conversation_id(conversation_id)
        existing = find_conversation(ws, cid)
        if existing is not None:
            session = self.attach_session(str(existing["runtime_id"]))
            self.warm_path_index(session)
            return session
        entry = next(
            (
                item
                for item in list_starred()
                if item["workspace"] == ws and item["conversation_id"] == cid
            ),
            None,
        )
        if entry is None:
            raise StarredError("Starred session not found.")
        name, launch_ws, options = build_resume_launch(entry)
        record = start_session(name=name, workspace=launch_ws, options=options)
        sync_starred_metadata(launch_ws, cid, resumed=True)
        self.refresh_records()
        session = self.attach_session(str(record["runtime_id"]))
        self.warm_path_index(session)
        return session

    def end_session(self, runtime_id: str, grant: ShareGrant | None = None) -> None:
        """Stop a live worker. Refuses one that a terminal currently owns."""
        with self._attach_lock:
            with self._registry_lock:
                if grant is not None:
                    self._member_epoch(grant, runtime_id)
                attached = self._sessions.get(runtime_id)
                records = list(self._records)
            record = next(
                (r for r in records if str(r.get("runtime_id", "")) == runtime_id),
                None,
            )
            if record is None:
                record = next(
                    (
                        r for r in self.refresh_records()
                        if str(r.get("runtime_id", "")) == runtime_id
                    ),
                    None,
                )
            if record is None:
                raise LiveError(f"Live session not found: {runtime_id}")
            if record.get("attached") and not attached and record.get("attached_by", "terminal") != "web":
                raise LiveBusyError("A terminal is attached to this session.")
            if grant is None:
                if attached:
                    self._detach_session(runtime_id)
                kill_session(record)
            elif attached is not None:
                self._release_member_link(attached, grant, "end")
                with self._registry_lock:
                    self._sessions.pop(runtime_id, None)
                    self._poll_changes.add(runtime_id)
                    self._shares.clear(runtime_id)
                self.terminals.close_session(runtime_id)
                attached.touch()
                wait_session_stopped(record)
            else:
                kill_session(record, share_epoch=self._member_epoch(grant, runtime_id))
            self._shares.clear(runtime_id)
        self._discard_attachments(runtime_id)
        self._log(f"ended: {record.get('name') or runtime_id[:8]} (session {runtime_id[:8]})")
        self.refresh_records()
        self._notify_control()

    def clear_session(self, runtime_id: str) -> RemoteSession:
        """Start an unnamed replacement in the same workspace/model, attach it,
        focus it for browsers viewing *runtime_id*, and stop the old session.

        The replacement is started and attached before the old worker is
        stopped, so a startup failure leaves the current session intact.
        """
        with self._registry_lock:
            session = self._sessions.get(runtime_id)
            records = list(self._records)
        if session is None:
            raise LiveError(f"Live session not found: {runtime_id}")
        record = next(
            (r for r in records if str(r.get("runtime_id", "")) == runtime_id),
            None,
        )
        if record is None:
            record = next(
                (
                    r for r in self.refresh_records()
                    if str(r.get("runtime_id", "")) == runtime_id
                ),
                None,
            )

        workspace = str((record or {}).get("workspace") or session.meta.get("cwd") or "")
        if not workspace:
            raise LiveError("Session has no working directory.")

        raw_options = (record or {}).get("options")
        options = dict(raw_options) if isinstance(raw_options, dict) else {}
        options.pop("draft", None)
        options["resume"] = None
        options.setdefault("verbose", False)
        options.setdefault("stream", True)
        if options.get("base_url") is not None:
            # A temporary connection belongs only to its original live session.
            for key in (
                "model", "base_url", "api", "api_key", "api_key_env",
                "model_profile", "context_length", "max_output_tokens",
            ):
                options.pop(key, None)
        else:
            model = str(
                session.meta.get("model")
                or (record or {}).get("model")
                or options.get("model")
                or ""
            )
            options["model"] = model
        context_status = session.context_status
        if isinstance(context_status, dict):
            effort = context_status.get("reasoning_effort")
            if isinstance(effort, str) and effort:
                options["reasoning_effort"] = effort

        new_record = start_session(name="", workspace=workspace, options=options)
        new_id = str(new_record["runtime_id"])
        try:
            self.refresh_records()
            new_session = self.attach_session(new_id)
        except BaseException:
            try:
                kill_session(new_record)
            except Exception:
                pass
            self.refresh_records()
            raise

        self._replace_in_order(runtime_id, new_id)
        self._control.publish("session_focus", id=new_id, source=runtime_id)
        self._notify_control()
        self.warm_path_index(new_session)
        try:
            self.end_session(runtime_id)
        except LiveError as exc:
            self._log(
                f"cleared {runtime_id[:8]} into {new_id[:8]}, "
                f"but could not stop the old session: {exc}"
            )
        return new_session

    def _request_clear(self, runtime_id: str, text: str, action_id: str) -> bool:
        """Accept a browser ``/clear`` submission and run the replacement off
        the WebSocket receive loop so heartbeats stay responsive."""
        with self._registry_lock:
            session = self._sessions.get(runtime_id)
            if session is None:
                return False
            already_clearing = runtime_id in self._clearing
            if not already_clearing:
                self._clearing.add(runtime_id)
        if already_clearing:
            error = "Session is already clearing."
            session.ingest({
                "type": "submission_rejected",
                "data": {"action_id": action_id, "error": error},
            })
            return True

        session.ingest({
            "type": "user_message",
            "data": {"text": text.strip(), "source": "web"},
        })
        session.ingest({"type": "system", "data": {"text": "Starting a new session…"}})

        def run() -> None:
            try:
                self.clear_session(runtime_id)
            except Exception as exc:
                self._log(f"could not clear session {runtime_id[:8]}: {exc}")
                current = self.get_session(runtime_id)
                if current is not None:
                    current.ingest({
                        "type": "error",
                        "data": {"text": f"Could not start a new session: {exc}"},
                    })
            finally:
                with self._registry_lock:
                    self._clearing.discard(runtime_id)

        threading.Thread(target=run, name="ene-hub-clear", daemon=True).start()
        return True

    def _keep_attachments(self, runtime_id: str, text: str) -> None:
        """Attachments a delivered message mentions are kept for good."""
        with self._attachment_lock:
            pending = self._attachments.get(runtime_id)
            if pending:
                pending.difference_update({item for item in pending if item[1] in text})

    def _discard_attachments(self, runtime_id: str) -> None:
        """Delete a session's attachments that no delivered message mentions.

        Blocking file work: callers run off the event loop.
        """
        with self._attachment_lock:
            pending = self._attachments.pop(runtime_id, set())
        for workspace, path in pending:
            try:
                hubtransfers.delete_attachment(workspace, path)
            except hubfiles.WorkspaceError:
                pass

    def path_completer(self, work_dir: Path) -> AtFileCompleter:
        """Cached path index for one workspace; hold ``_path_completion_lock``."""
        key = str(work_dir)
        completer = self._path_completers.get(key)
        if completer is None:
            # Confined: browser queries must not list directories outside.
            completer = AtFileCompleter(work_dir, confine=True)
            self._path_completers[key] = completer
        return completer

    def warm_path_index(self, session: RemoteSession) -> None:
        """Start indexing an attached session's workspace in the background,
        so the first @-completion or file find does not wait for it."""
        workspace = str(session.meta.get("cwd", ""))
        if not workspace:
            return
        try:
            work_dir = Path(workspace).resolve()
            if not work_dir.is_dir():
                return
        except OSError:
            return
        with self._path_completion_lock:
            self.path_completer(work_dir).warm()

    def workspace_of(self, runtime_id: str) -> str | None:
        """Workspace of any live session on this machine, attached or not."""
        with self._registry_lock:
            session = self._sessions.get(runtime_id)
            if session is not None:
                return str(session.meta.get("cwd", "")) or None
            for record in self._records:
                if str(record.get("runtime_id", "")) == runtime_id:
                    return str(record.get("workspace", "")) or None
        return None

    def _open_fork(self, source_id: str, runtime_id: str) -> None:
        """Attach a session forked from a web-attached one and focus it.

        Runs off the link reader thread: attaching blocks on the new worker.
        Browsers showing *source_id* switch to the fork; others only see it
        appear in the session list.
        """
        def run() -> None:
            try:
                session = self.attach_session(runtime_id)
            except LiveError as exc:
                self._log(f"could not open fork {runtime_id[:8]}: {exc}")
                return
            self._control.publish("session_focus", id=runtime_id, source=source_id, reason="fork")
            self._notify_control()
            self.warm_path_index(session)

        threading.Thread(target=run, name="ene-hub-fork", daemon=True).start()

    def _notify_control(self) -> None:
        self._control.publish("sessions_changed")
        loop = self._loop
        if loop is None:
            return
        try:
            loop.call_soon_threadsafe(self._control_notify.set)
        except RuntimeError:
            # Same shutdown race as RemoteSession.touch.
            pass

    def get_session(self, session_id: str) -> RemoteSession | None:
        with self._registry_lock:
            return self._sessions.get(session_id)

    # -- app ----------------------------------------------------------------

    def _create_app(self):
        try:
            from fastapi import Depends, FastAPI, HTTPException, Request, WebSocket
            from fastapi.responses import FileResponse, JSONResponse, StreamingResponse
            from fastapi.staticfiles import StaticFiles
            from starlette.middleware.gzip import GZipMiddleware
            from starlette.requests import ClientDisconnect
        except ImportError as exc:
            raise RuntimeError(
                "Web UI dependencies are missing. Install or update ene."
            ) from exc

        shares = self._shares

        @asynccontextmanager
        async def lifespan(_app):
            # Cross-thread wakeups (from worker links or the registry poller)
            # are scheduled onto this loop via call_soon_threadsafe.
            self._loop = asyncio.get_running_loop()
            order = _load_order()
            with self._registry_lock:
                for session in self._sessions.values():
                    session._loop = self._loop
                    session._identity_lock = self._registry_lock
                self._order = order
            self._refresh_starred(force=True)
            self._start_poller()
            try:
                yield
            finally:
                shares.clear()
                # Stop cross-thread wakeups before the loop closes.
                self._poll_stop.set()
                self._loop = None

        app = FastAPI(
            docs_url=None, redoc_url=None, openapi_url=None, lifespan=lifespan
        )
        assets = Path(__file__).resolve().parent.parent / "web" / "dist"
        # All login mutations happen on the app loop. Sockets retain their
        # login's event so removing a login wakes even idle connections.
        login_revocations: dict[str, asyncio.Event] = {}

        def revoke_login(login_id: str) -> None:
            """Remove a login while holding _login_lock and wake its sockets."""
            self._logins.pop(login_id, None)
            revoked = login_revocations.pop(login_id, None)
            if revoked is not None:
                revoked.set()

        def set_login_cookie(request: Request, response, login_id: str, max_age: int) -> None:
            response.set_cookie(
                COOKIE_NAME,
                login_id,
                httponly=True,
                secure=request.url.scheme == "https",
                samesite="strict",
                max_age=max_age,
                path="/",
            )

        def renew_login_cookie(request: Request, response) -> None:
            """Keep the cookie's lifetime in step with the login's sliding
            expiry; set once at login, it would sign out a browser in use."""
            path = request.url.path
            if not path.startswith("/api/") or path in {"/api/login", "/api/logout"}:
                return
            login_id = request.cookies.get(COOKIE_NAME)
            if not login_id:
                return
            with self._login_lock:
                record = self._logins.get(login_id)
            remaining = record[0] - time.time() if record is not None else 0
            if remaining >= 1:
                set_login_cookie(request, response, login_id, math.ceil(remaining))

        def member_current(grant, sid):
            current = shares.get(grant.id, sid)
            return current is not None and current.members[sid] is grant.members[sid]

        async def guarded_body(body, grant, sid):
            async for chunk in body:
                if not member_current(grant, sid):
                    return
                yield chunk

        @app.middleware("http")
        async def security_headers(request: Request, call_next):
            response = await call_next(request)
            # A worker/registry thread can advance identity while an endpoint
            # builds its result (notably across the attach handshake).
            grant = getattr(request.state, "share", None)
            if grant is not None:
                sid = request.path_params.get("session_id")
                while True:
                    current = shares.get(grant.id, sid)
                    if current is None or (sid is not None and current.members[sid] is not grant.members[sid]):
                        response = JSONResponse({"detail": "Share no longer valid."}, status_code=403)
                    elif sid is not None:
                        # Downloads can outlive authorization after headers commit.
                        response.body_iterator = guarded_body(response.body_iterator, grant, sid)
                    elif current is not grant:
                        # A grant-wide response (listing or exchange) included a
                        # since-retired member. Rebuild for the surviving subset.
                        grant = current
                        response = request.state.rebuild(request, grant)
                        continue
                    break
            # Build output under /assets is content-hashed, so it can be cached
            # for good; everything else (the page, API data) is never stored.
            response.headers["Cache-Control"] = (
                "public, max-age=31536000, immutable"
                if request.url.path.startswith("/assets/") and response.status_code == 200
                else "no-store"
            )
            renew_login_cookie(request, response)
            response.headers["X-Content-Type-Options"] = "nosniff"
            response.headers["Referrer-Policy"] = "no-referrer"
            if "x-frame-options" not in response.headers:
                response.headers["X-Frame-Options"] = "DENY"
            # Endpoints may only tighten the policy (raw workspace files do).
            if "content-security-policy" not in response.headers:
                response.headers["Content-Security-Policy"] = (
                    "default-src 'self'; connect-src 'self'; "
                    "img-src 'self' data:; style-src 'self' 'unsafe-inline'; script-src 'self'; "
                    "base-uri 'none'; form-action 'self'; frame-ancestors 'none'"
                )
            return response

        def client_ip(request: Request) -> str:
            return request.client.host if request.client else "unknown"

        def check_rate_limit(ip: str) -> None:
            now = time.time()
            stale = [
                key for key, value in self._login_attempts.items()
                if not value or value[-1] < now - LOGIN_RATE_WINDOW
            ]
            for key in stale:
                self._login_attempts.pop(key, None)
            attempts = self._login_attempts[ip]
            while attempts and attempts[0] < now - LOGIN_RATE_WINDOW:
                attempts.popleft()
            if len(attempts) >= LOGIN_RATE_LIMIT:
                raise HTTPException(status_code=429, detail="Too many login attempts.")
            attempts.append(now)

        def new_login() -> tuple[str, str]:
            login_id = secrets.token_urlsafe(32)
            csrf = secrets.token_urlsafe(24)
            with self._login_lock:
                now = time.time()
                for key, value in list(self._logins.items()):
                    if value[0] < now:
                        revoke_login(key)
                while len(self._logins) >= MAX_SESSIONS:
                    revoke_login(next(iter(self._logins)))
                self._logins[login_id] = (time.time() + SESSION_TTL, csrf)
                login_revocations[login_id] = asyncio.Event()
            return login_id, csrf

        def authenticate_cookie(
            login_id: str | None, *, refresh: bool = True
        ) -> str | None:
            if not login_id:
                return None
            with self._login_lock:
                record = self._logins.get(login_id)
                if record is None:
                    return None
                expires, csrf = record
                if expires < time.time():
                    revoke_login(login_id)
                    return None
                if refresh:
                    self._logins.pop(login_id)
                    self._logins[login_id] = (time.time() + SESSION_TTL, csrf)
                return csrf

        def valid_origin(origin: str | None, host: str | None) -> bool:
            if not origin or not host:
                return False
            parsed = urlsplit(origin)
            return parsed.scheme in {"http", "https"} and parsed.netloc == host

        last_origin_warning: list[float] = []

        def warn_origin(origin: str | None, host: str | None) -> None:
            """Log a refused origin, at most once per interval (any page can
            trigger this)."""
            now = time.monotonic()
            if last_origin_warning and now - last_origin_warning[0] < ORIGIN_WARNING_INTERVAL:
                return
            last_origin_warning[:] = [now]
            self._log(
                f"refused a browser connection: page origin {(origin or '')[:200]!r} "
                f"does not match host {(host or '')[:200]!r}. Behind a reverse "
                "proxy, forward the original Host header."
            )

        @app.get("/")
        @app.get("/s/{share_id}/")
        async def index():
            return FileResponse(assets / "index.html")

        @app.get("/favicon.svg")
        @app.get("/icon.svg")
        @app.get("/favicon.ico")
        async def favicon():
            return FileResponse(assets / "favicon.svg", media_type="image/svg+xml")

        @app.get("/api/health")
        async def health():
            return {"ok": True}

        @app.post("/api/login")
        async def login(request: Request):
            content_length = request.headers.get("content-length")
            if content_length:
                try:
                    if int(content_length) > MAX_BODY_BYTES:
                        raise HTTPException(status_code=413, detail="Request too large.")
                except ValueError as exc:
                    raise HTTPException(
                        status_code=400, detail="Invalid Content-Length."
                    ) from exc
            ip = client_ip(request)
            check_rate_limit(ip)
            raw_body = await request.body()
            if len(raw_body) > MAX_BODY_BYTES:
                raise HTTPException(status_code=413, detail="Request too large.")
            try:
                body = json.loads(raw_body)
                if not isinstance(body, dict):
                    raise ValueError
            except (json.JSONDecodeError, TypeError, ValueError) as exc:
                raise HTTPException(status_code=400, detail="Invalid JSON.") from exc
            supplied = str(body.get("token", ""))
            if not hmac.compare_digest(
                supplied.encode("utf-8"), self.token.encode("utf-8")
            ):
                raise HTTPException(status_code=401, detail="Invalid token.")
            self._login_attempts.pop(ip, None)
            login_id, csrf = new_login()
            self._log_dim(f"web login from {ip}")
            response = JSONResponse({"ok": True, "csrf": csrf})
            set_login_cookie(request, response, login_id, SESSION_TTL)
            return response

        @app.post("/api/logout")
        async def logout(request: Request):
            login_id = request.cookies.get(COOKIE_NAME)
            check_csrf(request, authenticate_cookie(login_id, refresh=False))
            with self._login_lock:
                revoke_login(login_id)
            response = JSONResponse({"ok": True})
            response.delete_cookie(COOKIE_NAME, path="/")
            return response

        def check_csrf(request: Request, csrf: str | None) -> None:
            if csrf is None:
                raise HTTPException(status_code=403, detail=LOGIN_EXPIRED)
            supplied = request.headers.get("x-csrf-token", "")
            if not supplied.isascii() or not hmac.compare_digest(supplied, csrf):
                raise HTTPException(status_code=403, detail=CSRF_MISMATCH)

        def require_login(request: Request) -> str:
            csrf = authenticate_cookie(request.cookies.get(COOKIE_NAME))
            if csrf is None:
                raise HTTPException(status_code=403, detail=LOGIN_EXPIRED)
            return csrf

        def require_csrf(request: Request) -> None:
            """Authenticate a state-changing request.

            Mutations are reachable through a tunnel, so they need the CSRF
            token from the login response in addition to the cookie.
            """
            check_csrf(
                request,
                authenticate_cookie(request.cookies.get(COOKIE_NAME), refresh=False),
            )

        def recheck_member(request: Request) -> None:
            grant = getattr(request.state, "share", None)
            if grant is not None and not member_current(grant, request.path_params["session_id"]):
                raise HTTPException(status_code=403, detail="Share no longer valid.")

        def dispatch(request, fn, *args):
            # Executor queues and request-body waits can outlive a grant.
            recheck_member(request)
            return fn(*args)

        async def read_json_body(request: Request, limit: int) -> dict:
            raw_body = bytearray()
            async for chunk in request.stream():
                if len(raw_body) + len(chunk) > limit:
                    raise HTTPException(status_code=413, detail="Request too large.")
                raw_body.extend(chunk)
            recheck_member(request)
            try:
                body = json.loads(raw_body)
            except (json.JSONDecodeError, TypeError, ValueError) as exc:
                raise HTTPException(status_code=400, detail="Invalid JSON.") from exc
            if not isinstance(body, dict):
                raise HTTPException(status_code=400, detail="Invalid JSON.")
            return body

        def resolved_directory(raw: str) -> Path:
            """Resolve a browser-supplied absolute path to an existing directory."""
            candidate = Path(raw).expanduser()
            if not candidate.is_absolute():
                raise HTTPException(
                    status_code=400, detail="Path must be absolute."
                )
            try:
                resolved = candidate.resolve()
                if not resolved.is_dir():
                    raise HTTPException(
                        status_code=400, detail="Not a directory."
                    )
            except OSError as exc:
                raise HTTPException(
                    status_code=400, detail="Path is not reachable."
                ) from exc
            return resolved

        # -- owner share management and scoped authentication ---------------

        @app.get("/api/sessions/{session_id}/shares")
        async def list_shares(request: Request, session_id: str):
            require_login(request)
            return {"shares": shares.list(session_id)}

        @app.get("/api/shares")
        async def list_all_shares(request: Request):
            require_login(request)
            return {"shares": shares.list()}

        async def issue_share(request: Request, singleton: str | None = None):
            require_csrf(request)
            body = await read_json_body(request, MAX_BODY_BYTES)
            mode = body.get("mode")
            if mode not in ("read", "collab"):
                raise HTTPException(status_code=400, detail="Expected read or collab mode.")
            ids = body.get("session_ids")
            if singleton is not None:
                if "session_ids" in body and ids != [singleton]:
                    raise HTTPException(status_code=400, detail="Expected only the session in the URL.")
                ids = [singleton]
            if (not isinstance(ids, list) or not 1 <= len(ids) <= MAX_SHARE_MEMBERS
                    or not all(isinstance(sid, str) and sid.strip() for sid in ids)
                    or len(set(ids)) != len(ids)):
                raise HTTPException(status_code=400, detail=f"Expected 1 to {MAX_SHARE_MEMBERS} distinct session IDs.")
            expected = None
            if "expected_epochs" in body:
                expected = body["expected_epochs"]
                if (not isinstance(expected, dict) or expected.keys() != set(ids)
                        or not all(isinstance(epoch, str) and epoch.strip() for epoch in expected.values())):
                    raise HTTPException(status_code=400, detail="Expected one nonempty epoch per selected session.")
            try:
                with self._registry_lock:
                    grant, token = shares.create(ids, mode, expected)
                    for sid in ids:
                        session = self._sessions.get(sid)
                        if session is not None:
                            session.on_share_boundary = self._share_boundary
            except KeyError as exc:
                raise HTTPException(status_code=404, detail="Session not found.") from exc
            except ShareLimitError as exc:
                raise HTTPException(status_code=429, detail=str(exc)) from exc
            except ValueError as exc:
                raise HTTPException(status_code=409, detail=str(exc)) from exc
            return {**grant.describe(), "token": token}

        @app.post("/api/shares")
        async def create_group_share(request: Request):
            return await issue_share(request)

        @app.post("/api/sessions/{session_id}/shares")
        async def create_share(request: Request, session_id: str):
            return await issue_share(request, session_id)

        def revoke(request: Request, share_id: str, singleton: str | None = None):
            require_csrf(request)
            if not shares.revoke(share_id, singleton):
                raise HTTPException(status_code=404, detail="Share not found.")
            return {"ok": True}

        @app.post("/api/shares/{share_id}/revoke")
        async def revoke_group_share(request: Request, share_id: str):
            return revoke(request, share_id)

        @app.post("/api/sessions/{session_id}/shares/{share_id}/revoke")
        async def revoke_share(request: Request, session_id: str, share_id: str):
            return revoke(request, share_id, session_id)

        @app.post("/s/{share_id}/api/exchange")
        async def exchange_share(request: Request, share_id: str):
            origin = request.headers.get("origin")
            if origin is not None and not valid_origin(origin, request.headers.get("host")):
                raise HTTPException(status_code=403, detail="Invalid origin.")
            body = await read_json_body(request, MAX_BODY_BYTES)
            grant = shares.get(share_id)
            if grant is None or not grant.accepts_token(body.get("token")):
                raise HTTPException(status_code=403, detail="Invalid or expired share.")
            request.state.share = grant
            request.state.rebuild = exchange_response
            return exchange_response(request, grant)

        def exchange_response(request, grant):
            response = JSONResponse({"ok": True, "csrf": grant.csrf, **grant.describe()})
            response.set_cookie(
                grant.cookie_name, grant.cookie, path=f"/s/{grant.id}/", httponly=True,
                samesite="strict", secure=request.url.scheme == "https",
                max_age=math.ceil(grant.expires_at - time.time()),
            )
            return response

        def cookie_grant(connection, session_id: str | None = None) -> ShareGrant | None:
            grant = shares.get(connection.path_params["share_id"], session_id)
            if grant and grant.accepts_cookie(connection.cookies.get(grant.cookie_name)):
                return grant
            return None

        async def owner_access(request: Request) -> None:
            if request.method == "GET":
                require_login(request)
            else:
                require_csrf(request)

        async def collab_access(request: Request, session_id: str) -> None:
            grant = cookie_grant(request, session_id)
            if grant is None or grant.mode != "collab":
                raise HTTPException(status_code=403, detail="Collaboration access required.")
            request.state.share = grant
            if request.method != "GET":
                check_csrf(request, grant.csrf)

        def collab_route(method: str, suffix: str):
            """Expose an explicitly shared session operation in both namespaces.

            Each route has exactly one auth guard. A scoped request cannot
            fall back to owner auth, even when the browser sends both cookies.
            """
            path = "/api/sessions/{session_id}/" + suffix

            def register(endpoint):
                for prefix, guard in (("", owner_access), ("/s/{share_id}", collab_access)):
                    app.add_api_route(
                        prefix + path, endpoint, methods=[method], dependencies=[Depends(guard)]
                    )
                return endpoint

            return register

        @app.get("/s/{share_id}/api/sessions")
        async def shared_sessions(request: Request):
            grant = cookie_grant(request)
            if grant is None:
                raise HTTPException(status_code=403, detail="Invalid or expired share.")
            request.state.share = grant
            request.state.rebuild = listing_response
            return listing_response(request, grant)

        def listing_response(_request, grant):
            return JSONResponse(self._control_listing(grant))

        @app.get("/api/sessions")
        async def sessions(request: Request):
            require_login(request)
            return self._control_listing()

        @app.get("/api/fs")
        async def browse(request: Request, path: str = ""):
            """List subdirectories for the workspace picker."""
            require_login(request)

            def listing() -> dict:
                target = resolved_directory(path) if path else Path.home()
                try:
                    entries = sorted(
                        (
                            {
                                "name": entry.name,
                                "path": str(entry),
                                "hidden": entry.name.startswith("."),
                            }
                            for entry in target.iterdir()
                            if entry.is_dir()
                        ),
                        key=lambda entry: entry["name"].lower(),
                    )
                except OSError as exc:
                    raise HTTPException(
                        status_code=403, detail="Directory is not readable."
                    ) from exc
                parent = str(target.parent) if target.parent != target else ""
                return {"path": str(target), "parent": parent, "entries": entries}

            # Disk work (slow on network filesystems) stays off the loop that
            # serves every browser stream; authentication stays on it.
            return await asyncio.get_running_loop().run_in_executor(None, listing)

        @app.post("/api/fs/mkdir")
        async def make_directory(request: Request):
            """Create a folder for the workspace picker, e.g. a new project."""
            require_csrf(request)
            body = await read_json_body(request, MAX_BODY_BYTES)
            name = str(body.get("name", "")).strip()
            if (
                not name
                or len(name) > 255
                or name in (".", "..")
                or any(char in "/\\" or ord(char) < 32 for char in name)
            ):
                raise HTTPException(status_code=400, detail="Invalid folder name.")

            def create() -> dict:
                target = resolved_directory(str(body.get("path", ""))) / name
                try:
                    target.mkdir()
                except FileExistsError as exc:
                    raise HTTPException(
                        status_code=409, detail="A file or folder with that name already exists."
                    ) from exc
                except OSError as exc:
                    raise HTTPException(
                        status_code=403, detail="Cannot create a folder here."
                    ) from exc
                return {"path": str(target)}

            return await asyncio.get_running_loop().run_in_executor(None, create)

        @app.get("/api/sessions/{session_id}/peers")
        async def session_peers(request: Request, session_id: str):
            """On-demand mention candidates; selecting a peer never opens its conversation."""
            require_login(request)
            session = self.get_session(session_id)
            if session is None:
                raise HTTPException(status_code=404, detail="Session not found.")
            if session.meta.get("peer_api") != 2:
                raise HTTPException(status_code=409, detail="Worker does not support peer mentions.")
            from ene.peers import peer_choices

            try:
                return {"peers": await asyncio.to_thread(peer_choices, session_id)}
            except OSError as exc:
                raise HTTPException(status_code=503, detail="Peer list unavailable.") from exc

        @collab_route("GET", "path-completions")
        async def path_completions(
            request: Request, session_id: str, query: str = ""
        ):
            """Complete an @ path relative to an attached session's workspace."""
            if len(query) > 1024 or any(char.isspace() for char in query):
                raise HTTPException(status_code=400, detail="Invalid path query.")
            session = self.get_session(session_id)
            if session is None:
                raise HTTPException(status_code=404, detail="Session not found.")
            workspace = str(session.meta.get("cwd", ""))
            try:
                work_dir = resolved_directory(workspace)
            except HTTPException as exc:
                raise HTTPException(
                    status_code=400, detail="Session workspace is unavailable."
                ) from exc

            def complete() -> list[str]:
                # AtFileCompleter caches its git/filesystem index. Serialize
                # access so concurrent requests do not rebuild the same index.
                with self._path_completion_lock:
                    completer = self.path_completer(work_dir)
                    document = Document(f"@{query}")
                    return [
                        completion.text
                        for completion in completer.get_completions(document, None)
                    ]

            # Authentication stays on the loop, which owns login revocation;
            # only the blocking index walk runs in a worker thread.
            values = await asyncio.get_running_loop().run_in_executor(None, complete)
            return {"completions": values}

        @app.get("/api/workspaces")
        async def workspaces(request: Request):
            """Recently used workspaces, newest first."""
            require_login(request)
            with self._registry_lock:
                records = list(self._records)
            recents: list[str] = []
            for record in sorted(
                records,
                key=lambda item: float(item.get("created_at", 0)),
                reverse=True,
            ):
                workspace = record.get("workspace", "")
                if workspace and workspace not in recents:
                    recents.append(workspace)
            cwd = str(Path.cwd())
            if cwd not in recents:
                recents.append(cwd)
            home = str(Path.home())
            if home not in recents:
                recents.append(home)
            return {"workspaces": recents}

        @app.get("/api/options")
        async def options(request: Request, cwd: str = ""):
            """Model, persona, and reasoning choices for the new-session form."""
            require_login(request)
            from ene.config import conf
            from ene.models import (
                DEFAULT_CODEX_EFFORTS,
                REASONING_EFFORTS,
                coerce_reasoning_effort,
                parse_configured_reasoning_efforts,
                resolve_model_profile,
            )
            from ene.personas import DEFAULT_PERSONA, list_personas

            configured = conf.get("openai")
            if not isinstance(configured, dict):
                configured = {}
            models = list(configured)

            discovered_efforts: dict[str, list[str]] = {}
            for live_session in self._sessions.values():
                ctx = live_session.context_status
                if not isinstance(ctx, dict):
                    continue
                ctx_model = ctx.get("model")
                ctx_efforts = ctx.get("reasoning_efforts")
                if (
                    isinstance(ctx_model, str)
                    and ctx_model
                    and isinstance(ctx_efforts, list)
                    and ctx_efforts
                ):
                    discovered_efforts[ctx_model] = list(ctx_efforts)

            model_ids: dict[str, str] = {}
            model_reasoning_efforts: dict[str, list[str]] = {}
            default_reasoning_efforts: dict[str, str] = {}
            for alias, raw_entry in configured.items():
                entry = raw_entry if isinstance(raw_entry, dict) else {}
                model_id = str(entry.get("model") or alias)
                model_ids[alias] = model_id
                efforts: tuple[str, ...] | None = None
                try:
                    efforts = parse_configured_reasoning_efforts(entry.get("reasoning_efforts"))
                except ValueError:
                    efforts = None
                if efforts is None and model_id in discovered_efforts:
                    efforts = tuple(discovered_efforts[model_id])
                if efforts is None:
                    profile_name = entry.get("model_profile")
                    try:
                        profile = resolve_model_profile(
                            model_id,
                            profile_name if isinstance(profile_name, str) else None,
                        )
                    except ValueError:
                        profile = resolve_model_profile(model_id)
                    efforts = profile.reasoning_efforts
                    if not efforts and entry.get("provider") == "openai-codex":
                        efforts = DEFAULT_CODEX_EFFORTS
                model_reasoning_efforts[alias] = list(efforts)
                preferred = str(entry.get("reasoning_effort") or "high")
                default_reasoning_efforts[alias] = (
                    coerce_reasoning_effort(preferred, efforts) if efforts else preferred
                )

            def find_personas() -> list[str]:
                work_dir = str(resolved_directory(cwd)) if cwd else None
                try:
                    return sorted(list_personas(work_dir))
                except Exception:
                    # A broken project persona must not block session creation.
                    return []

            personas = await asyncio.get_running_loop().run_in_executor(None, find_personas)
            return {
                "models": models,
                "default_model": models[0] if models else "",
                # Configured alias → API model ID (for accurate icon/family matching).
                "model_ids": model_ids,
                "personas": personas,
                "default_persona": DEFAULT_PERSONA,
                "reasoning_efforts": list(REASONING_EFFORTS),
                # Native effort levels per configured model alias (empty when none).
                "model_reasoning_efforts": model_reasoning_efforts,
                # The effort each model starts at when none is chosen.
                "default_reasoning_efforts": default_reasoning_efforts,
            }

        @app.get("/api/conversations")
        async def conversations(request: Request, cwd: str = ""):
            """Saved conversations in a workspace, for the resume picker."""
            require_login(request)
            from ene.session_store import saved_session_summaries

            def listing() -> dict:
                work_dir = resolved_directory(cwd) if cwd else Path.cwd()
                live = {
                    record.get("conversation_id")
                    for record in self._session_list()
                    if record.get("cwd") == str(work_dir)
                }
                # Reads every saved session's summary (and may rebuild stale
                # ones), so it runs off the event loop.
                return {
                    "conversations": [
                        {**summary, "live": summary["id"] in live}
                        for summary in saved_session_summaries(work_dir)
                    ]
                }

            return await asyncio.get_running_loop().run_in_executor(None, listing)

        @app.post("/api/sessions")
        async def create_session(request: Request):
            require_csrf(request)
            body = await read_json_body(request, MAX_CREATE_BODY_BYTES)
            workspace = str(body.get("cwd", "")).strip()
            if not workspace:
                raise HTTPException(
                    status_code=400, detail="A working directory is required."
                )
            options = {
                "workspace": str(resolved_directory(workspace)),
                "name": str(body.get("name", "")).strip(),
                "model": str(body.get("model", "")).strip(),
                "persona": str(body.get("persona", "")).strip(),
                "reasoning_effort": str(body.get("reasoning_effort", "")).strip(),
                "resume": str(body.get("resume", "")).strip(),
            }
            loop = asyncio.get_running_loop()
            try:
                # Starting a worker blocks until it is ready; keep it off the
                # event loop so other browsers stay responsive.
                session = await loop.run_in_executor(
                    None, self.create_session, options
                )
            except LiveBusyError as exc:
                raise HTTPException(status_code=409, detail=str(exc)) from exc
            except LiveError as exc:
                raise HTTPException(status_code=400, detail=str(exc)) from exc
            return {"session": self._owner_summary(session)}

        @app.post("/api/sessions/order")
        async def reorder(request: Request):
            require_csrf(request)
            body = await read_json_body(request, MAX_ORDER_BODY_BYTES)
            ids = body.get("ids")
            if (
                not isinstance(ids, list)
                or len(ids) > MAX_ORDER_IDS
                or not all(isinstance(i, str) for i in ids)
            ):
                raise HTTPException(status_code=400, detail="Invalid session order.")
            loop = asyncio.get_running_loop()
            try:
                await loop.run_in_executor(None, self.reorder_sessions, ids)
            except OSError as exc:
                raise HTTPException(
                    status_code=500, detail="Could not save the session order."
                ) from exc
            return {"sessions": self._session_list()}

        def scope_args(request):
            grant = getattr(request.state, "share", None)
            return (grant,) if grant is not None else ()

        @collab_route("POST", "attach")
        async def attach(session_id: str, request: Request):
            loop = asyncio.get_running_loop()
            try:
                session = await loop.run_in_executor(
                    None, self.attach_session, session_id, *scope_args(request)
                )
            except LiveBusyError as exc:
                raise HTTPException(status_code=409, detail=str(exc)) from exc
            except LiveError as exc:
                raise HTTPException(status_code=404, detail=str(exc)) from exc
            # Off the loop: the hub lock may be held by a running completion.
            await loop.run_in_executor(None, self.warm_path_index, session)
            if "share_id" in request.path_params:
                return {"session": _collab_summary(session.summary())}
            return {"session": self._owner_summary(session)}

        @collab_route("POST", "detach")
        async def detach(session_id: str, request: Request):
            loop = asyncio.get_running_loop()
            try:
                detached = await loop.run_in_executor(None, self.detach_session, session_id, *scope_args(request))
            except LiveError as exc:
                raise HTTPException(status_code=409, detail=str(exc)) from exc
            if not detached:
                raise HTTPException(
                    status_code=404, detail="Session is not attached."
                )
            return {"ok": True}

        @collab_route("POST", "end")
        async def end(session_id: str, request: Request):
            loop = asyncio.get_running_loop()
            try:
                await loop.run_in_executor(None, self.end_session, session_id, *scope_args(request))
            except LiveBusyError as exc:
                raise HTTPException(status_code=409, detail=str(exc)) from exc
            except LiveError as exc:
                raise HTTPException(status_code=404, detail=str(exc)) from exc
            # A successful end intentionally revokes its caller. This is only
            # an acknowledgement, not a session-data response.
            request.state.share = None
            return {"ok": True}

        @app.post("/api/starred")
        async def star(request: Request):
            require_csrf(request)
            body = await read_json_body(request, MAX_BODY_BYTES)
            runtime_id = str(body.get("runtime_id", "")).strip()
            workspace = str(body.get("workspace", "")).strip()
            conversation_id = str(body.get("conversation_id", "")).strip()
            if not runtime_id and not (workspace and conversation_id):
                raise HTTPException(
                    status_code=400,
                    detail="A runtime_id or (workspace, conversation_id) is required.",
                )
            loop = asyncio.get_running_loop()
            try:
                await loop.run_in_executor(
                    None,
                    lambda: self.star_live_or_conversation(
                        runtime_id=runtime_id,
                        workspace=workspace,
                        conversation_id=conversation_id,
                    ),
                )
            except LiveError as exc:
                raise HTTPException(status_code=404, detail=str(exc)) from exc
            except StarredError as exc:
                raise HTTPException(status_code=400, detail=str(exc)) from exc
            return {
                "sessions": self._session_list(),
                "starred": self._starred_list(),
            }

        @app.post("/api/starred/remove")
        async def unstar(request: Request):
            require_csrf(request)
            body = await read_json_body(request, MAX_BODY_BYTES)
            runtime_id = str(body.get("runtime_id", "")).strip()
            workspace = str(body.get("workspace", "")).strip()
            conversation_id = str(body.get("conversation_id", "")).strip()
            if not runtime_id and not (workspace and conversation_id):
                raise HTTPException(
                    status_code=400,
                    detail="A runtime_id or (workspace, conversation_id) is required.",
                )
            loop = asyncio.get_running_loop()
            try:
                await loop.run_in_executor(
                    None,
                    lambda: self.unstar_live_or_conversation(
                        runtime_id=runtime_id,
                        workspace=workspace,
                        conversation_id=conversation_id,
                    ),
                )
            except LiveError as exc:
                raise HTTPException(status_code=404, detail=str(exc)) from exc
            except StarredError as exc:
                raise HTTPException(status_code=400, detail=str(exc)) from exc
            return {
                "sessions": self._session_list(),
                "starred": self._starred_list(),
            }

        @app.post("/api/starred/resume")
        async def resume_starred(request: Request):
            require_csrf(request)
            body = await read_json_body(request, MAX_BODY_BYTES)
            workspace = str(body.get("workspace", "")).strip()
            conversation_id = str(body.get("conversation_id", "")).strip()
            if not workspace or not conversation_id:
                raise HTTPException(
                    status_code=400,
                    detail="workspace and conversation_id are required.",
                )
            loop = asyncio.get_running_loop()
            try:
                session = await loop.run_in_executor(
                    None, self.resume_starred_session, workspace, conversation_id
                )
            except LiveBusyError as exc:
                raise HTTPException(status_code=409, detail=str(exc)) from exc
            except (StarredError, LiveError) as exc:
                raise HTTPException(status_code=400, detail=str(exc)) from exc
            return {"session": self._owner_summary(session)}

        # -- forks and managed processes of an attached session -------------

        def attached_link(session_id: str) -> WorkerLink:
            session = self.get_session(session_id)
            link = session.link if session is not None else None
            if link is None:
                raise HTTPException(status_code=409, detail="The session is not attached.")
            return link

        async def fork_action(session_id: str, message: dict) -> dict:
            link = attached_link(session_id)
            try:
                result = await asyncio.get_running_loop().run_in_executor(
                    self._action_executor, link.request, message
                )
            except LiveError as exc:
                raise HTTPException(status_code=409, detail=str(exc)) from exc
            if not result.get("ok"):
                raise HTTPException(status_code=409, detail=result.get("error") or "Fork failed.")
            return result

        @app.get("/api/sessions/{session_id}/fork-choices")
        async def fork_choices(session_id: str, request: Request):
            require_login(request)
            result = await fork_action(session_id, {"type": "fork_choices"})
            return {"choices": result["choices"]}

        @app.post("/api/sessions/{session_id}/fork")
        async def fork_reply(session_id: str, request: Request):
            require_csrf(request)
            body = await read_json_body(request, MAX_BODY_BYTES)
            created_at, name = body.get("created_at"), body.get("name", "")
            if (type(created_at) not in (float, int) or not 0 < created_at < math.inf
                    or not isinstance(name, str)):
                raise HTTPException(status_code=400, detail="Invalid fork target or name.")
            result = await fork_action(session_id, {
                "type": "fork_reply", "created_at": created_at, "name": name.strip(),
            })
            runtime_id = result["runtime_id"]
            try:
                session = await asyncio.to_thread(self.attach_session, runtime_id)
            except LiveError as exc:
                raise HTTPException(status_code=409, detail=f"Fork {runtime_id} created but not opened: {exc}") from exc
            await asyncio.to_thread(self.warm_path_index, session)
            return {"runtime_id": runtime_id}

        @collab_route("POST", "translate")
        async def translate_reply(session_id: str, request: Request):
            body = await read_json_body(request, MAX_TRANSLATE_BODY_BYTES)
            text = body.get("text")
            target = body.get("target")
            if not isinstance(text, str) or not text.strip():
                raise HTTPException(status_code=400, detail="Text to translate cannot be empty.")
            if len(text) > MAX_TRANSLATE_TEXT_CHARS:
                raise HTTPException(status_code=413, detail="Text is too long to translate.")
            if not isinstance(target, str) or target.strip().lower() not in TRANSLATION_LANGUAGES:
                raise HTTPException(status_code=400, detail="Translation target must be 'cn' or 'en'.")
            code = target.strip().lower()

            session = self.get_session(session_id)
            if session is None:
                raise HTTPException(status_code=404, detail="Session is not attached.")
            session_model = str(session.meta.get("model") or "") or None

            cancelled = threading.Event()
            provider_lock = threading.Lock()
            active_provider: list = [None]

            def set_provider(provider) -> None:
                with provider_lock:
                    active_provider[0] = provider

            def cancel_active() -> None:
                cancelled.set()
                with provider_lock:
                    provider = active_provider[0]
                if provider is not None:
                    try:
                        provider.cancel()
                    except Exception:
                        pass

            def run():
                recheck_member(request)
                return translate_text(
                    text,
                    code,
                    session_model=session_model,
                    cache=self._translate_cache,
                    on_provider=set_provider,
                    cancelled=cancelled,
                )

            loop = asyncio.get_running_loop()
            future = loop.run_in_executor(self._translate_executor, run)

            grant = getattr(request.state, "share", None)

            async def watch_disconnect() -> None:
                while not future.done():
                    if (
                        self._poll_stop.is_set()
                        or (grant is not None and not member_current(grant, session_id))
                        or await request.is_disconnected()
                    ):
                        cancel_active()
                        return
                    await asyncio.sleep(0.2)

            watcher = asyncio.create_task(watch_disconnect())
            try:
                result = await future
            except HTTPException:
                raise
            except ValueError as exc:
                raise HTTPException(status_code=400, detail=str(exc)) from exc
            except Exception as exc:
                if cancelled.is_set():
                    raise HTTPException(status_code=499, detail="Translation cancelled.") from exc
                raise HTTPException(status_code=502, detail=f"Could not translate: {exc}") from exc
            finally:
                watcher.cancel()
                try:
                    await watcher
                except asyncio.CancelledError:
                    pass

            return {
                "text": result.text,
                "target": result.target,
                "model": result.model,
                "cached": result.cached,
            }

        @collab_route("GET", "processes/{process_id}/output")
        async def process_output(
            request: Request,
            session_id: str,
            process_id: str,
            stream: str = "log",
            offset: int | None = None,
            before: int | None = None,
            limit: int | None = None,
        ):
            if stream not in {"log", "events"}:
                raise HTTPException(status_code=400, detail="Unknown stream.")
            if any(value is not None and value < 0 for value in (offset, before, limit)):
                raise HTTPException(status_code=400, detail="Invalid range.")
            link = attached_link(session_id)
            grant = getattr(request.state, "share", None)
            message = {
                "type": "process_read", "process_id": process_id[:64], "stream": stream,
                **({"share_epoch": grant.members[session_id].epoch} if grant is not None else {}),
                **{
                    name: value
                    for name, value in (("offset", offset), ("before", before), ("limit", limit))
                    if value is not None
                },
            }
            loop = asyncio.get_running_loop()
            try:
                response = await loop.run_in_executor(
                    self._action_executor, dispatch, request, link.request, message
                )
            except LiveError as exc:
                raise HTTPException(status_code=409, detail=str(exc)) from exc
            if not response.get("ok"):
                raise HTTPException(
                    status_code=404, detail=str(response.get("error") or "Read failed.")
                )
            for key in ("type", "request_id", "ok"):
                response.pop(key, None)
            return response

        @collab_route("POST", "processes/{process_id}/stop")
        async def process_stop(request: Request, session_id: str, process_id: str):
            link = attached_link(session_id)
            loop = asyncio.get_running_loop()
            message = {"type": "process_stop", "process_id": process_id[:64]}
            grant = getattr(request.state, "share", None)
            try:
                if grant is None:
                    response = await loop.run_in_executor(self._action_executor, link.request, message)
                else:
                    response = await loop.run_in_executor(
                        self._action_executor, self._member_request, grant, session_id, link, message
                    )
            except LiveError as exc:
                raise HTTPException(status_code=409, detail=str(exc)) from exc
            if not response.get("ok"):
                raise HTTPException(
                    status_code=409, detail=str(response.get("error") or "Stop failed.")
                )
            return {"ok": True}

        # -- browser terminals (an interactive shell in the workspace) -------

        def terminal_error(exc: TerminalError) -> HTTPException:
            return HTTPException(status_code=exc.status, detail=str(exc))

        @collab_route("GET", "terminals")
        async def terminals_list(request: Request, session_id: str):
            return {
                "supported": TERMINALS_SUPPORTED,
                "terminals": self.terminals.list(session_id),
            }

        @collab_route("POST", "terminals")
        async def terminals_create(request: Request, session_id: str):
            body = await read_json_body(request, MAX_BODY_BYTES)
            session = self.get_session(session_id)
            if session is None:
                raise HTTPException(status_code=409, detail="The session is not attached.")
            cwd = str(session.meta.get("cwd", ""))
            subdir = body.get("path")
            if isinstance(subdir, str) and subdir.strip():
                # A folder picked in the file browser; it must stay inside.
                try:
                    _, target = hubfiles.resolve_in_workspace(cwd, subdir)
                except hubfiles.WorkspaceError as exc:
                    raise HTTPException(status_code=exc.status, detail=str(exc)) from exc
                if not target.is_dir():
                    raise HTTPException(status_code=400, detail="Not a directory.")
                cwd = str(target)
            loop = asyncio.get_running_loop()
            try:
                terminal = await loop.run_in_executor(
                    None,
                    dispatch, request, self.terminals.create,
                    session_id,
                    cwd,
                    body.get("cols"),
                    body.get("rows"),
                )
            except TerminalError as exc:
                raise terminal_error(exc) from exc
            grant = getattr(request.state, "share", None)
            if self.get_session(session_id) is not session or (grant is not None and not member_current(grant, session_id)):
                # Detached or deauthorized while the shell was starting; do not leak it.
                self.terminals.remove(session_id, terminal.id)
                raise HTTPException(status_code=409, detail="The session is not attached.")
            self._log_dim(f"terminal opened: {terminal.title} (session {session_id[:8]})")
            return {"terminal": terminal.describe()}

        @collab_route("POST", "terminals/{terminal_id}/close")
        async def terminals_close(request: Request, session_id: str, terminal_id: str):
            if not dispatch(request, self.terminals.remove, session_id, terminal_id):
                raise HTTPException(status_code=404, detail="Terminal not found.")
            return {"ok": True}

        # -- workspace browsing (read-only; only owner previews leave the workspace)

        def session_workspace(session_id: str) -> str:
            workspace = self.workspace_of(session_id)
            if not workspace:
                raise HTTPException(status_code=404, detail="Session not found.")
            return workspace

        async def browse_call(fn, *args, **kwargs):
            try:
                return await asyncio.to_thread(fn, *args, **kwargs)
            except hubfiles.WorkspaceError as exc:
                raise HTTPException(status_code=exc.status, detail=str(exc)) from exc

        def content_disposition(filename: str) -> str:
            quoted = quote(filename)
            if quoted == filename:
                return f'attachment; filename="{filename}"'
            return f"attachment; filename*=utf-8''{quoted}"

        @collab_route("GET", "files")
        async def workspace_files(request: Request, session_id: str, path: str = ""):
            return await browse_call(
                hubfiles.list_directory, session_workspace(session_id), path
            )

        @collab_route("GET", "file")
        async def workspace_file(request: Request, session_id: str, path: str = ""):
            return await browse_call(
                hubfiles.read_file, session_workspace(session_id), path,
                confined="share_id" in request.path_params,
            )

        @collab_route("GET", "files/exists")
        async def workspace_exists(request: Request, session_id: str):
            """Which ``path`` params name files a preview can open (for reply links)."""
            paths = request.query_params.getlist("path")
            files = await browse_call(
                hubfiles.existing_files, session_workspace(session_id), paths,
                confined="share_id" in request.path_params,
            )
            return {"files": files}

        @collab_route("GET", "files/find")
        async def workspace_find(request: Request, session_id: str, query: str = ""):
            workspace = session_workspace(session_id)

            def find() -> dict:
                base, _ = hubfiles.resolve_in_workspace(workspace, "")
                # Shares the @-completion index and its lock (see above).
                with self._path_completion_lock:
                    return hubfiles.find_files(self.path_completer(base), query)

            return await browse_call(find)

        @collab_route("GET", "files/search")
        async def workspace_search(
            request: Request,
            session_id: str,
            query: str = "",
            regex: bool = False,
            case: bool = False,
            word: bool = False,
            include: str = "",
            exclude: str = "",
        ):
            workspace = session_workspace(session_id)
            return await browse_call(
                lambda: self._text_search.search(
                    session_id,
                    workspace,
                    query,
                    regex=regex,
                    case_sensitive=case,
                    whole_word=word,
                    include=include,
                    exclude=exclude,
                )
            )

        @collab_route("GET", "raw")
        async def workspace_raw(request: Request, session_id: str, path: str = ""):
            target, mime = await browse_call(
                hubfiles.raw_media, session_workspace(session_id), path,
                confined="share_id" in request.path_params,
            )
            response = FileResponse(target, media_type=mime)
            if mime == "application/pdf":
                # PDFs embed in the viewer's same-origin iframe using the browser's
                # built-in PDF plugin; `sandbox` breaks built-in PDF viewers in
                # Firefox/Safari, while `nosniff` + `default-src 'none'` prevents
                # non-PDF content from executing.
                response.headers["X-Frame-Options"] = "SAMEORIGIN"
                response.headers["Content-Security-Policy"] = (
                    "default-src 'none'; frame-ancestors 'self'"
                )
            else:
                # Defense in depth: even a mislabeled file must not run as a page.
                response.headers["Content-Security-Policy"] = "sandbox; default-src 'none'"
            return response

        @collab_route("GET", "download")
        async def workspace_download(request: Request, session_id: str, path: str = ""):
            target = await browse_call(
                hubfiles.download_target, session_workspace(session_id), path
            )
            response = FileResponse(
                target, media_type="application/octet-stream", filename=target.name
            )
            response.headers["Content-Security-Policy"] = "sandbox; default-src 'none'"
            response.headers["X-Content-Type-Options"] = "nosniff"
            return response

        @collab_route("GET", "download/zip")
        async def workspace_download_zip(request: Request, session_id: str, check: str = ""):
            """Stream a zip of the ``path`` params (files or folders) as it is built.

            With ``check``, only report what the archive would hold, so the
            browser can show limit errors before it starts saving.
            """
            name, files, total = await browse_call(
                hubtransfers.zip_plan,
                session_workspace(session_id),
                request.query_params.getlist("path"),
            )
            if flag(check):
                return {"name": name, "files": len(files), "bytes": total}
            response = StreamingResponse(
                hubtransfers.zip_stream(files),
                media_type="application/zip",
                headers={"Content-Disposition": content_disposition(name)},
            )
            response.headers["Content-Security-Policy"] = "sandbox; default-src 'none'"
            return response

        # -- uploads and empty folders (workspace writes; see ene/hub/transfers.py) ---

        async def stream_upload(request: Request, open_upload) -> dict:
            """Stream the raw request body into an upload from *open_upload*.

            The part file is deleted unless every declared byte arrives and
            the commit succeeds, so a cancelled or dropped upload leaves
            nothing behind. Disk writes run off the event loop.
            """
            try:
                declared = int(request.headers.get("content-length", ""))
            except ValueError as exc:
                raise HTTPException(status_code=411, detail="Content-Length is required.") from exc
            if declared < 0:
                raise HTTPException(status_code=400, detail="Invalid Content-Length.")
            if declared > hubtransfers.MAX_UPLOAD_BYTES:
                raise HTTPException(
                    status_code=413,
                    detail=f"Files over {hubtransfers.MAX_UPLOAD_BYTES // (1024 * 1024)} MB cannot be uploaded.",
                )
            # Counted on the event loop only, so no lock is needed.
            if self._active_uploads >= MAX_ACTIVE_UPLOADS:
                raise HTTPException(status_code=429, detail="Too many uploads at once. Try again shortly.")
            self._active_uploads += 1
            loop = asyncio.get_running_loop()
            upload = None
            try:
                upload = await browse_call(dispatch, request, open_upload)
                buffer = bytearray()
                received = 0
                async for chunk in request.stream():
                    recheck_member(request)
                    received += len(chunk)
                    if received > declared:
                        raise HTTPException(status_code=400, detail="The upload is larger than declared.")
                    buffer += chunk
                    if len(buffer) >= UPLOAD_WRITE_BYTES:
                        data = bytes(buffer)
                        buffer.clear()
                        await loop.run_in_executor(None, upload.write, data)
                if received != declared:
                    raise HTTPException(status_code=400, detail="The upload was incomplete.")
                if buffer:
                    await loop.run_in_executor(None, upload.write, bytes(buffer))
                recheck_member(request)
                result = await browse_call(dispatch, request, upload.commit)
                upload = None
                return result
            except ClientDisconnect as exc:
                raise HTTPException(status_code=400, detail="The upload was cancelled.") from exc
            except OSError as exc:
                full = exc.errno in (errno.ENOSPC, errno.EDQUOT)
                raise HTTPException(
                    status_code=507 if full else 403,
                    detail="The disk is full." if full else "Could not write the file.",
                ) from exc
            finally:
                self._active_uploads -= 1
                if upload is not None:
                    upload.abort()

        def flag(value: str) -> bool:
            return value.lower() in {"1", "true", "yes"}

        @collab_route("POST", "upload")
        async def workspace_upload(
            request: Request, session_id: str, dir: str = "", name: str = "", overwrite: str = "", folder: str = ""
        ):
            """Save a raw file body, or create a single empty folder with ``folder=1``."""
            workspace = session_workspace(session_id)
            if flag(folder):
                return await browse_call(dispatch, request, hubtransfers.create_folder, workspace, dir, name)
            result = await stream_upload(
                request,
                lambda: hubtransfers.prepare_upload(workspace, dir, name, flag(overwrite)),
            )
            self._log_dim(f"upload: {result['path']} ({result['size']} bytes)")
            return result

        @collab_route("POST", "upload/check")
        async def workspace_upload_check(request: Request, session_id: str):
            """Which of ``names`` would replace an existing entry in ``dir``."""
            body = await read_json_body(request, MAX_UPLOAD_CHECK_BYTES)
            names = body.get("names")
            if not isinstance(names, list) or not all(isinstance(item, str) for item in names):
                raise HTTPException(status_code=400, detail="Invalid file names.")
            existing = await browse_call(
                hubtransfers.existing_uploads,
                session_workspace(session_id),
                str(body.get("dir", "")),
                names,
            )
            return {"existing": existing}

        @collab_route("POST", "attachments")
        async def upload_attachment(request: Request, session_id: str, name: str = ""):
            """Save the raw body as a message attachment under ``.ene/uploads/``."""
            workspace = session_workspace(session_id)
            session = self.get_session(session_id)
            bucket = str(session.meta.get("conversation_id", "")) if session is not None else ""
            result = await stream_upload(
                request,
                lambda: hubtransfers.prepare_attachment(workspace, bucket or session_id, name),
            )
            with self._attachment_lock:
                self._attachments.setdefault(session_id, set()).add((workspace, result["path"]))
            return result

        @collab_route("POST", "attachments/delete")
        async def delete_attachment(request: Request, session_id: str):
            body = await read_json_body(request, MAX_BODY_BYTES)
            workspace = session_workspace(session_id)
            path = str(body.get("path", ""))
            await browse_call(dispatch, request, hubtransfers.delete_attachment, workspace, path)
            with self._attachment_lock:
                self._attachments.get(session_id, set()).discard((workspace, path))
            return {"ok": True}

        @collab_route("GET", "diff")
        async def workspace_diff(
            request: Request, session_id: str, path: str = "", commit: str = ""
        ):
            return await browse_call(
                hubfiles.git_diff, session_workspace(session_id), path, commit
            )

        @collab_route("GET", "log")
        async def workspace_log(request: Request, session_id: str, path: str = ""):
            return await browse_call(
                hubfiles.git_log, session_workspace(session_id), path
            )

        # One `git status` scan per workspace at a time; requests arriving
        # during a scan share its result instead of stacking slow scans.
        change_scans: dict[str, asyncio.Future] = {}

        @collab_route("GET", "changes")
        async def workspace_changes(request: Request, session_id: str):
            workspace = session_workspace(session_id)
            scan = change_scans.get(workspace)
            if scan is None:
                scan = asyncio.ensure_future(browse_call(hubfiles.git_changes, workspace))
                change_scans[workspace] = scan

                def finished(task: asyncio.Future) -> None:
                    change_scans.pop(workspace, None)
                    if not task.cancelled():
                        task.exception()  # retrieved even if every requester left

                scan.add_done_callback(finished)
            # A disconnecting requester must not cancel a scan others await.
            return await asyncio.shield(scan)

        @collab_route("GET", "branch")
        async def workspace_branch(request: Request, session_id: str):
            return await browse_call(hubfiles.git_branch, session_workspace(session_id))

        @app.post("/api/sessions/{session_id}/git/commit-push")
        async def workspace_git_commit_push(request: Request, session_id: str):
            """Owner-only Git commit and/or push inside the session workspace."""
            require_csrf(request)
            body = await read_json_body(
                request, hubgit.MAX_COMMIT_MESSAGE_BYTES * 2 + 4096
            )
            workspace = session_workspace(session_id)
            loop = asyncio.get_running_loop()
            try:
                result = await loop.run_in_executor(
                    None,
                    lambda: hubgit.commit_and_push(
                        workspace,
                        body.get("message", ""),
                        push=body.get("push", True),
                        stage_all=body.get("stage_all", True),
                    ),
                )
            except hubgit.GitActionError as exc:
                raise HTTPException(status_code=exc.status, detail=str(exc)) from exc
            if result.get("committed") or result.get("pushed"):
                parts = []
                if result.get("committed"):
                    parts.append(f"commit {result.get('commit') or ''}".strip())
                if result.get("pushed"):
                    target = result.get("upstream") or result.get("branch") or "remote"
                    parts.append(f"push -> {target}")
                self._log_dim(f"git: {', '.join(parts)}")
            return result

        # -- skill & persona library (local discovery + Git-backed ene lib) -

        async def library_call(fn, *args, **kwargs):
            loop = asyncio.get_running_loop()
            try:
                return await loop.run_in_executor(None, lambda: fn(*args, **kwargs))
            except hublibrary.HubLibraryError as exc:
                raise HTTPException(status_code=exc.status, detail=str(exc)) from exc

        # Coalesce concurrent manual remote refreshes for the same workspace/kind.
        library_refreshes: dict[tuple[str, str], asyncio.Future] = {}

        @app.get("/api/sessions/{session_id}/library")
        async def session_library(
            request: Request, session_id: str, kind: str = "skill"
        ):
            """Offline view of local skills/personas and the cached library."""
            require_login(request)
            return await library_call(
                hublibrary.list_library,
                session_workspace(session_id),
                kind,
                refresh=False,
            )

        @app.post("/api/sessions/{session_id}/library/refresh")
        async def session_library_refresh(request: Request, session_id: str):
            """Fetch the configured Git library and return the refreshed listing."""
            require_csrf(request)
            body = await read_json_body(request, MAX_BODY_BYTES)
            try:
                kind = hublibrary.validate_kind(body.get("kind", "skill"))
            except hublibrary.HubLibraryError as exc:
                raise HTTPException(status_code=exc.status, detail=str(exc)) from exc
            workspace = session_workspace(session_id)
            key = (workspace, kind)
            task = library_refreshes.get(key)
            if task is None:
                task = asyncio.ensure_future(
                    library_call(
                        hublibrary.list_library, workspace, kind, refresh=True
                    )
                )
                library_refreshes[key] = task

                def finished(done: asyncio.Future) -> None:
                    library_refreshes.pop(key, None)
                    if not done.cancelled():
                        done.exception()

                task.add_done_callback(finished)
            return await asyncio.shield(task)

        @app.post("/api/sessions/{session_id}/library/install")
        async def session_library_install(request: Request, session_id: str):
            require_csrf(request)
            body = await read_json_body(request, MAX_BODY_BYTES)
            workspace = session_workspace(session_id)
            return await library_call(
                hublibrary.install_items,
                workspace,
                body.get("kind", "skill"),
                body.get("names"),
            )

        @app.post("/api/sessions/{session_id}/library/update")
        async def session_library_update(request: Request, session_id: str):
            require_csrf(request)
            body = await read_json_body(request, MAX_BODY_BYTES)
            workspace = session_workspace(session_id)
            return await library_call(
                hublibrary.update_items,
                workspace,
                body.get("kind", "skill"),
                body.get("names"),
                force=body.get("force", False),
            )

        @app.post("/api/sessions/{session_id}/library/upload")
        async def session_library_upload(request: Request, session_id: str):
            require_csrf(request)
            body = await read_json_body(request, MAX_BODY_BYTES)
            workspace = session_workspace(session_id)
            return await library_call(
                hublibrary.upload_items,
                workspace,
                body.get("kind", "skill"),
                body.get("names"),
                force=body.get("force", False),
            )

        @app.post("/api/sessions/{session_id}/library/remove")
        async def session_library_remove(request: Request, session_id: str):
            require_csrf(request)
            body = await read_json_body(request, MAX_BODY_BYTES)
            workspace = session_workspace(session_id)
            return await library_call(
                hublibrary.remove_items,
                workspace,
                body.get("kind", "skill"),
                body.get("names"),
                scope=str(body.get("scope", "local")),
            )

        # -- browser websocket: control channel or per-session stream -------

        async def serve_socket(
            websocket, channel: str, make_serve, session_id: str, *, collab_only: bool = False
        ) -> None:
            """Authenticate in this route's namespace before starting either relay.

            Shared by every browser socket: cookie plus same-origin check, the
            client cap, and closing the socket when the login ends.
            """
            await websocket.accept()
            # Origin first: a cross-site page learns nothing about the login,
            # and a proxy that rewrites Host gets a reason, not a sign-in loop.
            origin = websocket.headers.get("origin")
            host = websocket.headers.get("host")
            if not valid_origin(origin, host):
                warn_origin(origin, host)
                await websocket.close(code=CLOSE_BAD_ORIGIN)
                return
            grant = None
            if "share_id" in websocket.path_params:
                grant = cookie_grant(websocket, session_id or None)
                if grant is None or (collab_only and grant.mode != "collab"):
                    await websocket.close(code=4403)
                    return
                csrf = grant.csrf
                websocket.state.share = grant
                revoked = grant.members[session_id].revoked if session_id else grant.revoked
            else:
                login_id = websocket.cookies.get(COOKIE_NAME)
                csrf = authenticate_cookie(login_id)
                if csrf is None:
                    await websocket.close(code=4403)
                    return
                revoked = login_revocations[login_id]
            with self._client_lock:
                if self._clients >= MAX_CLIENTS:
                    await websocket.close(code=4429)
                    return
                self._clients += 1
                count = self._clients
            self._log_dim(f"web client connected ({channel}, {count} sockets)")

            def require_socket_login() -> ShareGrant | None:
                if grant is not None:
                    current = shares.get(grant.id, session_id or None)
                    if current is None or (session_id and current.members[session_id] is not grant.members[session_id]):
                        raise WebSocketDisconnect(code=4403)
                    return current
                if authenticate_cookie(login_id, refresh=False) is None:
                    raise WebSocketDisconnect(code=4403)
                return None

            async def watch_login():
                while True:
                    require_socket_login()
                    if grant is not None:
                        expires = grant.expires_at
                    else:
                        with self._login_lock:
                            expires = self._logins[login_id][0]
                    try:
                        await asyncio.wait_for(
                            revoked.wait(), max(0.001, expires - time.time())
                        )
                    except asyncio.TimeoutError:
                        # HTTP activity may have extended the expiry while
                        # this socket was waiting; re-read the current login.
                        continue
                    raise WebSocketDisconnect(code=4403)

            try:
                await self._race(make_serve(csrf, require_socket_login, grant), watch_login())
            except WebSocketDisconnect as exc:
                # A missing session can already have closed the relay while
                # its member-revocation event was waking the watchdog.
                if exc.code == 4403 and websocket.application_state == WebSocketState.CONNECTED:
                    await websocket.close(code=4403)
            except Exception:
                pass
            finally:
                with self._client_lock:
                    self._clients -= 1
                    count = self._clients
                self._log_dim(f"web client disconnected ({channel}, {count} sockets)")

        def guard_outbound(ws: WebSocket, session_id: str) -> WebSocket:
            # Control listings check their exact membership snapshot after
            # serialization in send_listing; all member frames bind to one ID.
            if "share_id" not in ws.path_params or not session_id:
                return ws

            async def send(message):
                # Validate AFTER frame materialization: the worker reader or
                # registry poller can advance identity on another thread.
                if message["type"] == "websocket.send" and not member_current(ws.state.share, session_id):
                    raise WebSocketDisconnect(code=4403)
                await ws.send(message)

            return WebSocket(ws.scope, ws.receive, send)

        @app.websocket("/api/ws")
        @app.websocket("/s/{share_id}/api/ws")
        async def websocket_endpoint(websocket: WebSocket):
            session_id = websocket.query_params.get("session", "")
            websocket = guard_outbound(websocket, session_id)
            channel = f"session {session_id[:8]}" if session_id else "control"

            def make_serve(csrf, require_socket_login, grant):
                if session_id:
                    return self._serve_browser_session(
                        websocket, csrf, session_id, require_socket_login,
                        grant=grant,
                    )
                return self._serve_browser_control(websocket, csrf, require_socket_login, grant)

            await serve_socket(websocket, channel, make_serve, session_id)

        @app.websocket("/api/sessions/{session_id}/terminals/{terminal_id}/ws")
        @app.websocket("/s/{share_id}/api/sessions/{session_id}/terminals/{terminal_id}/ws")
        async def terminal_socket(websocket: WebSocket, session_id: str, terminal_id: str):
            websocket = guard_outbound(websocket, session_id)
            await serve_socket(
                websocket,
                f"terminal {terminal_id[:6]}",
                lambda _csrf, require_socket_login, _grant: self._serve_terminal(
                    websocket, session_id, terminal_id, require_socket_login
                ),
                session_id, collab_only=True,
            )

        # Compressed here rather than app-wide: API responses carry secrets
        # (CSRF tokens) next to user-controlled text.
        app.mount(
            "/assets",
            GZipMiddleware(
                StaticFiles(directory=assets / "assets", check_dir=False),
                minimum_size=1024,
                compresslevel=6,
            ),
            name="assets",
        )
        return app

    # -- browser: control channel (session list) ---------------------------

    def _control_listing(self, grant: ShareGrant | None = None) -> dict:
        if grant is None:
            return {"sessions": self._session_list(), "starred": self._starred_list()}
        selected = {s["id"]: s for s in self._session_list() if s["id"] in grant.members}
        listing = [selected[sid] for sid in grant.members if sid in selected]
        if grant.mode == "read":
            # Keep the SessionSummary wire shape without disclosing the owner's
            # absolute path, saved conversation id, host or process metadata.
            listing = [{
                **{key: s[key] for key in ("id", "name", "title", "attached_by", "state")},
                "viewers": s.get("viewers", 0),
                "cwd": "", "conversation_id": "", "host": "", "model": "", "preview": "",
            } for s in listing]
        else:
            listing = [_collab_summary(entry) for entry in listing]
        return {"sessions": listing, "share_mode": grant.mode}

    async def _serve_browser_control(
        self, websocket, csrf: str, require_login, grant: ShareGrant | None = None
    ) -> None:
        async def send_listing(**fields):
            while True:
                snapshot = require_login()
                frame = {"type": "sessions", **fields, **self._control_listing(snapshot)}
                if grant is None:
                    await websocket.send_json(frame)
                    return
                # Validate the exact membership used to build this frame, not
                # just a still-valid cookie. Never close a surviving control
                # socket or send a stale list; retry with the smaller snapshot.
                text = json.dumps(frame, separators=(",", ":"), ensure_ascii=False)
                if require_login() is snapshot:
                    await websocket.send_text(text)
                    return

        seq = self._control.latest_seq
        await send_listing(csrf=csrf, host=self.hostname)

        async def push_updates():
            nonlocal seq
            while True:
                if self._control.latest_seq != seq:
                    require_login()
                    events = self._control.after(seq) if grant is None else ()
                    seq = self._control.latest_seq
                    await send_listing()
                    # One-shot hints after the list that contains their target.
                    for event in events:
                        if event.type == "session_focus":
                            await websocket.send_json({"type": "focus", **event.data})
                    continue
                self._control_notify.clear()
                if self._control.latest_seq != seq:
                    continue
                try:
                    await asyncio.wait_for(
                        self._control_notify.wait(), EVENT_WAIT_TIMEOUT
                    )
                except asyncio.TimeoutError:
                    pass

        async def drain():
            # Control channel accepts only browser heartbeats. A frame that is
            # not JSON is ignored rather than raised: letting it escape would
            # tear down the socket through the endpoint's blanket handler and
            # show up as an unexplained disconnect.
            while True:
                try:
                    payload = await self._receive_json(websocket)
                except json.JSONDecodeError:
                    continue
                require_login()
                if isinstance(payload, dict) and payload.get("type") == "ping":
                    await websocket.send_json({"type": "pong"})

        await self._race(push_updates(), drain())

    # -- browser: per-session event stream ---------------------------------

    async def _serve_browser_session(
        self, websocket, csrf: str, session_id: str, require_login, *, grant: ShareGrant | None = None
    ) -> None:
        share_mode = grant.mode if grant else None
        read_only = share_mode == "read"
        session = self.get_session(session_id)
        if session is None:
            await websocket.close(code=4404)
            return

        try:
            raw_seq = websocket.query_params.get("after", "0")
            seq = max(0, int(raw_seq))
        except ValueError:
            seq = 0
        # Clamp an out-of-range cursor (e.g. a reconnect against a fresh stream)
        # so replay always starts from a valid point.
        if seq > session.events.latest_seq:
            seq = 0

        def replay_point(s: RemoteSession, after_seq: int) -> tuple[int, dict]:
            """Where streaming resumes, and the older history left behind it.

            A reconnect continues from the client's cursor. A fresh client (or
            one whose cursor fell out of retained history) starts at the newest
            page and scrolls back with ``history`` requests.
            """
            floor = s.events.reset_seq if share_mode else 0
            if after_seq > 0 and after_seq >= floor and not s.events.has_replay_gap(after_seq):
                return after_seq, {"history_before": None, "detail_from": None}
            # Streaming replays from the bounded buffer, so the first page
            # never starts in the transcript-only part.
            page = s.events.page_before(
                s.events.latest_seq + 1, HISTORY_PAGE_EVENTS, condensed=False
            )
            start = page.events[0].seq if page.events else s.events.latest_seq + 1
            return start - 1, {
                "history_before": start if page.more else None,
                "detail_from": page.detail_from,
            }

        def history_frame(s: RemoteSession, before: object) -> dict:
            if not isinstance(before, int) or isinstance(before, bool) or before < 1:
                before = 1
            page = s.events.page_before(before, HISTORY_PAGE_EVENTS)
            return {
                "type": "history",
                "session": session_id,
                "stream_id": s.events.stream_id,
                "before": before,
                "events": [frame for event in page.events
                           if (frame := _browser_event(event, share_mode)) is not None],
                "history_before": (
                    page.events[0].seq if page.events and page.more else None
                ),
                "detail_from": page.detail_from,
            }

        def state_frame(
            s: RemoteSession, after_seq: int, history: dict, *, resync: bool = False
        ) -> dict:
            require_login()
            active_round = s.active_round
            pending = s.pending
            if share_mode and pending is not None and not _guest_input_visible(pending):
                pending = None
            return {
                "type": "state",
                "csrf": csrf,
                "session": session_id,
                "stream_id": s.events.stream_id,
                "latest_seq": s.events.latest_seq,
                # Same link, rebuilt timeline: actions in flight still get
                # their answers here, so the browser must not treat it as a
                # reconnect.
                "resync": resync,
                "max_frame_bytes": MAX_WS_FRAME_BYTES,
                "operation_id": s.operation_id,
                **({} if read_only else {
                    "process_status": s.process_status,
                    "processes": s.processes,
                    "context_status": s.context_status,
                    "active_indicator": s.active_indicator,
                    "commands": s.commands,
                    "prompt": (
                        s.prompt if not share_mode or (s.prompt and s.prompt["kind"] == "choice")
                        else None
                    ),
                    "pending": pending,
                    "info": s.info,
                }),
                "plan": s.plan,
                "replay_from": after_seq + 1,
                **history,
                "rounds": _guest_rounds(s.rounds) if share_mode else s.rounds,
                "active_round": _guest_round(active_round) if share_mode and active_round is not None else active_round,
                "viewers": s.viewers,
            }

        viewer_token = object()
        viewing = websocket.query_params.get("active") == "1"

        try:
            if viewing and session.set_viewer(viewer_token, True):
                self._notify_control()

            stream = session.events.stream_id
            seq, history = replay_point(session, seq)
            await websocket.send_json(state_frame(session, seq, history))

            async def send_events():
                nonlocal seq, stream
                while True:
                    current = self.get_session(session_id)
                    if current is None:
                        await websocket.close(code=4404)
                        return
                    # The event stream is replaced on agent reconnect (new
                    # stream_id, seq reset to 0). Re-issue state and restart from
                    # the head so the client rebuilds this session's timeline.
                    if current.events.stream_id != stream:
                        stream = current.events.stream_id
                        seq, history = replay_point(current, 0)
                        await websocket.send_json(state_frame(current, seq, history))
                    pending = await current.wait_events(seq, EVENT_WAIT_TIMEOUT)
                    if current.events.has_replay_gap(seq):
                        # This browser fell so far behind that events it never got
                        # were evicted; streaming on would silently skip them.
                        # Restart its timeline at the newest page instead.
                        seq, history = replay_point(current, seq)
                        await websocket.send_json(
                            state_frame(current, seq, history, resync=True)
                        )
                        continue
                    for event in pending:
                        frame = _browser_event(event, share_mode)
                        if frame is not None:
                            require_login()
                            await websocket.send_json(frame)
                        seq = event.seq

            async def receive_actions():
                nonlocal viewing
                while True:
                    try:
                        payload = await self._receive_json(websocket)
                    except WebSocketDisconnect:
                        return
                    except json.JSONDecodeError:
                        require_login()
                        await websocket.send_json({
                            "type": "rejected", "error": "Invalid JSON message."
                        })
                        continue
                    require_login()
                    if not isinstance(payload, dict):
                        continue
                    action = payload.get("type")
                    if action == "ping":
                        await websocket.send_json({"type": "pong"})
                        continue
                    if action == "visibility":
                        now_viewing = payload.get("active") is True
                        if now_viewing != viewing:
                            viewing = now_viewing
                            if self.get_session(session_id) is session and session.set_viewer(
                                viewer_token, viewing
                            ):
                                self._notify_control()
                        continue
                    if action == "history":
                        current = self.get_session(session_id)
                        if current is not None:
                            await websocket.send_json(
                                history_frame(current, payload.get("before"))
                            )
                        continue
                    # Only the explicitly handled viewing operations above are
                    # available on a read-only link, including on reconnect.
                    if read_only:
                        await websocket.send_json({
                            "type": "rejected", "error": "This share is read-only.",
                            "action_id": payload.get("action_id", ""),
                        })
                        continue
                    if action not in {
                        "submit", "withdraw_pending", "prompt_response",
                        "prompt_cancel", "cancel",
                    }:
                        await websocket.send_json({
                            "type": "rejected", "error": "Unknown action type."
                        })
                        continue
                    if action == "submit" and share_mode == "collab":
                        error = _collab_submit_error(str(payload.get("text", "")))
                        if error:
                            await websocket.send_json({
                                "type": "rejected", "error": error,
                                "action_id": payload.get("action_id", ""),
                            })
                            continue
                    if share_mode == "collab" and action in {"prompt_response", "prompt_cancel", "cancel"}:
                        current = self.get_session(session_id)
                        prompt = current.prompt if current is not None else None
                        # Only ask_user has a distinct kind. Generic select/text
                        # prompts can be owner dialogs; do not infer intent from labels.
                        if action == "cancel":
                            # Cancelling an operation can also dismiss its open prompt.
                            if (
                                current is None or not current.operation_id
                                or current.operation_id != payload.get("operation_id")
                                or (prompt is not None and prompt["kind"] != "choice")
                            ):
                                error = ("Only the owner can dismiss this prompt." if prompt and prompt["kind"] != "choice"
                                         else "This operation is no longer active.")
                                await websocket.send_json({"type": "cancel_ack", "ok": False, "error": error})
                                continue
                        elif (
                            prompt is None or prompt["kind"] != "choice"
                            or not prompt["id"] or prompt["id"] != payload.get("id")
                        ):
                            await websocket.send_json({
                                "type": "prompt_ack", "ok": False,
                                "error": "Collaborators may only answer or dismiss the current ask_user question.",
                            })
                            continue
                    if action == "prompt_response":
                        answer = str(payload.get("answer", ""))
                        if len(answer.encode("utf-8")) > MAX_ANSWER_BYTES:
                            await websocket.send_json({
                                "type": "prompt_ack",
                                "ok": False,
                                "error": "The answer is too large.",
                            })
                            continue
                    try:
                        ok, duplicate = await self._deduplicated_forward(session_id, payload, grant)
                        prompt_error = self._prompt_errors.pop(id(payload), "")
                    except LiveError as exc:
                        ok, duplicate, prompt_error = False, False, str(exc)
                    finally:
                        self._prompt_errors.pop(id(payload), None)
                    if action in {"submit", "withdraw_pending"}:
                        action_id = payload.get("action_id", "")
                        if ok:
                            await websocket.send_json({
                                "type": "accepted",
                                "action_id": action_id,
                                **({"duplicate": True} if duplicate else {}),
                            })
                        else:
                            await websocket.send_json({
                                "type": "rejected",
                                "error": prompt_error or "The session is no longer attached.",
                                "action_id": action_id,
                            })
                    elif action in {"prompt_response", "prompt_cancel"}:
                        await websocket.send_json({
                            "type": "prompt_ack",
                            "ok": ok,
                            **({"error": prompt_error} if not ok and prompt_error else {}),
                        })
                    elif action == "cancel":
                        await websocket.send_json({"type": "cancel_ack", "ok": ok,
                                                   **({"error": prompt_error} if not ok and prompt_error else {})})

            await self._race(send_events(), receive_actions())
        finally:
            if session.set_viewer(viewer_token, False):
                self._notify_control()

    # -- browser: terminal stream -------------------------------------------

    async def _serve_terminal(
        self, websocket, session_id: str, terminal_id: str, require_login
    ) -> None:
        """Relay one terminal: binary frames carry raw bytes both ways.

        On connect the retained scrollback is replayed, followed by
        ``{"type": "replayed"}``; if a full-screen program is running, its
        size is briefly shifted so it repaints. Text frames from the browser
        are ``ping`` / ``resize`` / ``hidden``; the hub sends ``pong``,
        ``{"type": "size", "cols": ..., "rows": ...}`` for the negotiated PTY
        size, ``{"type": "foreground", "busy": ...}`` whenever a program
        other than the shell takes or returns the terminal (checked as output
        arrives), and, once the shell is gone, ``{"type": "exit", "code": ...}``.
        A viewer that falls too far behind is closed with 1013 and replays on
        reconnect.
        """
        terminal = self.terminals.get(session_id, terminal_id)
        if terminal is None:
            await websocket.close(code=4404)
            return
        loop = asyncio.get_running_loop()
        pending = bytearray()
        state: dict = {"exit": None, "overflow": False, "size": None, "force_size": False}
        wake = asyncio.Event()

        def push(kind: str, payload: object) -> None:  # on the event loop
            if kind == "data":
                pending.extend(payload)  # type: ignore[arg-type]
                if len(pending) > MAX_TERMINAL_BACKLOG:
                    state["overflow"] = True
            elif kind == "size":
                state["size"] = payload
            else:
                state["exit"] = payload
            wake.set()

        def on_output(kind: str, payload: object) -> None:  # on the reader thread
            try:
                loop.call_soon_threadsafe(push, kind, payload)
            except RuntimeError:
                pass  # the loop is shutting down

        snapshot, alive = terminal.subscribe(on_output)
        foreground = {"busy": None}
        reported_size = {"value": None}

        async def report_foreground() -> None:
            busy = terminal.foreground_busy()
            if busy != foreground["busy"]:
                foreground["busy"] = busy
                await websocket.send_json({"type": "foreground", "busy": busy})

        async def report_size(cols: int, rows: int, *, force: bool = False) -> None:
            size = (cols, rows)
            if force or size != reported_size["value"]:
                reported_size["value"] = size
                await websocket.send_json({"type": "size", "cols": cols, "rows": rows})

        try:
            require_login()
            if snapshot:
                await websocket.send_bytes(snapshot)
            # Queries in the replay (cursor position, device attributes) were
            # answered long ago; the browser drops what it generates until here.
            await websocket.send_json({"type": "replayed"})
            if alive:
                await report_foreground()
                await report_size(terminal.cols, terminal.rows)
                if foreground["busy"] and terminal.alternate_screen():
                    # A replay cut by the scrollback limit leaves a full-screen
                    # program half drawn; a brief size change makes it repaint.
                    # Inline programs (Claude Code, Codex) are left alone: on
                    # the main screen a repaint can reprint their output.
                    terminal.nudge(True)
                    try:
                        await asyncio.sleep(TERMINAL_REDRAW_NUDGE)
                    finally:
                        terminal.nudge(False)
            else:
                await websocket.send_json({"type": "exit", "code": terminal.exit_code})

            async def send_output():
                while alive:
                    await wake.wait()
                    wake.clear()
                    require_login()
                    if state["overflow"]:
                        await websocket.close(code=1013)
                        return
                    if pending:
                        data = bytes(pending)
                        pending.clear()
                        await websocket.send_bytes(data)
                        await report_foreground()
                    if state["size"] is not None:
                        cols, rows = state["size"]
                        force = state["force_size"]
                        state["size"] = None
                        state["force_size"] = False
                        await report_size(cols, rows, force=force)
                    if state["exit"] is not None:
                        await websocket.send_json({"type": "exit", "code": state["exit"]})
                        break
                await asyncio.Event().wait()  # keep the socket for the client to close

            async def receive_input():
                while True:
                    message = await websocket.receive()
                    if message["type"] == "websocket.disconnect":
                        return
                    require_login()
                    data = message.get("bytes")
                    if data is not None:
                        if 0 < len(data) <= MAX_TERMINAL_INPUT:
                            # Never blocks: input the shell is not reading
                            # yet queues inside the terminal.
                            terminal.write(data)
                        continue
                    try:
                        payload = json.loads(message.get("text") or "")
                    except (json.JSONDecodeError, TypeError, ValueError):
                        continue
                    if not isinstance(payload, dict):
                        continue
                    action = payload.get("type")
                    if action == "ping":
                        await websocket.send_json({"type": "pong"})
                    elif action == "resize":
                        cols = clamp_size(payload.get("cols"), terminal.cols)
                        rows = clamp_size(payload.get("rows"), terminal.rows)
                        terminal.set_viewer_size(on_output, (cols, rows))
                        # Route size reporting through send_output so only one
                        # task writes size frames, and remind this viewer even
                        # when a smaller peer kept the PTY size unchanged.
                        state["size"] = (terminal.cols, terminal.rows)
                        state["force_size"] = True
                        wake.set()
                    elif action == "hidden":
                        terminal.set_viewer_size(on_output, None)

            await self._race(send_output(), receive_input())
        finally:
            terminal.unsubscribe(on_output)

    async def _deduplicated_forward(
        self, session_id: str, payload: dict, grant: ShareGrant | None = None
    ) -> tuple[bool, bool]:
        """Forward an action at most once per ``action_id``; return (ok, duplicate).

        Browsers re-send an unacknowledged submit after reconnecting, because
        the original may or may not have reached the worker before the network
        dropped. Remembering each action's verdict (including one still in
        flight) makes that retry safe: the worker sees the message once.
        A transport failure is forgotten so a later retry can still deliver.
        """
        action = payload.get("type")
        action_id = payload.get("action_id")
        scope = (grant,) if grant is not None else ()
        session = self.get_session(session_id)
        if (
            session is None
            or action not in {"submit", "withdraw_pending"}
            or not isinstance(action_id, str)
            or not action_id
            or len(action_id) > MAX_ACTION_ID_LENGTH
        ):
            return await self._forward_to_worker(session_id, payload, *scope), False
        key = (grant.members[session_id].epoch if grant is not None else None, action, action_id)
        known = session.actions.get(key)
        if known is not None:
            session.actions.move_to_end(key)
            if known.done():
                return (not known.cancelled() and known.exception() is None
                        and bool(known.result())), True
            # Shielded: this socket closing must not cancel the forward.
            try:
                return bool(await asyncio.shield(known)), True
            except Exception:
                return False, True
        # The forward runs as its own task. Once sent, the worker may accept the
        # message even if the browser socket that asked goes away, so a retry
        # must find the verdict rather than forward a second copy.
        forward = asyncio.ensure_future(self._forward_to_worker(session_id, payload, *scope))
        session.actions[key] = forward
        while len(session.actions) > MAX_REMEMBERED_ACTIONS:
            session.actions.popitem(last=False)

        def forget_failure(task: asyncio.Future) -> None:
            # A failed delivery is forgotten so a later retry can still deliver.
            failed = task.cancelled() or task.exception() is not None or not task.result()
            if failed and session.actions.get(key) is task:
                session.actions.pop(key)

        forward.add_done_callback(forget_failure)
        return bool(await asyncio.shield(forward)), False

    async def _forward_to_worker(self, session_id: str, payload: dict, grant: ShareGrant | None = None) -> bool:
        """Send one browser action to the attached worker.

        ``submit``, ``withdraw_pending``, ``prompt_response``, and
        ``prompt_cancel`` wait for the worker's verdict, so a rejected action
        (such as a late answer to an already-resolved prompt) is reported
        truthfully instead of being acknowledged optimistically. The wait
        happens in an executor because the worker link is a blocking socket.
        """
        session = self.get_session(session_id)
        if session is None:
            return False
        action = payload.get("type")
        if grant is not None:
            if session.link is None:
                return False
            try:
                result = await asyncio.get_running_loop().run_in_executor(
                    self._action_executor, self._member_request, grant, session_id,
                    session.link, {**payload, "source": "web"},
                )
            except LiveError:
                return False
            if result.get("ok") is not True:
                raise LiveError(str(result.get("error") or "Shared action rejected."))
            return True
        if action == "submit":
            text = str(payload.get("text", ""))
            if _is_clear_command(text):
                return self._request_clear(
                    session_id, text, str(payload.get("action_id", ""))
                )
        link = session.link
        if link is None:
            return False
        loop = asyncio.get_running_loop()
        if action in {"submit", "withdraw_pending"}:
            message = {**payload, "source": "web"}
            try:
                response = await loop.run_in_executor(
                    self._action_executor, link.request, message
                )
            except LiveError:
                return False
            if response.get("ok"):
                if action == "submit":
                    self._keep_attachments(session_id, str(payload.get("text", "")))
                return True
            error = str(response.get("error", "The session rejected the action."))
            # Publishing into the session stream reaches every browser viewing
            # it, not just the one that acted.
            if action == "submit":
                session.ingest({
                    "type": "submission_rejected",
                    "data": {"action_id": payload.get("action_id", ""), "error": error},
                })
            else:
                session.ingest({
                    "type": "withdrawal_rejected",
                    "data": {"action_id": payload.get("action_id", ""), "error": error},
                })
            return True
        if action in {"prompt_response", "prompt_cancel"}:
            message = {**payload, "source": "web"}
            try:
                response = await loop.run_in_executor(
                    self._action_executor, link.request, message
                )
            except LiveError:
                return False
            if response.get("ok"):
                return True
            error = response.get("error")
            if isinstance(error, str) and error:
                self._prompt_errors[id(payload)] = error
            return False
        try:
            await loop.run_in_executor(
                self._action_executor, link.send, {**payload, "source": "web"}
            )
            return True
        except LiveError:
            return False

    @staticmethod
    async def _receive_json(websocket) -> object:
        """Receive one JSON text frame, closing the socket on a binary frame."""
        message = await websocket.receive()
        if message["type"] == "websocket.disconnect":
            raise WebSocketDisconnect(message.get("code", 1000))
        text = message.get("text")
        if text is None:
            await websocket.close(code=1003)
            raise WebSocketDisconnect(1003)
        return json.loads(text)

    @staticmethod
    async def _race(*coros) -> None:
        tasks = [asyncio.create_task(coro) for coro in coros]
        try:
            done, _ = await asyncio.wait(
                tasks, return_when=asyncio.FIRST_COMPLETED
            )
            for task in done:
                task.result()
        finally:
            for task in tasks:
                task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)

    # -- lifecycle ----------------------------------------------------------

    def _write_info(self) -> None:
        # The file holds the hub token, so it is created owner-only rather
        # than chmod-ed after a umask-permission write.
        _atomic_write(HUB_INFO_PATH, {
            # Discovery is local, so record a concrete connectable address
            # rather than the all-interfaces bind address.
            "host": LOOPBACK_HOST,
            "port": self.port,
            "token": self.token,
            "pid": os.getpid(),
            "started": time.time(),
        })

    def _remove_info(self) -> None:
        try:
            if HUB_INFO_PATH.exists():
                info = read_hub_info()
                if info and info.get("pid") == os.getpid():
                    HUB_INFO_PATH.unlink()
        except OSError:
            pass

    def _start_poller(self) -> None:
        # A previous run's thread has already exited (lifespan shutdown stops
        # it), so a restarted app needs a fresh one.
        if self._poll_thread is not None and self._poll_thread.is_alive():
            return
        self._poll_stop.clear()
        self._poll_thread = threading.Thread(
            target=self._poll_loop, name="ene-hub-registry", daemon=True
        )
        self._poll_thread.start()

    def start(self) -> None:
        import uvicorn

        with self._lifecycle_lock:
            if self._thread is not None:
                raise RuntimeError("The hub is already started.")
            config = uvicorn.Config(
                self.app,
                host=self.host,
                port=self.port,
                log_level="warning",
                proxy_headers=True,
                forwarded_allow_ips="127.0.0.1,::1",
                ws_max_size=MAX_WS_FRAME_BYTES,
            )
            self._server = uvicorn.Server(config)
            self._thread = threading.Thread(target=self._server.run, daemon=True)
            self._thread.start()
            deadline = time.time() + 10
            while (
                not self._server.started
                and self._thread.is_alive()
                and time.time() < deadline
            ):
                time.sleep(0.05)
            if not self._server.started:
                self._server.should_exit = True
                self._thread.join(timeout=5)
                self._server = None
                self._thread = None
                raise RuntimeError("The hub failed to start.")
            try:
                self._write_info()
            except BaseException:
                self._server.should_exit = True
                self._thread.join(timeout=5)
                self._server = None
                self._thread = None
                raise

    def stop(self) -> None:
        with self._lifecycle_lock:
            self._remove_info()
            self._poll_stop.set()
            # Release every worker slot explicitly. Without this, each attached
            # session would stay reserved until its heartbeat deadline expires,
            # blocking an immediate `ene attach`.
            with self._registry_lock:
                sessions = list(self._sessions.values())
                self._poll_changes.update(self._sessions)
                self._sessions.clear()
            self.terminals.close_all(timeout=3)
            with self._attachment_lock:
                unsent = list(self._attachments)
            for runtime_id in unsent:
                self._discard_attachments(runtime_id)
            for session in sessions:
                if session.link is not None:
                    try:
                        session.link.detach()
                    except Exception:
                        pass
            if self._poll_thread is not None:
                self._poll_thread.join(timeout=5)
                self._poll_thread = None
            if self._server is not None:
                self._server.should_exit = True
            if self._thread is not None:
                self._thread.join(timeout=5)
            self._translate_executor.shutdown(wait=False, cancel_futures=True)
            self._server = None
            self._thread = None
