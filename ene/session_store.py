"""Append-only session history with branchable conversation and code revisions."""

from __future__ import annotations

import copy
import difflib
import hashlib
import json
import math
import os
import re
import stat
import time
import uuid
from dataclasses import dataclass
from pathlib import Path
from types import EllipsisType
from typing import Any

from filelock import FileLock

from ene.context import SUMMARY_MARKER
from ene.messages import Message
from ene.utils.io import is_slash_command
from ene.utils.presence import PEER_NOTICE_TEXTS
from ene.utils.persistence import (
    append_jsonl,
    atomic_write_json,
    read_jsonl,
    truncate_torn_jsonl_tail,
    write_immutable,
)


def _walk_tree_sizes(path: Path):
    """Yield the size of every regular file under *path* without following links."""
    stack = [path]
    while stack:
        current = stack.pop()
        try:
            with os.scandir(current) as entries:
                for entry in entries:
                    try:
                        if entry.is_dir(follow_symlinks=False):
                            stack.append(Path(entry.path))
                        else:
                            yield entry.stat(follow_symlinks=False).st_size
                    except OSError:
                        yield 0
        except OSError:
            continue


def _tree_exceeds_backup_budget(path: Path) -> tuple[bool, int]:
    """Whether *path* exceeds a tree backup limit, plus the bytes seen walking it."""
    files = total = 0
    for size in _walk_tree_sizes(path):
        files += 1
        total += size
        if files > MAX_BACKUP_TREE_FILES or total > MAX_BACKUP_TREE_BYTES:
            return True, total
    return False, total


