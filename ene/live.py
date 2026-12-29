"""Persistent local worker discovery and authenticated loopback protocol."""

from __future__ import annotations

import json
import os
import re
import secrets
import socket
import subprocess
import sys
import threading
import time
import uuid
from collections.abc import Iterator
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from filelock import FileLock

from ene.utils.process import process_exited


LIVE_DIR = Path.home() / ".ene" / "live"
REGISTRY_LOCK = LIVE_DIR / ".lock"
CONNECT_TIMEOUT = 1.0
REQUEST_TIMEOUT = 5.0
# Generous: cold imports on slow shared filesystems (e.g. busy login nodes)
# can take tens of seconds before the worker binds its control port.
START_TIMEOUT = 60.0
# Bytes of worker startup output quoted in a startup failure message.
STARTUP_LOG_TAIL_BYTES = 4000
# Covers the worker's two shutdown watchdog phases (agent join, then cleanup).
STOP_TIMEOUT = 35.0
STOP_RECORD_GRACE = 40.0
# A live worker's discovery record must survive any length of control-plane
# unreachability. Long tool calls and process waits must not orphan a detached
# session merely because status probes fail; only a definitively exited worker
# is stale.
MAX_FRAME_BYTES = 2 * 1024 * 1024
# Private, one-time parent-to-worker credential handoff; never written to a record.
WORKER_API_KEY_ENV = "_ENE_WORKER_API_KEY"

# Attached terminals send a heartbeat ("ping") frame every
# TERMINAL_PING_INTERVAL seconds. A force-killed shell leaves a half-open
# loopback connection that may never signal EOF to the worker, so the worker
# treats an attachment that stays silent for TERMINAL_IDLE_TIMEOUT seconds as
# dead and releases the session instead of reserving it forever.
TERMINAL_PING_INTERVAL = 5.0
TERMINAL_IDLE_TIMEOUT = 20.0
# A reattach that lands inside the previous terminal's idle window waits for
# the worker to release it rather than reporting a conflict that resolves
# itself moments later.
ATTACH_WAIT_TIMEOUT = TERMINAL_IDLE_TIMEOUT + 5.0


class LiveError(RuntimeError):
    pass


class LiveNotFoundError(LiveError):
    """No live identity matched; a CLI may search saved conversations instead."""


class LiveBusyError(LiveError):
    """Another client holds the session's single attachment slot.

    ``owner`` is the client kind holding it (``"terminal"`` or ``"web"``). Only
    a terminal slot can self-release after its heartbeat deadline, so waiting
    out the conflict is worthwhile only for that owner.
    """

    def __init__(self, message: str, owner: str = "terminal"):
        super().__init__(message)
        self.owner = owner


def _ensure_live_dir() -> Path:
    LIVE_DIR.mkdir(parents=True, exist_ok=True)
    if os.name == "posix":
        LIVE_DIR.chmod(0o700)
    return LIVE_DIR


def record_path(runtime_id: str) -> Path:
    return _ensure_live_dir() / f"{runtime_id}.json"


def record_paths(*, include_pending: bool = False) -> Iterator[Path]:
    # Unlike Path.glob, propagate enumeration errors: an unavailable registry
    # is neither an empty peer list nor proof that a conversation is unclaimed.
    with os.scandir(LIVE_DIR) as entries:
        for entry in entries:
            if entry.name.endswith(".json") and (include_pending or not entry.name.endswith(".pending.json")):
                yield Path(entry.path)


def unlink_record(path: Path) -> None:
    """Remove a record and any startup log or destination claim it owns."""
    path.unlink(missing_ok=True)
    path.with_suffix(".log").unlink(missing_ok=True)
    if not path.name.endswith(".pending.json"):
        path.with_suffix(".pending.json").unlink(missing_ok=True)


