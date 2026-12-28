"""On-demand discovery, addressed inbox delivery, and bounded peer reads.

Presence records (including one-shot and in-process agents) are advisory; they
are not inbox addresses. Only a ready worker's private live record can supply
coordinates for an authenticated, explicitly addressed connection.
"""

from __future__ import annotations

import os
import re
import socket
import stat
import subprocess
import time
from collections.abc import Iterator
from pathlib import Path
from typing import Any

from ene import live

_ID = re.compile(r"[0-9a-f]{32}")
PEER_MESSAGE_LIMIT = 2000
# Discovery is a best-effort snapshot; a slow worker must not stall the tool.
_DISCOVERY_SECONDS = 3.0
_PROBE_SECONDS = 0.3
_MAX_ROWS = 64
_MAX_CWD = 512
_UNAVAILABLE = "Peer is not available. Check its current full ID in list_peers(scope='user')."


def _valid_id(value: object) -> bool:
    return isinstance(value, str) and _ID.fullmatch(value) is not None


def worktree_scope(work_dir: str | Path, *, timeout: float = 2.0) -> str | None:
    """Use Git's working tree (not the shared git-dir), else the exact cwd."""
    if timeout <= 0:
        return None
    try:
        directory = Path(work_dir).resolve(strict=True)
        if not directory.is_dir():
            return None
    except (OSError, RuntimeError, ValueError):
        return None
    # Resolve the checkout of the directory itself, even if ene was launched
    # by a git hook with GIT_DIR/GIT_WORK_TREE pointing somewhere else.
    env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
    try:
        result = subprocess.run(
            ["git", "rev-parse", "--show-toplevel"], cwd=directory, env=env,
            stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
            timeout=min(timeout, 2.0), check=False,
        )
        if result.returncode == 0:
            # Git terminates the path with a newline; whitespace can be part of it.
            raw = result.stdout.removesuffix(b"\n")
            if os.name == "nt":
                raw = raw.removesuffix(b"\r")
            root = Path(os.fsdecode(raw)).resolve(strict=True)
            if directory.is_relative_to(root):
                return str(root)
    except subprocess.TimeoutExpired:
        return None  # An unknown root isn't evidence of a non-Git directory.
    except (OSError, ValueError, RuntimeError):
        pass
    return str(directory)


def _in_scope(workspace: str, scope: str) -> bool:
    # Live workspace paths are canonical at registration. Skip unrelated trees
    # before starting Git; nested repositories still need the current root.
    if not Path(workspace).is_relative_to(scope):
        return False
    current = worktree_scope(workspace)
    return current is not None and Path(current) == Path(scope)


def _peer_capable(record: dict[str, Any], *, legacy: bool = False) -> bool:
    return (record.get("status") == "ready" and record.get("peer_inbox") is True
            and (legacy or record.get("peer_api") == 2))


def _ready_record(peer_id: str, *, legacy: bool = False) -> dict[str, Any] | None:
    if not _valid_id(peer_id):
        return None
    path = live.LIVE_DIR / f"{peer_id}.json"
    try:
        info = path.lstat()
    except OSError:
        return None
    if not stat.S_ISREG(info.st_mode) or (os.name == "posix" and info.st_uid != os.geteuid()):
        return None
    record = live.read_record(path)
    if (
        not record
        or record.get("runtime_id") != peer_id
        or not _peer_capable(record, legacy=legacy)
        or not isinstance(record.get("workspace"), str)
        or not isinstance(record.get("token"), str) or not record["token"]
        or type(record.get("port")) is not int or not 0 < record["port"] <= 65535
        or not live.valid_pid(record.get("pid"))
        or live.process_exited(record["pid"])
    ):
        return None
    return record


def _require_sender(work_dir: str | Path, runtime_id: str) -> str:
    own = _ready_record(runtime_id)
    if (
        own is None or own["pid"] != os.getpid()
        or Path(own["workspace"]) != Path(work_dir).resolve()
    ):
        raise live.LiveError("Peer tools require this agent's own ready live worker.")
    return own["workspace"]


def _candidates(exclude: str, deadline: float) -> Iterator[dict[str, Any]]:
    for path in live.record_paths():
        if time.monotonic() >= deadline:
            break
        if path.stem != exclude:
            record = _ready_record(path.stem)
            if record is not None:
                yield record


def _metadata(record: dict[str, Any], state: str) -> dict[str, str]:
    # Explicit allowlist: never fall back to a prompt or a task for the name.
    name, cwd = record.get("name"), record["workspace"]
    if not cwd.isprintable():
        cwd = ascii(cwd)[1:-1]
    return {
        "peer_id": record["runtime_id"],
        "name": name[:80] if isinstance(name, str) and name.isprintable() else "",
        "cwd": cwd if len(cwd) <= _MAX_CWD else cwd[:_MAX_CWD - 1] + "…",
        "state": state,
    }


def peer_choices(exclude_runtime_id: str) -> list[dict[str, str]]:
    """Advisory picker rows from the user's private registry; no sockets or Git."""
    records = _candidates(exclude_runtime_id, time.monotonic() + _DISCOVERY_SECONDS)
    # UI pickers apply their row limit after filtering by the user's query.
    return [_metadata(record, "ready") for record in records]