def _message_id(wire: dict[str, Any]) -> str:
    raw = json.dumps(wire, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode("utf-8")
    return hashlib.sha256(raw).hexdigest()


def _object_id(kind: str, data: bytes) -> str:
    return hashlib.sha256(kind.encode("ascii") + b"\0" + data).hexdigest()


def _object_key(descriptor: dict[str, Any] | None) -> tuple[str, int] | None:
    """Identity of a stored object: content plus permissions, or ``None`` if absent."""
    if descriptor is None:
        return None
    if descriptor["kind"] == "skipped":
        return f"skipped:{descriptor['size']}", descriptor["mode"]
    return descriptor["id"], descriptor["mode"]


def _encode_revision(
    revision: dict[str, Any], parent: dict[str, Any] | None
) -> dict[str, Any]:
    """Compress a revision against its parent for storage.

    A session saves once per round, and a revision names every message in the
    conversation plus the whole session state (the system prompt included).
    Written out in full each time, that repetition dominates the history file
    and grows it quadratically in the number of rounds. Since a round almost
    always *appends* to its parent, only the tail of the message list and the
    state keys that actually changed are stored; :func:`_decode_revision`
    reconstructs the full record on load.
    """
    record = {key: value for key, value in revision.items() if key not in ("messageIds", "state")}
    message_ids = revision["messageIds"]
    state = revision["state"]

    parent_ids = parent["messageIds"] if parent is not None else []
    if parent is not None and message_ids[: len(parent_ids)] == parent_ids:
        record["baseCount"] = len(parent_ids)
        record["addedIds"] = message_ids[len(parent_ids):]
    else:
        record["messageIds"] = message_ids

    parent_state = parent["state"] if parent is not None else {}
    if parent is None:
        record["state"] = state
    else:
        changed = {
            key: value for key, value in state.items()
            if key not in parent_state or parent_state[key] != value
        }
        removed = [key for key in parent_state if key not in state]
        record["stateChanged"] = changed
        if removed:
            record["stateRemoved"] = removed
    return record


def _decode_revision(
    record: dict[str, Any], parent: dict[str, Any] | None
) -> dict[str, Any]:
    """Rebuild a full revision from its stored (possibly delta-encoded) form."""
    revision = {
        key: value for key, value in record.items()
        if key not in ("baseCount", "addedIds", "stateChanged", "stateRemoved")
    }
    if "messageIds" not in record:
        if parent is None:
            raise ValueError(f"Session revision {record['id']} has no parent to rebuild from")
        base_count = record["baseCount"]
        parent_ids = parent["messageIds"]
        if base_count > len(parent_ids):
            raise ValueError(f"Session revision {record['id']} references a truncated parent")
        revision["messageIds"] = parent_ids[:base_count] + record["addedIds"]
    if "state" not in record:
        if parent is None:
            raise ValueError(f"Session revision {record['id']} has no parent to rebuild from")
        state = dict(parent["state"])
        for key in record.get("stateRemoved", ()):
            state.pop(key, None)
        state.update(record["stateChanged"])
        revision["state"] = state
    return revision


# Rewind backups are intended for source files, not datasets or checkpoints.
MAX_BACKUP_FILE_SIZE = 10 * 1024 * 1024
# A deleted directory beyond either limit (a dependency tree, build output or
# virtualenv) is recorded as skipped rather than read, hashed and fsynced file
# by file, which could otherwise stall a single tool call for minutes.
MAX_BACKUP_TREE_FILES = 2000
MAX_BACKUP_TREE_BYTES = 64 * 1024 * 1024

# Above this many lines, line-by-line matching costs more than the stat is worth.
DIFF_LINE_LIMIT = 20000

_PEER_TEXT_LIMIT = 1200
# Each Web submission can end with its own paragraph of space-separated
# references. The input broker joins pending submissions with a blank line.
_UPLOAD_FOOTER = re.compile(r"Attached:(?: @?\.ene/uploads/\S+)+")


def _peer_reply_prefix(reply: Message) -> str:
    """Visible final text, retaining one extra character to detect truncation."""
    limit = _PEER_TEXT_LIMIT + 1
    if (not reply.is_assistant or reply.tool_calls or reply.display_content == ""
            or not isinstance(reply.content, str)):
        return ""
    state = reply.provider_state or {}
    for key in ("openai-responses", "openai-codex"):
        if key not in state:
            continue
        # Responses flattens commentary and final messages into reply.content.
        # Select only visible text parts, never reasoning, annotations or raw items.
        response = state[key]
        output = response.get("output") if isinstance(response, dict) else None
        if not isinstance(output, list):
            return ""
        phased = any(isinstance(item, dict) and item.get("phase") is not None for item in output)
        parts = []
        remaining = limit
        for item in output:
            if (not isinstance(item, dict) or item.get("type") != "message"
                    or item.get("role", "assistant") != "assistant"
                    or item.get("status", "completed") != "completed"
                    or (phased and item.get("phase") != "final_answer")
                    or not isinstance(item.get("content"), list)):
                continue
            for part in item["content"]:
                if not isinstance(part, dict):
                    continue
                if part.get("type") == "output_text":
                    text = part.get("text")
                elif part.get("type") == "refusal":
                    text = part.get("refusal")
                else:
                    continue
                if isinstance(text, str) and text:
                    parts.append(text[:remaining])
                    remaining -= len(parts[-1])
                    if not remaining:
                        return "".join(parts)
        return "".join(parts)
    return reply.content[:limit]


def _synthetic_skill_load(call_message: Message, result: Message | None) -> str | None:
    """Recognize the adjacent synthetic pair recorded by _record_skill_load."""
    calls = call_message.tool_calls
    if (not call_message.is_assistant or call_message.content is not None
            or call_message.created_at is not None or call_message.provider_state is not None
            or call_message.reasoning_content is not None or not calls or len(calls) != 1):
        return None
    call = calls[0]
    if (call.name != "load_skill" or not re.fullmatch(r"call_ene_skill_[0-9a-f]{32}", call.id)
            or result is None or not result.is_tool or result.tool_call_id != call.id):
        return None
    try:
        args = call.parse_arguments()
    except (ValueError, RecursionError):
        return None
    name = args.get("name")
    return name if len(args) == 1 and isinstance(name, str) and name else None


def _completed_round_stats(state: dict[str, Any]) -> dict[str, Any] | None:
    stats = state.get("last_round")
    if (
        isinstance(stats, dict) and type(stats.get("index")) is int
        and stats["index"] == state.get("round_id")
        and stats.get("outcome") == "completed" and not stats.get("cancelled")
        and ("ended_at" not in stats or stats["ended_at"] is not None)
    ):
        return stats
    return None


@dataclass(frozen=True)
class PathDelta:
    """Net effect on one path of moving between two code revisions."""

    path: str
    before: dict[str, Any] | None
    after: dict[str, Any] | None

    @property
    def op(self) -> str:
        if self.before is None:
            return "create"
        if self.after is None:
            return "delete"
        return "modify"


class SessionStore:
    """Materialize one session from an append-only revision DAG."""

    def __init__(self, sessions_dir: Path, session_id: str):
        if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]*", session_id):
            raise ValueError(f"Invalid session ID: {session_id!r}")
        self.session_id = session_id
        self.path = sessions_dir / session_id
        self.history_path = self.path / "history.jsonl"
        self.meta_path = self.path / "meta.json"
        self.objects_path = self.path / "objects"
        self.lock = FileLock(str(self.path / ".lock"))
        self.messages: dict[str, Message] = {}
        self.revisions: dict[str, dict[str, Any]] = {}
        self.code_revisions: dict[str, dict[str, Any]] = {}
        self.revision_order: list[str] = []
        self.head_id: str | None = None
        self.session_name = ""
        self._text_stats: dict[tuple[tuple[str, int] | None, ...], tuple[int, int]] = {}
        # id(message) -> (message, content hash). A message that has entered the
        # history is never mutated in place — rewrites (compaction, eviction)
        # build new objects — so hashing one twice is pure waste. Without this a
        # save, which names every message in the conversation, rehashes the whole
        # transcript once per round. The message object is kept in the entry so a
        # recycled id() cannot return another message's hash.
        self._message_ids: dict[int, tuple[Message, str]] = {}
        # (size, mtime_ns) of history.jsonl as of the last read or write.
        self._history_stat: tuple[int, int] | None = None
        self._load()

    def _message_id(self, message: Message) -> str:
        entry = self._message_ids.get(id(message))
        if entry is not None and entry[0] is message:
            return entry[1]
        digest = _message_id(message.to_wire())
        self._message_ids[id(message)] = (message, digest)
        return digest

    def _stat_history(self) -> tuple[int, int] | None:
        try:
            info = self.history_path.stat()
        except OSError:
            return None
        return info.st_size, info.st_mtime_ns

    def _sync(self) -> None:
        """Reload the history only when it changed outside this store.

        Every write records the resulting stat, so the common case — one live
        agent saving each round — skips a full re-parse whose cost would grow
        with the length of the session.
        """
        if self._stat_history() != self._history_stat:
            self._load_fresh()

    def _load(self) -> None:
        self._history_stat = self._stat_history()
        has_session_metadata = False
        for record in read_jsonl(self.history_path):
            kind = record.get("type")
            if kind == "message":
                message = Message.from_wire(record["message"])
                self.messages[record["id"]] = message
                # The record id already is this message's content hash; seeding
                # it spares the first save after a resume from rehashing (and
                # re-serializing every image of) the whole transcript.
                self._message_ids[id(message)] = (message, record["id"])
            elif kind == "code_revision":
                self.code_revisions[record["id"]] = record
            elif kind == "revision":
                parent_id = record["parentId"]
                parent = self.revisions.get(parent_id) if parent_id else None
                if parent_id is not None and parent is None:
                    raise ValueError(f"Session revision references unknown parent: {parent_id}")
                revision = _decode_revision(record, parent)
                self.revisions[revision["id"]] = revision
                self.revision_order.append(revision["id"])
            elif kind == "head":
                target = record["revisionId"]
                if target not in self.revisions:
                    raise ValueError(f"Session head references unknown revision: {target}")
                self.head_id = target
            elif kind == "session_metadata":
                session_name = record.get("sessionName")
                if not isinstance(session_name, str):
                    raise ValueError("Session metadata has an invalid name")
                self.session_name = session_name
                has_session_metadata = True
            else:
                raise ValueError(f"Unknown session history record type: {kind!r}")
        if not has_session_metadata and self.head_id is not None:
            self.session_name = self.revisions[self.head_id]["state"].get("session_name", "")

    @property
    def exists(self) -> bool:
        return self.head_id is not None

    def store_bytes(self, data: bytes, *, mode: int = 0o644) -> dict[str, Any]:
        if len(data) > MAX_BACKUP_FILE_SIZE:
            return {"kind": "skipped", "size": len(data), "mode": mode}
        return self._store_object("file", data, mode)

    def store_path(self, path: Path) -> dict[str, Any]:
        """Store a file tree as immutable content-addressed objects."""
        if not path.is_symlink() and path.is_dir():
            exceeded, size = _tree_exceeds_backup_budget(path)
            if exceeded:
                return {
                    "kind": "skipped",
                    "size": size,
                    "mode": stat.S_IMODE(path.lstat().st_mode),
                    "tree": True,
                }
        return self._store_path(path)

    def _store_path(self, path: Path) -> dict[str, Any]:
        info = path.lstat()
        mode = stat.S_IMODE(info.st_mode)
        if path.is_symlink():
            return self._store_object("symlink", os.readlink(path).encode("utf-8"), mode)
        if path.is_file():
            if info.st_size > MAX_BACKUP_FILE_SIZE:
                return {"kind": "skipped", "size": info.st_size, "mode": mode}
            with path.open("rb") as f:
                data = f.read(MAX_BACKUP_FILE_SIZE + 1)
            return self.store_bytes(data, mode=mode)
        if path.is_dir():
            entries = [
                {"name": child.name, "object": self._store_path(child)}
                for child in sorted(path.iterdir(), key=lambda child: child.name)
            ]
            manifest = json.dumps(entries, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
            return self._store_object("tree", manifest, mode)
        raise ValueError(f"Cannot store special file: {path}")

    def skipped_paths(self, descriptor: dict[str, Any] | None, path: str) -> list[str]:
        """Paths whose file contents were omitted from a backup."""
        if descriptor is None:
            return []
        if descriptor["kind"] == "skipped":
            return [path]
        if descriptor["kind"] != "tree":
            return []
        return [
            skipped
            for entry in json.loads(self._read_object(descriptor))
            for skipped in self.skipped_paths(entry["object"], str(Path(path) / entry["name"]))
        ]

    def restore_object(self, descriptor: dict[str, Any], path: Path) -> None:
        """Restore and verify one content-addressed object tree."""
        skipped = self.skipped_paths(descriptor, str(path))
        if skipped:
            raise ValueError(f"Cannot restore files not backed up for rewind: {', '.join(skipped[:5])}")
        kind = descriptor["kind"]
        data = self._read_object(descriptor)
        mode = descriptor["mode"]
        if kind == "file":
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(data)
            path.chmod(mode)
        elif kind == "symlink":
            path.parent.mkdir(parents=True, exist_ok=True)
            path.symlink_to(data.decode("utf-8"))
        elif kind == "tree":
            path.mkdir(parents=True)
            entries = json.loads(data)
            for entry in entries:
                name = entry["name"]
                if not isinstance(name, str) or Path(name).name != name or name in (".", ".."):
                    raise ValueError(f"Invalid name in session tree object: {name!r}")
                self.restore_object(entry["object"], path / name)
            path.chmod(mode)
        else:
            raise ValueError(f"Unknown object kind: {kind!r}")

    def _store_object(self, kind: str, data: bytes, mode: int) -> dict[str, Any]:
        object_id = _object_id(kind, data)
        write_immutable(self._object_path(object_id), data)
        return {"id": object_id, "kind": kind, "mode": mode}

    def _read_object(self, descriptor: dict[str, Any]) -> bytes:
        object_id = descriptor["id"]
        kind = descriptor["kind"]
        data = self._object_path(object_id).read_bytes()
        if _object_id(kind, data) != object_id:
            raise ValueError(f"Corrupted session object: {object_id}")
        return data

    def read_text(self, descriptor: dict[str, Any] | None) -> str | None:
        """Return a stored file's text, or ``None`` for a missing or binary object.

        Line endings are normalized: tools write files in text mode, so the same
        content is stored with CRLF when captured from disk and LF when captured
        from a tool argument. Restoring uses the raw bytes and is unaffected.
        """
        if descriptor is None or descriptor["kind"] != "file":
            return None
        try:
            return self._read_object(descriptor).decode("utf-8").replace("\r\n", "\n")
        except UnicodeDecodeError:
            return None

    def hash_path(self, path: Path) -> str | None:
        """Content-addressed ID of *path* as it is on disk, without storing it.

        Returns ``None`` for a missing path or one that cannot be stored, so
        callers comparing against a recorded descriptor treat it as a mismatch.
        """
        if not path.exists() and not path.is_symlink():
            return None
        if path.is_symlink():
            return _object_id("symlink", os.readlink(path).encode("utf-8"))
        if path.is_file():
            return _object_id("file", path.read_bytes())
        if path.is_dir():
            entries = []
            for child in sorted(path.iterdir(), key=lambda child: child.name):
                child_id = self.hash_path(child)
                if child_id is None:
                    return None
                info = child.lstat()
                kind = (
                    "symlink" if child.is_symlink()
                    else "tree" if child.is_dir()
                    else "file"
                )
                entries.append({
                    "name": child.name,
                    "object": {"id": child_id, "kind": kind, "mode": stat.S_IMODE(info.st_mode)},
                })
            manifest = json.dumps(entries, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
            return _object_id("tree", manifest)
        return None

    def _object_path(self, object_id: str) -> Path:
        if not re.fullmatch(r"[0-9a-f]{64}", object_id):
            raise ValueError(f"Invalid session object ID: {object_id!r}")
        return self.objects_path / object_id[:2] / object_id[2:]

    def _summary_from_head(self) -> dict[str, Any]:
        if self.head_id is None:
            raise ValueError("Session has no head revision")
        revision = self.revisions[self.head_id]
        state = revision["state"]
        history_stat = self._stat_history()
        last_user_message = ""
        for message_id in reversed(revision["messageIds"]):
            message = self.messages.get(message_id)
            if message is not None and message.is_user_input:
                last_user_message = message.display.replace("\n", " ").strip()
                break
        return {
            "version": 1,
            "session_id": self.session_id,
            "session_name": self.session_name,
            "updated_at": history_stat[1] / 1_000_000_000 if history_stat else revision["createdAt"],
            "history_size": history_stat[0] if history_stat else 0,
            "history_mtime_ns": history_stat[1] if history_stat else 0,
            "head_revision_id": self.head_id,
            "round_id": state.get("round_id", 0),
            "message_count": len(revision["messageIds"]),
            "last_user_message": last_user_message,
        }

    def _write_summary(self) -> dict[str, Any]:
        summary = self._summary_from_head()
        atomic_write_json(self.meta_path, summary)
        return summary

    @staticmethod
    def _read_summary_file(
        meta_path: Path, session_id: str, history_stat: tuple[int, int] | None
    ) -> dict[str, Any] | None:
        try:
            summary = json.loads(meta_path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError, UnicodeDecodeError):
            return None
        if (
            not isinstance(summary, dict)
            or summary.get("version") != 1
            or summary.get("session_id") != session_id
            or history_stat is None
            or summary.get("history_size") != history_stat[0]
            or summary.get("history_mtime_ns") != history_stat[1]
            or not isinstance(summary.get("head_revision_id"), str)
            or not isinstance(summary.get("last_user_message"), str)
        ):
            return None
        return summary

    @classmethod
    def load_summary(cls, sessions_dir: Path, session_id: str) -> dict[str, Any]:
        """Read picker metadata without parsing history, rebuilding old caches lazily."""
        if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]*", session_id):
            raise ValueError(f"Invalid session ID: {session_id!r}")
        path = sessions_dir / session_id
        history_path = path / "history.jsonl"
        try:
            info = history_path.stat()
            history_stat = (info.st_size, info.st_mtime_ns)
        except OSError:
            history_stat = None
        summary = cls._read_summary_file(path / "meta.json", session_id, history_stat)
        if summary is not None:
            return summary
        return cls(sessions_dir, session_id).summary()

    def summary(self) -> dict[str, Any]:
        """Return picker metadata, rebuilding its sidecar when necessary."""
        summary = self._read_summary_file(
            self.meta_path, self.session_id, self._stat_history()
        )
        if summary is not None and summary.get("head_revision_id") == self.head_id:
            return summary
        if self.head_id is None:
            raise ValueError("Session has no head revision")
        with self.lock:
            self._sync()
            return self._write_summary()

    def rename(self, session_name: str) -> None:
        """Persist a session-level name without adding a conversation revision."""
        with self.lock:
            self._sync()
            if self.head_id is None:
                raise ValueError("Session has no head revision")
            truncate_torn_jsonl_tail(self.history_path)
            append_jsonl(self.history_path, [{
                "type": "session_metadata",
                "sessionName": session_name,
                "createdAt": time.time(),
            }])
            self._history_stat = self._stat_history()
            self.session_name = session_name
            self._write_summary()

    def materialize(self, revision_id: str | None = None) -> dict[str, Any]:
        revision_id = revision_id or self.head_id
        if revision_id is None or revision_id not in self.revisions:
            raise ValueError(f"Unknown session revision: {revision_id}")
        revision = self.revisions[revision_id]
        data = dict(revision["state"])
        try:
            data["messages"] = [self.messages[mid] for mid in revision["messageIds"]]
        except KeyError as e:
            raise ValueError(f"Session revision references unknown message: {e.args[0]}") from None
        data["revision_id"] = revision_id
        data["code_revision_id"] = revision.get("codeRevisionId")
        data["round_history"] = self.round_history(revision_id)
        return data

    def round_history(self, revision_id: str | None = None) -> list[dict[str, Any]]:
        """Round statistics leading to *revision_id*, oldest first.

        Each revision stores only its latest round (``last_round``); walking
        the ancestors rebuilds the list for exactly this branch. A forked
        session starts from the rounds carried in ``round_history_base``.
        """
        revision_id = revision_id or self.head_id
        if revision_id is None or revision_id not in self.revisions:
            return []
        state = self.revisions[revision_id]["state"]
        base = state.get("round_history_base")
        rounds = [item for item in base if isinstance(item, dict)] if isinstance(base, list) else []
        seen = {item.get("id") for item in rounds}
        collected: list[dict[str, Any]] = []
        for ancestor in self.revision_ancestors(revision_id):
            last = self.revisions[ancestor]["state"].get("last_round")
            if isinstance(last, dict) and last.get("id") not in seen:
                seen.add(last.get("id"))
                collected.append(last)
        return rounds + collected[::-1]

    def commit(
        self,
        data: dict[str, Any],
        *,
        parent_id: str | None,
        code_parent_id: str | None,
        changes: list[dict[str, Any]],
        reason: str,
        session_name: str | None = None,
    ) -> tuple[str, str | None, bool]:
        """Append a conversation revision and optional code revision."""
        messages = data["messages"]
        # Callers pass their live state (token totals, the system prompt, …),
        # which keeps mutating after this returns; a revision must record
        # what was true when it was written.
        state = copy.deepcopy(
            {key: value for key, value in data.items() if key != "messages"}
        )
        message_ids = [self._message_id(message) for message in messages]

        self.path.mkdir(parents=True, exist_ok=True)
        with self.lock:
            self._sync()
            if self.head_id is None and session_name is not None:
                self.session_name = session_name
            truncate_torn_jsonl_tail(self.history_path)
            records: list[dict[str, Any]] = []
            # New records enter the in-memory indexes only after the append
            # succeeds: a failed write that leaves the file size unchanged would
            # otherwise let the next commit reference messages never stored.
            new_messages: dict[str, Message] = {}
            for mid, message in zip(message_ids, messages):
                if mid not in self.messages and mid not in new_messages:
                    record = {"type": "message", "id": mid, "message": message.to_wire()}
                    records.append(record)
                    new_messages[mid] = message

            code_revision_id = code_parent_id
            code_record = None
            if changes:
                code_revision_id = uuid.uuid4().hex
                code_record = {
                    "type": "code_revision",
                    "id": code_revision_id,
                    "parentId": code_parent_id,
                    "changes": changes,
                    "createdAt": time.time(),
                }
                records.append(code_record)

            if parent_id is not None:
                current = self.revisions[parent_id]
                unchanged = (
                    current["messageIds"] == message_ids
                    and current["state"] == state
                    and current.get("codeRevisionId") == code_revision_id
                )
                if unchanged:
                    if parent_id != self.head_id:
                        # Moving back to an existing revision (a conversation
                        # rewind) must be durable, or reloading restores the
                        # dropped rounds.
                        append_jsonl(self.history_path, [{
                            "type": "head",
                            "revisionId": parent_id,
                            "previousId": self.head_id,
                            "reason": reason,
                            "createdAt": time.time(),
                        }])
                        self._history_stat = self._stat_history()
                        self.head_id = parent_id
                        try:
                            self._write_summary()
                        except OSError:
                            pass  # Derived metadata can be rebuilt from the durable history.
                    return parent_id, code_revision_id, False

            revision_id = uuid.uuid4().hex
            revision = {
                "type": "revision",
                "id": revision_id,
                "parentId": parent_id,
                "codeRevisionId": code_revision_id,
                "messageIds": message_ids,
                "state": state,
                "reason": reason,
                "createdAt": time.time(),
            }
            head = {
                "type": "head",
                "revisionId": revision_id,
                "previousId": self.head_id,
                "reason": reason,
                "createdAt": time.time(),
            }
            parent = self.revisions.get(parent_id) if parent_id else None
            records.extend((_encode_revision(revision, parent), head))
            append_jsonl(self.history_path, records)
            self._history_stat = self._stat_history()
            self.messages.update(new_messages)
            if code_record is not None:
                self.code_revisions[code_revision_id] = code_record
            self.revisions[revision_id] = revision
            self.revision_order.append(revision_id)
            self.head_id = revision_id
            try:
                self._write_summary()
            except OSError:
                pass  # Derived metadata can be rebuilt from the durable history.
            return revision_id, code_revision_id, True

    def checkout(self, revision_id: str, *, reason: str = "rewind") -> dict[str, Any]:
        """Move the durable head to an existing revision without deleting descendants."""
        self.path.mkdir(parents=True, exist_ok=True)
        with self.lock:
            self._sync()
            truncate_torn_jsonl_tail(self.history_path)
            if revision_id not in self.revisions:
                raise ValueError(f"Unknown session revision: {revision_id}")
            head = {
                "type": "head",
                "revisionId": revision_id,
                "previousId": self.head_id,
                "reason": reason,
                "createdAt": time.time(),
            }
            append_jsonl(self.history_path, [head])
            self._history_stat = self._stat_history()
            self.head_id = revision_id
            try:
                self._write_summary()
            except OSError:
                pass  # Derived metadata can be rebuilt from the durable history.
            return self.materialize(revision_id)

    def code_walk(self, from_id: str | None, to_id: str | None) -> list[tuple[dict[str, Any], bool]]:
        """Ordered ``(change record, forward)`` steps moving code from *from_id* to *to_id*.

        The walk first undoes the current branch down to the lowest common
        ancestor, then replays the target branch forward. Applying and previewing
        a checkout both consume this sequence, so they cannot disagree.
        """
        if from_id == to_id:
            return []

        current_chain = self._code_ancestors(from_id)
        target_chain = self._code_ancestors(to_id)
        target_set = set(target_chain)
        lca = next((revision for revision in current_chain if revision in target_set), None)

        steps: list[tuple[dict[str, Any], bool]] = []
        cursor = from_id
        while cursor != lca:
            revision = self.code_revisions[cursor]
            steps.extend((raw, False) for raw in reversed(revision["changes"]))
            cursor = revision["parentId"]

        forward_ids: list[str] = []
        cursor = to_id
        while cursor != lca:
            forward_ids.append(cursor)
            cursor = self.code_revisions[cursor]["parentId"]
        for revision_id in reversed(forward_ids):
            steps.extend((raw, True) for raw in self.code_revisions[revision_id]["changes"])
        return steps

    def _code_ancestors(self, revision_id: str | None) -> list[str | None]:
        chain: list[str | None] = []
        while True:
            chain.append(revision_id)
            if revision_id is None:
                return chain
            revision_id = self.code_revisions[revision_id]["parentId"]

    def code_delta(self, from_id: str | None, to_id: str | None) -> list[PathDelta]:
        """Net per-path effect of moving code from *from_id* to *to_id*.

        Paths that a walk touches but ends up leaving byte-identical are dropped,
        so an empty result means the move really would not touch the filesystem.
        """
        source: dict[str, dict[str, Any] | None] = {}
        target: dict[str, dict[str, Any] | None] = {}
        for record, forward in self.code_walk(from_id, to_id):
            path = record["path"]
            before, after = record["before"], record["after"]
            step_source, step_target = (before, after) if forward else (after, before)
            source.setdefault(path, step_source)
            target[path] = step_target
        return [
            PathDelta(path, source[path], target[path])
            for path in sorted(target)
            if _object_key(source[path]) != _object_key(target[path])
        ]

    def revision_changes(self, revision_id: str) -> list[PathDelta]:
        """Net file changes a revision introduced relative to its parent revision."""
        revision = self.revisions[revision_id]
        parent_id = revision["parentId"]
        parent_code = self.revisions[parent_id].get("codeRevisionId") if parent_id else None
        return self.code_delta(parent_code, revision.get("codeRevisionId"))

    def delta_stats(self, deltas: list[PathDelta]) -> tuple[int, int, int]:
        """Return ``(files, lines added, lines removed)`` for *deltas*."""
        added = removed = 0
        for delta in deltas:
            delta_added, delta_removed = self.text_stats(delta.before, delta.after)
            added += delta_added
            removed += delta_removed
        return len(deltas), added, removed

    def text_stats(
        self, before: dict[str, Any] | None, after: dict[str, Any] | None
    ) -> tuple[int, int]:
        """Return ``(added, removed)`` line counts between two stored objects.

        Binary files and directory trees have no line diff and count as zero.
        """
        key = (_object_key(before), _object_key(after))
        cached = self._text_stats.get(key)
        if cached is not None:
            return cached
        old_lines = (self.read_text(before) or "").splitlines()
        new_lines = (self.read_text(after) or "").splitlines()
        if max(len(old_lines), len(new_lines)) > DIFF_LINE_LIMIT:
            # Line-by-line matching is quadratic; fall back to net size for huge files.
            stats = (
                max(0, len(new_lines) - len(old_lines)),
                max(0, len(old_lines) - len(new_lines)),
            )
        else:
            added = removed = 0
            matcher = difflib.SequenceMatcher(None, old_lines, new_lines, autojunk=False)
            for tag, i1, i2, j1, j2 in matcher.get_opcodes():
                if tag in ("replace", "delete"):
                    removed += i2 - i1
                if tag in ("replace", "insert"):
                    added += j2 - j1
            stats = (added, removed)
        self._text_stats[key] = stats
        return stats

    def revision_prompt(self, revision_id: str) -> str:
        """Message that opened a revision's round, collapsed to a single line."""
        message = self._round_opener(revision_id)
        return " ".join(message.display.split()) if message is not None else ""

    def _round_opener(self, revision_id: str, before_id: str | None = None) -> Message | None:
        """The user input or delivered notification that opened a revision's round.

        With *before_id* (the state before the round), this is the first such
        message the round added, so input steered in mid-round does not count;
        without it, the revision's last one.
        """
        message_ids = self.revisions[revision_id]["messageIds"]
        if before_id is not None:
            earlier = set(self.revisions[before_id]["messageIds"])
            added = [
                message for message_id in message_ids
                if message_id not in earlier
                and (message := self.messages.get(message_id)) is not None
                and message.is_user
            ]
            opener = next((
                message for message in added
                if (message.is_user_input or message.is_inbox)
                and message.text not in PEER_NOTICE_TEXTS
                and not message.text.startswith(SUMMARY_MARKER)
            ), None)
            # A /continue round adds no input. Only a compaction that folded
            # the opener into its summary falls back to the latest input.
            if opener is not None or not any(
                message.text.startswith(SUMMARY_MARKER) for message in added
            ):
                return opener
        for message_id in reversed(message_ids):
            message = self.messages.get(message_id)
            if message is not None and (message.is_user_input or message.is_inbox):
                return message
        return None

    @staticmethod
    def _new_tail_start(revision: dict[str, Any], parent: dict[str, Any] | None) -> int:
        """Start of the suffix after the parent's messages, even after compaction."""
        if parent is None:
            return 0
        ids = revision["messageIds"]
        before = parent["messageIds"]
        if ids[:len(before)] == before:
            return len(before)
        # Rewrites may retain only part of the old context. Never pick an
        # opener or reply from before the last surviving inherited message.
        inherited = set(before)
        return next((i + 1 for i in reversed(range(len(ids))) if ids[i] in inherited), 0)

    def _peer_turn(
        self, revision: dict[str, Any], revisions: dict[str, dict[str, Any]], messages: dict[str, Message],
    ) -> dict[str, Any] | None:
        stats = _completed_round_stats(revision["state"])
        if revision["reason"] != "round" or stats is None or stats.get("kind") != "user":
            return None
        parent = revisions.get(revision["parentId"])
        if parent and parent["state"].get("last_round") == stats:
            return None  # snapshot carrying an earlier round's outcome
        ids = revision["messageIds"]
        start = self._new_tail_start(revision, parent)
        if start == len(ids):
            return None
        reply = messages[ids[-1]]
        prefix = _peer_reply_prefix(reply)
        assistant = prefix[:_PEER_TEXT_LIMIT]
        if not assistant.strip():
            return None

        # The opener may already be gone at round end. Read its actual message
        # from the first same-round checkpoint, never from a summary/stats preview.
        first = revision
        while (
            parent and parent["reason"] not in ("round", "initial")
            and parent["state"].get("round_id") == stats["index"]
        ):
            first, parent = parent, revisions.get(parent["parentId"])
        previous_index = parent["state"].get("round_id") if parent else 0
        if isinstance(previous_index, int) and stats["index"] > previous_index + 1:
            # A missed save can batch multiple turns in this suffix. Don't pair
            # an earlier uncommitted prompt with the one recorded final reply.
            return None
        if first is not revision:
            ids = first["messageIds"]
            start = self._new_tail_start(first, parent)
        tail = (messages[ids[i]] for i in range(start, len(ids)))
        skill = None
        for msg in tail:
            if msg.is_system or msg.display_content == "":
                continue
            if msg.is_assistant:
                skill = _synthetic_skill_load(msg, next(tail, None))
                if skill is not None:
                    continue
            if not msg.is_user_input:
                return None  # inbox, or an orphan step before any genuine opener
            if isinstance(msg.content, str) and (
                msg.content in PEER_NOTICE_TEXTS or msg.content.startswith(SUMMARY_MARKER)
            ):
                continue
            # Multipart text can be an image caption or file payload. Only an
            # explicit display form is safe there. For skills the display form
            # is also the typed invocation, not the expanded model prompt.
            if msg.display_content is None and not isinstance(msg.content, str):
                return None
            user = msg.display
            # /skills may load one or more skills before an ordinary prompt.
            # Only a slash invocation must match the last synthetic load.
            if skill is not None and is_slash_command(user) and user.split(maxsplit=1)[0][1:].lower() != skill:
                return None
            # A footer can be followed by another queued message. Remove only
            # complete attachment paragraphs, before computing the visible length.
            if "Attached:" in user[:_PEER_TEXT_LIMIT + len("\n\nAttached:")]:
                user = "\n\n".join(p for p in user.split("\n\n") if not _UPLOAD_FOOTER.fullmatch(p))
            excerpt = user[:_PEER_TEXT_LIMIT]
            if not excerpt.strip():
                return None
            return {
                "user": excerpt,
                "assistant": assistant,
                "created_at": reply.created_at if reply.created_at is not None else revision["createdAt"],
                "user_truncated": len(user) > _PEER_TEXT_LIMIT,
                "assistant_truncated": len(prefix) > _PEER_TEXT_LIMIT,
            }
        return None

    def recent_peer_turns(
        self, turns: int = 2, *, revision_id: str | None | EllipsisType = ...,
    ) -> list[dict[str, Any]]:
        """Last 1–5 verified user rounds, oldest first. Omit revision_id for disk HEAD.

        An explicit None means no active revision. Pre-stats rounds lack proof
        of completion and aren't shared.
        """
        if type(turns) is not int or not 1 <= turns <= 5:
            raise ValueError("turns must be an integer from 1 to 5")
        if revision_id is None:
            return []
        with self.lock.acquire(timeout=0.25):
            # Capture append-only indexes together. Neither the ancestry walk
            # nor parsing a stale disk view should hold up a writer.
            revisions, messages = self.revisions, self.messages
            rid = self.head_id if revision_id is ... else revision_id
            stale = (revision_id is ... or rid not in revisions) and self._stat_history() != self._history_stat
        if stale:
            disk = SessionStore(self.path.parent, self.session_id)
            revisions, messages = disk.revisions, disk.messages
            rid = disk.head_id if revision_id is ... else revision_id
        if rid is not None and rid not in revisions:
            raise ValueError(f"Unknown session revision: {rid}")
        rows = []
        while rid is not None and len(rows) < turns:
            revision = revisions[rid]
            row = self._peer_turn(revision, revisions, messages)
            if row is not None:
                rows.append(row)
            rid = revision["parentId"]
        return rows[::-1]

    def _completed_reply_targets(self) -> dict[float, tuple[str, str]]:
        """Verified final replies on the committed branch, newest round first.

        Caller holds the writer lock. Unlike the interactive reply lookup,
        these timestamps are exact selectors, not approximate display times.
        Require a successful outcome when recorded. In pre-stats histories,
        a new, timestamped final text in a 'round' revision is the best witness.
        """
        targets: dict[float, tuple[str, str]] = {}
        ambiguous: set[float] = set()
        if self.head_id is None:
            return targets
        for rid in self.revision_ancestors(self.head_id):
            revision = self.revisions[rid]
            if revision["reason"] != "round" or not revision["messageIds"]:
                continue
            state = revision["state"]
            stats = _completed_round_stats(state)
            index = state.get("round_id")
            if "last_round" in state and stats is None:
                continue
            mid = revision["messageIds"][-1]
            reply = self.messages[mid]
            ts = reply.created_at
            if (
                not reply.is_assistant or reply.tool_calls or not reply.text.strip()
                or type(ts) not in (int, float) or not 0 < ts < math.inf
            ):
                continue
            # /continue reuses the round number. The new message, not a change
            # of round number, distinguishes its answer from an inherited tail.
            parent = self.revisions.get(revision["parentId"])
            if parent and mid in parent["messageIds"]:
                continue
            if ts in targets:
                ambiguous.add(ts)
            prompt = stats.get("prompt") if stats else self.revision_prompt(rid)
            preview = " ".join((prompt or reply.text).split())[:100]
            targets[float(ts)] = (rid, f"Round {index}: {preview}")
        for ts in ambiguous:
            targets.pop(ts)
        return targets

    def fork_choices(self) -> list[dict[str, float | str]]:
        """External picker data, in reverse branch order (not wall-clock order)."""
        with self.lock:
            return [
                {"created_at": ts, "label": label}
                for ts, (_, label) in self._completed_reply_targets().items()
            ]

    def fork_snapshot(self, created_at: float) -> dict[str, Any]:
        """Resolve and materialize against one committed head, not live context."""
        if type(created_at) not in (int, float) or not 0 < created_at < math.inf:
            raise ValueError("Expected a positive, finite reply timestamp")
        with self.lock:
            target = self._completed_reply_targets().get(created_at)
            if target is None:
                raise ValueError("That reply is not a completed round on this branch")
            return self.materialize(target[0])

    def reply_round(self, created_at: float, revision_id: str | None = None) -> str | None:
        """Round revision on *revision_id*'s branch that ended with the reply created at *created_at*.

        Replies are identified by their creation time, which clients receive
        with every ``assistant_message`` event. The answer is the ``round``
        revision closing the round where the reply first appears; None when
        the reply is not on the branch or predates this session's rounds
        (history a fork inherited).
        """
        revision_id = revision_id or self.head_id
        if revision_id is None or revision_id not in self.revisions:
            return None
        matches = {
            message_id
            for message_id, message in self.messages.items()
            if message.is_assistant
            and message.created_at is not None
            and abs(message.created_at - created_at) < 0.001
        }
        if not matches:
            return None
        chain = self.revision_ancestors(revision_id)[::-1]
        first = next(
            (index for index, revision_id in enumerate(chain)
             if matches.intersection(self.revisions[revision_id]["messageIds"])),
            None,
        )
        if first is None or self.revisions[chain[first]]["reason"] == "initial":
            return None
        round_id = self.revisions[chain[first]]["state"].get("round_id", 0)
        for revision_id in chain[first:]:
            revision = self.revisions[revision_id]
            if revision["state"].get("round_id", 0) != round_id:
                return None
            if revision["reason"] == "round":
                return revision_id
        return None

    def revision_ancestors(self, revision_id: str) -> list[str]:
        """Revision IDs from *revision_id* back to the root, newest first."""
        chain: list[str] = []
        cursor: str | None = revision_id
        while cursor is not None:
            chain.append(cursor)
            cursor = self.revisions[cursor]["parentId"]
        return chain

    def candidates(self) -> list[dict[str, Any]]:
        """Return user-prompt boundaries in chronological order, followed by the head.

        A round revision is the state *after* its user prompt was answered.  A
        useful rewind point is the earlier state just before that prompt, so the
        picker labels the boundary with the prompt and the files changed while
        answering it.  Intermediate same-round snapshots (for example before
        compaction) are skipped when finding that boundary.  Rounds that
        delivered inbox notifications have no user prompt and are not listed.
        """
        result = []
        for source_id in self.revision_order:
            source = self.revisions[source_id]
            if source["reason"] != "round":
                continue
            source_round = source["state"].get("round_id", 0)
            target_id = source["parentId"]
            while (
                target_id is not None
                and self.revisions[target_id]["state"].get("round_id", 0) >= source_round
            ):
                target_id = self.revisions[target_id]["parentId"]
            if target_id is None:
                continue
            opener = self._round_opener(source_id, target_id)
            if opener is None or not opener.is_user_input:
                continue

            target = self.revisions[target_id]
            deltas = self.code_delta(
                target.get("codeRevisionId"), source.get("codeRevisionId")
            )
            result.append({
                "id": target_id,
                "source_id": source_id,
                "round_id": target["state"].get("round_id", 0),
                "reason": target["reason"],
                "created_at": target["createdAt"],
                "messages": len(target["messageIds"]),
                "new_messages": len(source["messageIds"]) - len(target["messageIds"]),
                "prompt": " ".join(opener.display.split()),
                # The exact prompt, for the editor or a retry.
                "text": opener.display,
                "files": len(deltas),
                "code_revision_id": target.get("codeRevisionId"),
                "current": False,
            })

        if self.head_id is not None:
            head = self.revisions[self.head_id]
            result.append({
                "id": self.head_id,
                "source_id": None,
                "round_id": head["state"].get("round_id", 0),
                "reason": head["reason"],
                "created_at": head["createdAt"],
                "messages": len(head["messageIds"]),
                "new_messages": 0,
                "prompt": "",
                "text": "",
                "files": 0,
                "code_revision_id": head.get("codeRevisionId"),
                "current": True,
            })
        return result

    def _load_fresh(self) -> None:
        # Peer readers may still be walking the previous indexes outside the lock.
        self.messages = {}
        self.revisions = {}
        self.code_revisions.clear()
        self.revision_order.clear()
        self.head_id = None
        self.session_name = ""
        self._load()


def saved_session_summaries(work_dir: str | Path | None = None) -> list[dict[str, Any]]:
    """List saved conversations for a workspace, newest first.

    Reads ``<work_dir>/.ene/sessions`` directly instead of going through
    ``get_ene_dir``, which creates directories as a side effect — unacceptable
    when browsing an arbitrary path chosen in the Web UI. An unreadable session
    is reported with placeholder metadata rather than omitted, so a corrupt
    directory stays visible and selectable.
    """
    base = Path(work_dir) if work_dir else Path.cwd()
    sessions_dir = base / ".ene" / "sessions"
    try:
        paths = [
            path for path in sessions_dir.iterdir()
            if path.is_dir() and (path / "history.jsonl").exists()
        ]
    except OSError:
        return []
    summaries: list[dict[str, Any]] = []
    for path in paths:
        try:
            modified = (path / "history.jsonl").stat().st_mtime
        except OSError:
            modified = 0.0
        try:
            meta = SessionStore.load_summary(sessions_dir, path.name)
            summaries.append({
                "id": path.name,
                "name": meta.get("session_name", ""),
                "message_count": meta.get("message_count", 0),
                "round_id": meta.get("round_id", 0),
                "last_user_message": meta.get("last_user_message", ""),
                "updated_at": modified,
            })
        except Exception:
            summaries.append({
                "id": path.name,
                "name": "",
                "message_count": "?",
                "round_id": "?",
                "last_user_message": "unreadable",
                "updated_at": modified,
            })
    summaries.sort(key=lambda summary: summary["updated_at"], reverse=True)
    return summaries