def _atomic_write(path: Path, data: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    staging = path.with_name(f".{path.name}.{uuid.uuid4().hex}.tmp")
    # Records carry credentials: create owner-only so no umask window exposes them.
    fd = os.open(staging, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as handle:
        handle.write(json.dumps(data, ensure_ascii=False))
    os.replace(staging, path)


def read_record(path: Path) -> dict[str, Any] | None:
    try:
        value = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):  # Includes invalid UTF-8, JSON and oversized integers.
        return None
    return value if isinstance(value, dict) else None


def update_record(runtime_id: str, **changes: Any) -> dict[str, Any]:
    path = record_path(runtime_id)
    with FileLock(str(REGISTRY_LOCK)):
        record = read_record(path)
        if record is None:
            raise LiveError(f"Live session disappeared: {runtime_id}")
        record.update(changes)
        _atomic_write(path, record)
        return record


def _clear_unreachable(record: dict[str, Any]) -> dict[str, Any]:
    """Clear a transient probe marker without overwriting worker updates."""
    path = record_path(str(record.get("runtime_id", "")))
    with FileLock(str(REGISTRY_LOCK)):
        current = read_record(path)
        if current is None or current.get("token") != record.get("token"):
            return record
        if "unreachable_since" in current:
            current.pop("unreachable_since", None)
            _atomic_write(path, current)
        return current


def valid_pid(pid: object) -> bool:
    # OS process APIs take a pid_t (or a DWORD on Windows), not a JSON bigint.
    return type(pid) is int and 0 < pid <= (0xffffffff if os.name == "nt" else 0x7fffffff)


def _has_worker(record: dict[str, Any]) -> bool:
    pid = record.get("pid")
    return valid_pid(pid) and not process_exited(pid)


def _in_record_grace(record: dict[str, Any]) -> bool:
    # Startup may not have published a PID yet. Shutdown may have closed the
    # listener but not finished saving the conversation and stopping tools.
    if record.get("status") == "starting":
        return time.time() - float(record.get("created_at", 0)) < START_TIMEOUT
    if record.get("status") == "stopping":
        return time.time() - float(record.get("stopping_at", 0)) < STOP_RECORD_GRACE
    return False


def _reserved_conversation(
    workspace: str, conversation_id: str, own_path: Path | None = None,
) -> tuple[Path, dict[str, Any]] | None:
    """Under the registry lock, reap only dead owners of this conversation."""
    if conversation_id:
        for path in record_paths(include_pending=True):
            if path == own_path or (own_path is not None and path == own_path.with_suffix(".pending.json")):
                continue
            other = read_record(path)
            if (other and other.get("workspace") == workspace
                    and other.get("conversation_id") == conversation_id):
                if _in_record_grace(other) or _has_worker(other):
                    return path, other
                unlink_record(path)
    return None


def _check_conversation(workspace: str, conversation_id: str, own_path: Path) -> None:
    if _reserved_conversation(workspace, conversation_id, own_path) is not None:
        raise LiveError(f"Conversation '{conversation_id}' is already live")


def reserve_switch(runtime_id: str, outgoing: str, target: str) -> None:
    """Hold the destination without giving up the published (outgoing) ID.

    Older workers only check ``conversation_id`` in ``*.json`` under this same
    lock. Use a second record they recognize as a claim, but with no endpoint
    or worker credentials. New discovery never lists it as a worker. The PID
    gives an abandoned claim exactly the same lifetime as its owner's record.
    """
    path = record_path(runtime_id)
    pending = path.with_suffix(".pending.json")
    with FileLock(str(REGISTRY_LOCK)):
        record = read_record(path)
        if not record or record.get("conversation_id") != outgoing or pending.exists():
            raise LiveError("Session identity changed or a switch is already pending")
        if not valid_pid(record.get("pid")):
            raise LiveError("Session has no valid worker PID to hold a switch reservation")
        _check_conversation(record["workspace"], target, path)
        _atomic_write(pending, {
            "runtime_id": pending.stem, "workspace": record["workspace"],
            "conversation_id": target, "pid": record["pid"], "status": "reserved",
        })


def update_identity(
    runtime_id: str,
    *,
    name: str,
    workspace: str,
    conversation_id: str,
    finish_switch: bool = False,
) -> dict[str, Any]:
    """Publish an identity. Finish a handover on the ID actually adopted:
    install its public record before removing the temporary reservation.
    A failed final write keeps both claims instead of exposing a second writer.
    """
    name = validate_name(name) if name else ""
    workspace = str(Path(workspace).resolve())
    path = record_path(runtime_id)
    with FileLock(str(REGISTRY_LOCK)):
        record = read_record(path)
        if record is None:
            raise LiveError(f"Live session disappeared: {runtime_id}")
        pending = path.with_suffix(".pending.json")
        if finish_switch:
            hold = read_record(pending)
            if (not hold or workspace != record.get("workspace") or
                    conversation_id not in (record.get("conversation_id"), hold.get("conversation_id"))):
                raise LiveError("Session no longer holds the expected switch reservation")
        elif pending.exists():
            raise LiveError("Session has an unfinished switch")
        _check_conversation(workspace, conversation_id, path)
        record.update(
            name=name,
            workspace=workspace,
            conversation_id=conversation_id,
        )
        _atomic_write(path, record)
        if finish_switch:
            pending.unlink()
        return record


def merge_indicator_update(indicator: dict[str, Any], update: dict[str, Any]) -> None:
    """Fold a ``thinking_update`` event into the active indicator snapshot."""
    suffix = update.get("suffix")
    if isinstance(suffix, str):
        indicator["suffix"] = suffix
    tps = update.get("tps")
    if isinstance(tps, (int, float)) and not isinstance(tps, bool):
        indicator["tps"] = tps


def send_frame(sock: socket.socket, message: dict[str, Any]) -> None:
    payload = json.dumps(message, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    if len(payload) > MAX_FRAME_BYTES:
        raise LiveError("Live-session message is too large")
    sock.sendall(len(payload).to_bytes(4, "big") + payload)


def _remaining(deadline: float) -> float:
    remaining = deadline - time.monotonic()
    if remaining <= 0:
        raise TimeoutError("Live request deadline exceeded")
    return remaining


def _recv_exact(sock: socket.socket, size: int, deadline: float | None = None) -> bytes:
    chunks: list[bytes] = []
    remaining = size
    while remaining:
        if deadline is not None:
            sock.settimeout(_remaining(deadline))
        chunk = sock.recv(remaining)
        if not chunk:
            raise EOFError
        chunks.append(chunk)
        remaining -= len(chunk)
    return b"".join(chunks)


def recv_frame(sock: socket.socket, *, deadline: float | None = None) -> dict[str, Any]:
    size = int.from_bytes(_recv_exact(sock, 4, deadline), "big")
    if size <= 0 or size > MAX_FRAME_BYTES:
        raise LiveError("Invalid live-session frame")
    value = json.loads(_recv_exact(sock, size, deadline))
    if not isinstance(value, dict):
        raise LiveError("Invalid live-session message")
    return value


def connect(
    record: dict[str, Any], kind: str, *, deadline: float | None = None, **data: Any,
) -> socket.socket:
    sock: socket.socket | None = None
    try:
        timeout = CONNECT_TIMEOUT if deadline is None else min(CONNECT_TIMEOUT, _remaining(deadline))
        sock = socket.create_connection(("127.0.0.1", int(record.get("port", 0))), timeout=timeout)
        sock.settimeout(REQUEST_TIMEOUT if deadline is None else _remaining(deadline))
        send_frame(sock, {"type": kind, "token": record.get("token", ""), **data})
        reply = recv_frame(sock) if deadline is None else recv_frame(sock, deadline=deadline)
        if reply.get("ok") is not True:
            error = str(reply.get("error", "Live-session request rejected"))
            if reply.get("code") == "attached":
                owner = reply.get("owner")
                raise LiveBusyError(
                    error, owner if owner in {"terminal", "web"} else "terminal"
                )
            raise LiveError(error)
        if kind == "peer":
            if reply.get("peer_id") != record.get("runtime_id"):
                raise LiveError("Peer address was not confirmed")
            if "action" in data and reply.get("action") != data["action"]:
                raise LiveError("Peer action was not confirmed; upgrade the worker")
        return sock
    except LiveError:
        if sock is not None:
            sock.close()
        raise
    except (OSError, EOFError, ValueError, json.JSONDecodeError) as exc:
        if sock is not None:
            sock.close()
        raise LiveError("Could not connect to the live session") from exc


def probe(record: dict[str, Any]) -> dict[str, Any] | None:
    try:
        with connect(record, "status") as sock:
            return recv_frame(sock)
    except (OSError, EOFError, ValueError, LiveError, json.JSONDecodeError):
        return None


def list_records(*, clean: bool = True) -> list[dict[str, Any]]:
    _ensure_live_dir()
    records: list[dict[str, Any]] = []
    with FileLock(str(REGISTRY_LOCK)):
        paths = list(record_paths())
    for path in paths:
        record = read_record(path)
        if record is None:
            if clean:
                unlink_record(path)
            continue
        status = probe(record) if record.get("status") == "ready" else None
        if status is None:
            if _in_record_grace(record):
                records.append(record)
                continue
            if clean:
                now = time.time()
                unreachable_since = record.get("unreachable_since")
                if _has_worker(record):
                    # Status is advisory; process liveness is authoritative.
                    # A detached session may be unreachable throughout a long
                    # tool call or process wait. Never orphan a live worker by
                    # deleting the only record through which it can be attached
                    # or explicitly stopped.
                    if unreachable_since is None:
                        try:
                            record = update_record(
                                str(record["runtime_id"]), unreachable_since=now
                            )
                        except LiveError:
                            continue
                    records.append(record)
                    continue
                with FileLock(str(REGISTRY_LOCK)):
                    unlink_record(path)
            continue
        if clean and "unreachable_since" in record:
            record = _clear_unreachable(record)
        record.update(status.get("session", {}))
        records.append(record)
    return sorted(records, key=lambda item: float(item.get("created_at", 0)))


def is_runtime_id(identifier: str) -> bool:
    return re.fullmatch(r"[0-9a-fA-F]{32}", identifier) is not None


def resolve(identifier: str, *, fuzzy_name: bool = False) -> dict[str, Any]:
    identifier = identifier.strip()
    records = list_records()
    if is_runtime_id(identifier):
        # Never reinterpret a full (possibly stale) address as a name.
        matches = [r for r in records if r.get("runtime_id") == identifier.lower()]
    elif identifier:
        matches = [r for r in records if r.get("name") == identifier] or [
            r for r in records
            if r["runtime_id"].startswith(identifier.lower())
            or (fuzzy_name and str(r.get("name", "")).startswith(identifier))
        ]
    else:
        matches = []
    if len(matches) == 1:
        record = matches[0]
        if record.get("status", "ready") != "ready":
            raise LiveError(f"Live session is still {record.get('status', 'starting')}: {identifier}")
        return record
    if not matches:
        raise LiveNotFoundError(f"Live session not found: {identifier}")
    choices = "\n".join(f"  {r['runtime_id']}" for r in matches)
    raise LiveError(
        f"Ambiguous live session: {identifier}\n"
        f"Use a full runtime ID from these matches:\n{choices}"
    )


def find_conversation(workspace: str, conversation_id: str) -> dict[str, Any] | None:
    canonical = str(Path(workspace).resolve())
    _ensure_live_dir()
    with FileLock(str(REGISTRY_LOCK)):
        owner = _reserved_conversation(canonical, conversation_id)
        if owner is None:
            return None
        path, record = owner
        if path.name.endswith(".pending.json") or path.with_suffix(".pending.json").exists():
            # Neither ID is a safe attach target until commit or rollback.
            raise LiveError(f"Conversation '{conversation_id}' is switching; retry when it finishes")
        return record


def validate_name(name: str) -> str:
    name = name.strip()
    if not name:
        raise LiveError("Session name cannot be empty")
    if len(name) > 80 or any(ord(char) < 32 or ord(char) == 127 for char in name):
        raise LiveError("Session name must be at most 80 characters and contain no control characters")
    return name


def create_record(*, name: str, workspace: str, options: dict[str, Any]) -> dict[str, Any]:
    name = validate_name(name) if name else ""
    workspace = str(Path(workspace).resolve())
    runtime_id = uuid.uuid4().hex
    record = {
        "runtime_id": runtime_id,
        "name": name,
        "workspace": workspace,
        "conversation_id": options.get("resume") or "",
        "model": options.get("model", ""),
        "persona": options.get("persona", ""),
        "created_at": time.time(),
        "status": "starting",
        "port": 0,
        "pid": 0,
        "token": secrets.token_urlsafe(32),
        "options": options,
    }
    path = record_path(runtime_id)
    with FileLock(str(REGISTRY_LOCK)):
        _check_conversation(workspace, record["conversation_id"], path)
        _atomic_write(path, record)
    return record


def _reap(process: subprocess.Popen) -> None:
    process.wait()


def _startup_error(message: str, log_path: Path) -> LiveError:
    """Build a startup failure that quotes the worker's output.

    The log is removed with the failed record, so the message must carry it.
    """
    try:
        with log_path.open("rb") as log:
            log.seek(0, os.SEEK_END)
            log.seek(max(0, log.tell() - STARTUP_LOG_TAIL_BYTES))
            tail = log.read().decode("utf-8", "replace").strip()
    except OSError:
        tail = ""
    return LiveError(f"{message}\nWorker output:\n{tail}" if tail else message)


def launch_worker(record: dict[str, Any], *, api_key: str | None = None) -> dict[str, Any]:
    path = record_path(str(record["runtime_id"]))
    log_path = path.with_suffix(".log")
    env = os.environ.copy()
    env.pop(WORKER_API_KEY_ENV, None)
    if api_key is not None:
        env[WORKER_API_KEY_ENV] = api_key
    kwargs: dict[str, Any] = {"env": env}
    if os.name == "nt":
        kwargs["creationflags"] = (
            getattr(subprocess, "DETACHED_PROCESS", 0x00000008)
            | getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0x00000200)
        )
    else:
        kwargs["start_new_session"] = True
    with log_path.open("ab", buffering=0) as log:
        process = subprocess.Popen(
            [sys.executable, "-m", "ene.live_worker", str(path)],
            cwd=record["workspace"],
            stdin=subprocess.DEVNULL,
            stdout=log,
            stderr=log,
            close_fds=True,
            **kwargs,
        )
    # Reap the worker whenever it exits so a long-lived parent (the hub)
    # does not accumulate zombies.
    threading.Thread(
        target=_reap, args=(process,), name="ene-live-reaper", daemon=True
    ).start()
    try:
        deadline = time.monotonic() + START_TIMEOUT
        current: dict[str, Any] | None = record
        while time.monotonic() < deadline:
            # Read exit state first so an error the worker recorded before
            # exiting is reported instead of a bare exit code.
            exited = process.returncode is not None
            current = read_record(path)
            if current is None:
                raise _startup_error("Worker record disappeared during startup", log_path)
            if current.get("status") == "error":
                raise _startup_error(
                    str(current.get("error", "Worker failed to start")), log_path
                )
            if current.get("status") == "ready" and probe(current) is not None:
                return current
            # The reaper thread sets returncode once the worker exits.
            if exited:
                raise _startup_error(
                    f"Worker exited during startup (exit code {process.returncode})",
                    log_path,
                )
            time.sleep(0.05)
        stage = (current or {}).get("startup_stage") or "starting Python and importing Ene"
        raise _startup_error(
            f"Worker did not become ready within {START_TIMEOUT:g}s "
            f"(still {stage}); the host or its filesystem may be slow",
            log_path,
        )
    except BaseException:
        # The caller drops the record, so a worker left running here could
        # never be attached or stopped again.
        try:
            process.terminate()
        except OSError:
            pass
        raise


def start_session(*, name: str, workspace: str, options: dict[str, Any]) -> dict[str, Any]:
    resume = options.get("resume")
    if resume:
        existing = find_conversation(workspace, resume)
        if existing is not None:
            return existing
    options = dict(options)
    api_key = options.pop("api_key", None)
    record = create_record(name=name, workspace=workspace, options=options)
    try:
        return launch_worker(record, api_key=api_key)
    except BaseException:
        unlink_record(record_path(str(record["runtime_id"])))
        raise


def notify_session(record: dict[str, Any], text: str, source: str = "") -> None:
    """Queue an inbox notification in a live session, waking it when idle."""
    try:
        with connect(record, "notify", text=text, source=source):
            pass
    except LiveError:
        raise
    except (OSError, EOFError, ValueError, json.JSONDecodeError) as exc:
        raise LiveError("Lost connection while notifying the live session") from exc


def kill_session(record: dict[str, Any], *, share_epoch: str | None = None) -> None:
    # The scoped hello is deliberately unknown to older workers. Never send
    # an ordinary kill, even as a fallback, for a member-scoped stop.
    try:
        with (connect(record, "kill") if share_epoch is None else
              connect(record, "share_end", share_epoch=share_epoch)) as sock:
            recv_frame(sock)
    except LiveError:
        raise
    except (OSError, EOFError, ValueError, json.JSONDecodeError) as exc:
        raise LiveError("Lost connection while stopping the live session") from exc

    wait_session_stopped(record)


def wait_session_stopped(record: dict[str, Any]) -> None:
    """Finish cleanup after the worker accepted a stop on either connection."""
    try:
        pid = int(record.get("pid", 0))
    except (TypeError, ValueError):
        pid = 0
    if not process_exited(pid, STOP_TIMEOUT):
        raise LiveError("Session did not stop cleanly")

    # A watchdog exit cannot run worker cleanup. Remove only the same worker's
    # record; a replacement at this path must remain untouched.
    path = record_path(str(record.get("runtime_id", "")))
    with FileLock(str(REGISTRY_LOCK)):
        current = read_record(path)
        if current is not None and current.get("token") == record.get("token"):
            unlink_record(path)


@dataclass
class LiveStatus:
    runtime_id: str
    name: str
    conversation_id: str
    workspace: str
    model: str
    attached: bool
    attached_by: str
    busy: bool