def list_peers(
    work_dir: str | Path, runtime_id: str, scope: str = "worktree",
) -> list[dict[str, str]]:
    """List reachable peers; never probe full status or return private records."""
    deadline = time.monotonic() + _DISCOVERY_SECONDS
    cwd = _require_sender(work_dir, runtime_id)
    if scope not in ("user", "worktree"):
        raise live.LiveError("Peer scope must be 'worktree' or 'user'.")
    tree = None
    roots: dict[str, str | None] = {}
    if scope == "worktree":
        tree = worktree_scope(cwd, timeout=deadline - time.monotonic())
        if tree is None:
            raise live.LiveError("Could not determine this worker's worktree.")
        roots[cwd] = roots[tree] = tree
    peers = []
    for record in _candidates(runtime_id, deadline):
        workspace = record["workspace"]
        if tree is not None:
            if not Path(workspace).is_relative_to(tree):
                continue
            if workspace not in roots:
                roots[workspace] = worktree_scope(workspace, timeout=deadline - time.monotonic())
            if roots[workspace] != tree:
                continue
        # Worktree is a local listing filter, not a trust boundary. A v2
        # recipient can answer directly without re-running Git on both ends.
        probe_deadline = min(deadline, time.monotonic() + _PROBE_SECONDS)
        try:
            with live.connect(
                record, "peer", peer_id=record["runtime_id"], sender_id=runtime_id,
                scope="user", action="state", deadline=probe_deadline,
            ) as sock:
                state = live.recv_frame(sock, deadline=probe_deadline).get("state")
            if state in ("input", "working", "waiting", "done"):
                peers.append(_metadata(record, state))
                if len(peers) >= _MAX_ROWS:
                    break
        except (OSError, EOFError, ValueError, live.LiveError):
            continue
    return peers


def validate_message(message: object) -> str:
    if not isinstance(message, str) or not message.strip():
        raise live.LiveError("Peer message must be nonempty text.")
    if len(message) > PEER_MESSAGE_LIMIT:
        raise live.LiveError(f"Peer message exceeds {PEER_MESSAGE_LIMIT} characters.")
    return message.strip()


def _resolve(target: str, runtime_id: str) -> dict[str, Any]:
    address = target.removeprefix("#").lower() if isinstance(target, str) else ""
    if not _valid_id(address):
        raise live.LiveError("Use a full 32-hex peer ID, optionally prefixed with #.")
    record = _ready_record(address)
    if record is None:
        raise live.LiveError(_UNAVAILABLE)
    if record["runtime_id"] == runtime_id:
        raise live.LiveError("Choose a different peer; this is your own live worker.")
    return record


def _open_target(
    work_dir: str | Path, runtime_id: str, target: str, action: str, **fields: Any,
) -> tuple[str, socket.socket]:
    _require_sender(work_dir, runtime_id)
    record = _resolve(target, runtime_id)
    try:
        return record["runtime_id"], live.connect(
            record, "peer", scope="user", peer_id=record["runtime_id"],
            sender_id=runtime_id, action=action, **fields,
        )
    except live.LiveError:
        raise live.LiveError(
            "Peer is not available. Verify the address and that the worker "
            "has been upgraded for user-scoped peer requests."
        ) from None


def notify_peer(work_dir: str | Path, runtime_id: str, peer_id: str, message: str) -> str:
    """Queue exactly one message; an acknowledgement confirms enqueue, not read."""
    text = validate_message(message)
    address, sock = _open_target(work_dir, runtime_id, peer_id, "notify")
    with sock:
        try:
            live.send_frame(sock, {"type": "peer_message", "text": text})
            reply = live.recv_frame(sock)
        except (OSError, EOFError, ValueError, live.LiveError):
            # A lost acknowledgement is not proof that the message wasn't queued.
            raise live.LiveError("Peer delivery could not be confirmed.") from None
        if reply.get("ok") is not True:
            raise live.LiveError(_UNAVAILABLE)
    return address


def validate_turns(turns: object) -> int:
    if type(turns) is not int or not 1 <= turns <= 5:
        raise live.LiveError("Peer history turns must be an integer from 1 to 5.")
    return turns


def peer_recent(
    work_dir: str | Path, runtime_id: str, peer_id: str, turns: int = 2,
) -> list[dict[str, Any]]:
    """Read explicitly addressed completed-turn excerpts, without waking the peer."""
    validate_turns(turns)
    _, sock = _open_target(work_dir, runtime_id, peer_id, "recent", turns=turns)
    with sock:
        try:
            reply = live.recv_frame(sock)
        except (OSError, EOFError, ValueError, live.LiveError):
            raise live.LiveError("Could not read recent peer history.") from None
    rounds = reply.get("rounds")
    if (reply.get("ok") is not True or not isinstance(rounds, list) or len(rounds) > turns
            or not all(isinstance(r, dict) for r in rounds)):
        raise live.LiveError("Could not read recent peer history.")
    return rounds


def accepts_peer(record: dict[str, Any], hello: dict[str, Any]) -> bool:
    """Recipient check on the authenticated socket, independent of sender resolution."""
    scope = hello.get("scope")
    peer_id, sender_id = hello.get("peer_id"), hello.get("sender_id")
    if (not _peer_capable(record) or not _valid_id(peer_id)
            or peer_id != record.get("runtime_id") or sender_id == peer_id
            or ("expected_name" in hello and hello["expected_name"] != record.get("name"))):
        return False
    if "action" in hello:
        return (scope == "user" and "deliver" not in hello
                and hello["action"] in ("state", "notify", "recent")
                and _ready_record(sender_id) is not None)
    # Legacy hello: both the worktree and the boolean request discriminator
    # are required. Never interpret a malformed/unknown action as a probe.
    if type(hello.get("deliver")) is not bool or not isinstance(scope, str) or not Path(scope).is_absolute():
        return False
    sender = _ready_record(sender_id, legacy=True)
    return (sender is not None and _in_scope(record["workspace"], scope)
            and _in_scope(sender["workspace"], scope))
