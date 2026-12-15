"""Global index of starred sessions so stopped conversations stay easy to resume."""

from __future__ import annotations

import json
import re
import time
from pathlib import Path
from typing import Any

from filelock import FileLock

from ene.config import conf
from ene.session_store import SessionStore
from ene.utils.persistence import atomic_write_json

STARRED_PATH = Path.home() / ".ene" / "starred.json"
PREVIEW_LIMIT = 160
_SESSION_ID_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.-]*")


class StarredError(RuntimeError):
    """Base error for starred-session operations."""


class StarredNotFoundError(StarredError):
    """No starred session matched the given identifier."""


class StarredAmbiguousError(StarredError):
    """Multiple starred sessions matched the given identifier."""


def _lock_for(path: Path) -> FileLock:
    path.parent.mkdir(parents=True, exist_ok=True)
    return FileLock(str(path.with_suffix(".lock")))


def canonical_workspace(workspace: str | Path) -> str:
    """Resolve *workspace* to the canonical path string used as part of the key."""
    text = str(workspace).strip()
    if not text:
        raise StarredError("Workspace path cannot be empty")
    return str(Path(text).expanduser().resolve())


def validate_conversation_id(conversation_id: str) -> str:
    cid = str(conversation_id).strip()
    if not cid or not _SESSION_ID_RE.fullmatch(cid):
        raise StarredError(f"Invalid conversation ID: {conversation_id!r}")
    return cid


def starred_key(workspace: str | Path, conversation_id: str) -> tuple[str, str]:
    return canonical_workspace(workspace), validate_conversation_id(conversation_id)


def starred_stat() -> tuple[int, int] | None:
    """Cheap change marker ``(size, mtime_ns)`` for ``STARRED_PATH``, or ``None``."""
    try:
        info = STARRED_PATH.stat()
    except OSError:
        return None
    return info.st_size, info.st_mtime_ns


def _sanitize_entry(raw: object) -> dict[str, Any] | None:
    if not isinstance(raw, dict):
        return None
    workspace = raw.get("workspace")
    conversation_id = raw.get("conversation_id")
    if not isinstance(workspace, str) or not workspace.strip():
        return None
    if not isinstance(conversation_id, str) or not _SESSION_ID_RE.fullmatch(conversation_id):
        return None
    starred_at = raw.get("starred_at")
    last_resumed_at = raw.get("last_resumed_at")
    return {
        "workspace": workspace,
        "conversation_id": conversation_id,
        "name": raw.get("name") if isinstance(raw.get("name"), str) else "",
        "model": raw.get("model") if isinstance(raw.get("model"), str) else "",
        "persona": raw.get("persona") if isinstance(raw.get("persona"), str) else "",
        "reasoning_effort": (
            raw.get("reasoning_effort")
            if isinstance(raw.get("reasoning_effort"), str)
            else ""
        ),
        "starred_at": (
            float(starred_at)
            if isinstance(starred_at, (int, float)) and not isinstance(starred_at, bool)
            else 0.0
        ),
        "last_resumed_at": (
            float(last_resumed_at)
            if isinstance(last_resumed_at, (int, float))
            and not isinstance(last_resumed_at, bool)
            else None
        ),
    }


def _read_raw(path: Path) -> list[dict[str, Any]]:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeError, json.JSONDecodeError):
        return []
    if not isinstance(data, dict):
        return []
    raw_items = data.get("items")
    if not isinstance(raw_items, list):
        return []
    seen: set[tuple[str, str]] = set()
    items: list[dict[str, Any]] = []
    for raw in raw_items:
        entry = _sanitize_entry(raw)
        if entry is None:
            continue
        key = (entry["workspace"], entry["conversation_id"])
        if key in seen:
            continue
        seen.add(key)
        items.append(entry)
    items.sort(key=lambda item: float(item.get("starred_at", 0.0)), reverse=True)
    return items


def _write_raw(path: Path, items: list[dict[str, Any]]) -> None:
    atomic_write_json(path, {"version": 1, "items": items})


def list_starred() -> list[dict[str, Any]]:
    """Return all starred session entries, newest starred first."""
    return _read_raw(STARRED_PATH)


def starred_keys() -> set[tuple[str, str]]:
    """Return the set of ``(workspace, conversation_id)`` keys currently starred."""
    return {(item["workspace"], item["conversation_id"]) for item in list_starred()}


def is_starred(workspace: str | Path, conversation_id: str) -> bool:
    try:
        key = starred_key(workspace, conversation_id)
    except StarredError:
        return False
    return key in starred_keys()


def star_session(
    *,
    workspace: str | Path,
    conversation_id: str,
    name: str = "",
    model: str = "",
    persona: str = "",
    reasoning_effort: str = "",
) -> tuple[dict[str, Any], bool]:
    """Star ``(workspace, conversation_id)``; return ``(entry, created)``."""
    ws, cid = starred_key(workspace, conversation_id)
    path = STARRED_PATH
    with _lock_for(path):
        items = _read_raw(path)
        for existing in items:
            if existing["workspace"] == ws and existing["conversation_id"] == cid:
                changed = False
                for field, value in (
                    ("name", name),
                    ("model", model),
                    ("persona", persona),
                    ("reasoning_effort", reasoning_effort),
                ):
                    if value and existing.get(field) != value:
                        existing[field] = value
                        changed = True
                if changed:
                    _write_raw(path, items)
                return dict(existing), False
        entry: dict[str, Any] = {
            "workspace": ws,
            "conversation_id": cid,
            "name": name.strip() if isinstance(name, str) else "",
            "model": model.strip() if isinstance(model, str) else "",
            "persona": persona.strip() if isinstance(persona, str) else "",
            "reasoning_effort": (
                reasoning_effort.strip() if isinstance(reasoning_effort, str) else ""
            ),
            "starred_at": time.time(),
            "last_resumed_at": None,
        }
        items.insert(0, entry)
        _write_raw(path, items)
        return dict(entry), True


def star_from_record(record: dict[str, Any]) -> tuple[dict[str, Any], bool]:
    """Star a live worker registry record, omitting temporary endpoint credentials."""
    workspace = str(record.get("workspace", "")).strip()
    conversation_id = str(record.get("conversation_id", "")).strip()
    if not workspace or not conversation_id:
        raise StarredError("Session has no persisted conversation to star yet")
    options = record.get("options") if isinstance(record.get("options"), dict) else {}
    # Temporary --base-url connections carry ephemeral credentials and model IDs
    # that should never be stored in the global index.
    temporary = options.get("base_url") is not None
    model = "" if temporary else str(record.get("model") or options.get("model") or "")
    persona = str(record.get("persona") or options.get("persona") or "")
    reasoning_effort = str(options.get("reasoning_effort") or "")
    return star_session(
        workspace=workspace,
        conversation_id=conversation_id,
        name=str(record.get("name", "")),
        model=model,
        persona=persona,
        reasoning_effort=reasoning_effort,
    )


def unstar_session(workspace: str | Path, conversation_id: str) -> bool:
    """Remove ``(workspace, conversation_id)`` from starred sessions."""
    ws, cid = starred_key(workspace, conversation_id)
    path = STARRED_PATH
    with _lock_for(path):
        items = _read_raw(path)
        kept = [
            item
            for item in items
            if not (item["workspace"] == ws and item["conversation_id"] == cid)
        ]
        if len(kept) == len(items):
            return False
        _write_raw(path, kept)
        return True


def sync_starred_metadata(
    workspace: str | Path,
    conversation_id: str,
    *,
    name: str | None = None,
    model: str | None = None,
    persona: str | None = None,
    reasoning_effort: str | None = None,
    resumed: bool = False,
) -> bool:
    """Update cached metadata for an already-starred session.

    No-op (without taking a lock when the file does not exist) for unstarred
    sessions.
    """
    path = STARRED_PATH
    if not path.exists():
        return False
    try:
        ws, cid = starred_key(workspace, conversation_id)
    except StarredError:
        return False
    with _lock_for(path):
        items = _read_raw(path)
        target = next(
            (
                item
                for item in items
                if item["workspace"] == ws and item["conversation_id"] == cid
            ),
            None,
        )
        if target is None:
            return False
        changed = False
        for field, value in (
            ("name", name),
            ("model", model),
            ("persona", persona),
            ("reasoning_effort", reasoning_effort),
        ):
            if value is not None and target.get(field) != value:
                target[field] = value
                changed = True
        if resumed:
            target["last_resumed_at"] = time.time()
            changed = True
        if changed:
            _write_raw(path, items)
        return changed


def _disk_status(workspace: str, conversation_id: str) -> dict[str, Any]:
    """Inspect a workspace's saved conversation without creating directories."""
    work_dir = Path(workspace)
    sessions_dir = work_dir / ".ene" / "sessions"
    history_path = sessions_dir / conversation_id / "history.jsonl"
    try:
        available = work_dir.is_dir() and history_path.is_file()
    except OSError:
        available = False
    if not available:
        return {
            "available": False,
            "disk_name": "",
            "preview": "",
            "message_count": 0,
            "round_id": 0,
            "updated_at": 0.0,
        }
    try:
        updated_at = history_path.stat().st_mtime
    except OSError:
        updated_at = 0.0
    try:
        meta = SessionStore.load_summary(sessions_dir, conversation_id)
    except Exception:
        return {
            "available": True,
            "disk_name": "",
            "preview": "",
            "message_count": 0,
            "round_id": 0,
            "updated_at": updated_at,
        }
    return {
        "available": True,
        "disk_name": str(meta.get("session_name", "")),
        "preview": str(meta.get("last_user_message", ""))[:PREVIEW_LIMIT],
        "message_count": meta.get("message_count", 0),
        "round_id": meta.get("round_id", 0),
        "updated_at": updated_at,
    }


def describe_starred(
    entries: list[dict[str, Any]] | None = None,
    *,
    live_records: list[dict[str, Any]] | None = None,
) -> list[dict[str, Any]]:
    """Enrich starred entries with disk availability, summary preview, and live state."""
    if entries is None:
        entries = list_starred()
    live_by_key: dict[tuple[str, str], dict[str, Any]] = {}
    for record in live_records or ():
        ws = record.get("workspace")
        cid = record.get("conversation_id")
        if isinstance(ws, str) and ws and isinstance(cid, str) and cid:
            live_by_key[(ws, cid)] = record

    result: list[dict[str, Any]] = []
    for entry in entries:
        ws = entry["workspace"]
        cid = entry["conversation_id"]
        live = live_by_key.get((ws, cid))
        disk = _disk_status(ws, cid)
        name = (
            (str(live.get("name", "")) if live else "")
            or disk["disk_name"]
            or entry.get("name", "")
        )
        model = (str(live.get("model", "")) if live else "") or entry.get("model", "")
        preview = (
            str(live.get("last_user_message", ""))[:PREVIEW_LIMIT]
            if live and live.get("last_user_message")
            else disk["preview"]
        )
        result.append({
            "workspace": ws,
            "conversation_id": cid,
            "name": name,
            "model": model,
            "persona": entry.get("persona", ""),
            "reasoning_effort": entry.get("reasoning_effort", ""),
            "starred_at": entry.get("starred_at", 0.0),
            "last_resumed_at": entry.get("last_resumed_at"),
            "updated_at": disk["updated_at"],
            "preview": preview,
            "message_count": disk["message_count"],
            "round_id": disk["round_id"],
            "available": disk["available"],
            "live": live is not None,
            "runtime_id": str(live.get("runtime_id", "")) if live else "",
        })
    return result


def resolve_starred(
    identifier: str,
    *,
    entries: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """Resolve *identifier* by exact name/ID or unique prefix among starred entries."""
    needle = identifier.strip()
    if not needle:
        raise StarredNotFoundError("Starred session not found: ''")
    items = describe_starred(entries) if entries is None else entries

    exact = [
        item
        for item in items
        if item.get("name") == needle or item.get("conversation_id") == needle
    ]
    if len(exact) == 1:
        return exact[0]
    if len(exact) > 1:
        choices = "\n".join(
            f"  {item.get('name') or item['conversation_id']}  "
            f"({item['conversation_id']} in {item['workspace']})"
            for item in exact
        )
        raise StarredAmbiguousError(
            f"Multiple starred sessions match '{needle}'. "
            f"Use the exact conversation ID:\n{choices}"
        )

    prefixes = [
        item
        for item in items
        if str(item.get("conversation_id", "")).startswith(needle)
        or (item.get("name") and str(item["name"]).startswith(needle))
    ]
    if len(prefixes) == 1:
        return prefixes[0]
    if not prefixes:
        raise StarredNotFoundError(f"Starred session not found: {needle}")
    choices = "\n".join(
        f"  {item.get('name') or item['conversation_id']}  "
        f"({item['conversation_id']} in {item['workspace']})"
        for item in prefixes
    )
    raise StarredAmbiguousError(
        f"Ambiguous starred session: {needle}\n"
        f"Use an exact name or conversation ID from these matches:\n{choices}"
    )


def build_resume_launch(
    entry: dict[str, Any],
    *,
    overrides: dict[str, Any] | None = None,
) -> tuple[str, str, dict[str, Any]]:
    """Build ``(name, workspace, options)`` to resume a starred session."""
    ws = canonical_workspace(entry["workspace"])
    cid = validate_conversation_id(entry["conversation_id"])
    disk = _disk_status(ws, cid)
    if not disk["available"]:
        raise StarredError(
            f"Cannot resume starred session '{entry.get('name') or cid}': "
            f"saved history not found at {Path(ws) / '.ene' / 'sessions' / cid}"
        )

    configured = conf.get("openai")
    configured_models = set(configured) if isinstance(configured, dict) else set()
    cached_model = str(entry.get("model", "")).strip()
    model = cached_model if cached_model in configured_models else ""

    options: dict[str, Any] = {
        "model": model,
        "persona": str(entry.get("persona", "")).strip(),
        "reasoning_effort": str(entry.get("reasoning_effort", "")).strip() or None,
        "stream": True,
        "verbose": False,
        "resume": cid,
    }
    if overrides:
        for key, value in overrides.items():
            if key == "resume":
                continue
            if value is not None and value != "":
                options[key] = value
            elif key in {"verbose", "stream"} and isinstance(value, bool):
                options[key] = value

    # Do not carry a stale cached model when launching with a temporary --base-url.
    if options.get("base_url") is not None and not (overrides or {}).get("model"):
        options["model"] = ""

    name = str(
        (overrides or {}).get("name")
        or disk["disk_name"]
        or entry.get("name", "")
    ).strip()
    options.pop("name", None)
    return name, ws, options
