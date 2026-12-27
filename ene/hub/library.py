"""Web hub adapter for local skill/persona discovery and ``ene lib`` operations.

All reads stay offline by default: local discovery reads bundled, project, and
personal directories while remote state is read from the existing Git cache
under ``~/.ene/library/``. Network Git operations run only when the user
explicitly refreshes the remote library or invokes a remote mutation.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

from ene import config as ene_config
from ene.library import (
    LibraryConflictError,
    LibraryError,
    batch_session,
    inspect_library_state,
    install_resource,
    list_local_resources,
    redact_repo_url,
    remove_local_resource,
    remove_resource,
    update_resource,
    upload_resource,
)
from ene.personas import discover_personas, valid_persona_name
from ene.skills import discover_skills, valid_skill_name

VALID_KINDS = ("skill", "persona")
MAX_BATCH_NAMES = 100


class HubLibraryError(Exception):
    """A library request that cannot be completed; ``status`` is the HTTP code."""

    def __init__(self, message: str, status: int = 400):
        super().__init__(message)
        self.status = status


def configured_repo() -> str | None:
    """Return the configured ``ene_lib`` repository URL, if any."""
    conf = ene_config.conf if isinstance(ene_config.conf, dict) else {}
    repo = conf.get("ene_lib")
    return repo.strip() if isinstance(repo, str) and repo.strip() else None


def require_repo() -> str:
    repo = configured_repo()
    if repo is None:
        raise HubLibraryError(
            "ene_lib is not configured; add a repository URL to ~/.ene.yaml "
            "(for example: ene_lib: git@github.com:user/ene-skills.git).",
            status=400,
        )
    return repo


def validate_kind(raw: Any) -> str:
    kind = str(raw or "skill").strip().lower()
    if kind not in VALID_KINDS:
        raise HubLibraryError(f"Invalid resource kind: {raw!r}.", status=400)
    return kind


def _validator(kind: str):
    return valid_skill_name if kind == "skill" else valid_persona_name


def validate_names(raw: Any, kind: str) -> list[str]:
    if not isinstance(raw, list) or not raw:
        raise HubLibraryError("Provide at least one resource name.", status=400)
    if len(raw) > MAX_BATCH_NAMES:
        raise HubLibraryError(
            f"Too many {kind} names in one request (max {MAX_BATCH_NAMES}).", status=400
        )
    check = _validator(kind)
    names: list[str] = []
    seen: set[str] = set()
    for entry in raw:
        if not isinstance(entry, str) or not check(entry):
            raise HubLibraryError(f"Invalid {kind} name: {entry!r}.", status=400)
        if entry not in seen:
            seen.add(entry)
            names.append(entry)
    return names


def _status_for_error(exc: LibraryError) -> int:
    if isinstance(exc, LibraryConflictError):
        return 409
    text = str(exc).lower()
    if "not found" in text:
        return 404
    if "cannot access the ene_lib repository" in text or "timed out" in text:
        return 502
    return 400


def _translate_error(exc: LibraryError) -> HubLibraryError:
    return HubLibraryError(str(exc), status=_status_for_error(exc))


def _relative_or_abs(base: Path, path_str: str | None) -> str | None:
    if not path_str:
        return None
    try:
        resolved_base = base.resolve()
        resolved_path = Path(path_str).resolve()
        return resolved_path.relative_to(resolved_base).as_posix()
    except (OSError, ValueError):
        return path_str


def list_library(workspace: str, kind: str = "skill", *, refresh: bool = False) -> dict[str, Any]:
    """Return merged local + remote library resources for *workspace*."""
    kind = validate_kind(kind)
    base = Path(workspace)
    repo = configured_repo()
    if refresh and repo is None:
        require_repo()

    issues: dict[str, list[dict[str, Any]]] = {}
    if kind == "skill":
        discovered = discover_skills(base, issues=issues)
    else:
        discovered = discover_personas(base, issues=issues)

    remote_error: str | None = None
    try:
        lib_state = inspect_library_state(repo, kind, base, refresh=refresh)
    except LibraryError as exc:
        if refresh:
            raise _translate_error(exc) from exc
        remote_error = str(exc)
        local_project, local_errors = list_local_resources(kind, base)
        lib_state = {
            "configured": repo is not None,
            "repo": repo,
            "cached": False,
            "fetched_at": None,
            "remote": {},
            "remote_paths": {},
            "remote_errors": [],
            "local_project": local_project,
            "local_errors": local_errors,
            "sync_status": {},
        }

    dirname = "skills" if kind == "skill" else "personas"
    filename = "SKILL.md" if kind == "skill" else "PERSONA.md"

    remote_map: dict[str, dict[str, Any]] = lib_state["remote"]
    remote_paths: dict[str, str] = lib_state.get("remote_paths", {})
    local_project_map: dict[str, dict[str, Any]] = lib_state["local_project"]
    sync_map: dict[str, str] = lib_state["sync_status"]
    shadowed_map: dict[str, dict[str, Any]] = {}
    for entry in issues.get("shadowed", []):
        # Prefer recording a shadowed project entry when multiple duplicates exist.
        name = entry.get("name", "")
        if not name:
            continue
        if name not in shadowed_map or str(base / ".ene") in str(entry.get("path", "")):
            shadowed_map[name] = entry

    all_names = sorted(set(discovered) | set(local_project_map) | set(remote_map))
    items: list[dict[str, Any]] = []
    for name in all_names:
        disc = discovered.get(name)
        proj = local_project_map.get(name)
        rem = remote_map.get(name)

        effective_source: str | None = None
        local_path: str | None = None
        warnings: list[str] = []
        description = ""

        if disc is not None:
            if kind == "skill":
                effective_source = str(disc.get("source") or "") or None
                local_path = _relative_or_abs(base, disc.get("path"))
                description = str(disc.get("description") or "")
                warnings = list(disc.get("warnings") or [])
            else:
                effective_source = disc.source
                local_path = _relative_or_abs(base, disc.path)
                description = disc.description

        if not description and proj is not None:
            description = str(proj.get("description") or "")
        if not description and rem is not None:
            description = str(rem.get("description") or "")

        project_path = f".ene/{dirname}/{name}/{filename}" if proj is not None else None
        shadow_entry = shadowed_map.get(name)
        project_shadowed = (
            proj is not None
            and effective_source is not None
            and effective_source != "project"
        )

        items.append({
            "name": name,
            "kind": kind,
            "description": description,
            "effective_source": effective_source,
            "local_path": local_path,
            "project_path": project_path,
            "remote_path": remote_paths.get(name),
            "in_project": proj is not None,
            "in_remote": rem is not None,
            "sync_status": sync_map.get(name),
            "warnings": warnings,
            "shadowed": project_shadowed,
            "shadowed_by": (
                _relative_or_abs(base, shadow_entry.get("shadowed_by"))
                if project_shadowed and shadow_entry
                else None
            ),
        })

    seen_local_errors = {entry["name"] for entry in lib_state["local_errors"]}
    combined_local_errors = list(lib_state["local_errors"])
    for err in issues.get("errors", []):
        name = str(err.get("name", ""))
        if name and name not in seen_local_errors:
            seen_local_errors.add(name)
            combined_local_errors.append({"name": name, "reason": str(err.get("reason", ""))})

    return {
        "kind": kind,
        "configured": lib_state["configured"],
        "repo": redact_repo_url(lib_state["repo"]),
        "cached": lib_state["cached"],
        "fetched_at": lib_state["fetched_at"],
        "remote_error": remote_error,
        "items": items,
        "issues": {
            "shadowed": issues.get("shadowed", []),
            "local_errors": combined_local_errors,
            "remote_errors": lib_state["remote_errors"],
        },
    }


def install_items(workspace: str, kind: str, names: Any) -> dict[str, Any]:
    kind = validate_kind(kind)
    repo = require_repo()
    validated = validate_names(names, kind)
    results: list[dict[str, Any]] = []
    try:
        with batch_session(repo):
            for name in validated:
                dest = install_resource(repo, name, kind, workspace)
                results.append({"name": name, "status": "installed", "path": str(dest)})
    except LibraryError as exc:
        raise _translate_error(exc) from exc
    return {
        "results": results,
        "state": list_library(workspace, kind, refresh=False),
    }


def update_items(
    workspace: str,
    kind: str,
    names: Any = None,
    *,
    force: bool = False,
) -> dict[str, Any]:
    kind = validate_kind(kind)
    repo = require_repo()
    if not isinstance(force, bool):
        raise HubLibraryError("Invalid force flag.", status=400)

    batch_all = names is None
    if batch_all:
        local_resources, errors = list_local_resources(kind, workspace)
        if errors:
            detail = ", ".join(issue["name"] for issue in errors)
            raise HubLibraryError(f"Cannot update invalid local {kind}s: {detail}.", status=400)
        targets = sorted(local_resources)
        if not targets:
            return {
                "results": [],
                "state": list_library(workspace, kind, refresh=False),
            }
    else:
        targets = validate_names(names, kind)

    results: list[dict[str, Any]] = []
    try:
        with batch_session(repo):
            for name in targets:
                try:
                    action = update_resource(repo, name, kind, workspace, force=force)
                except LibraryError as exc:
                    if not batch_all and len(targets) == 1:
                        raise
                    results.append({
                        "name": name,
                        "status": "conflict" if isinstance(exc, LibraryConflictError) else "error",
                        "error": str(exc),
                    })
                else:
                    results.append({"name": name, "status": action})
    except LibraryError as exc:
        raise _translate_error(exc) from exc

    return {
        "results": results,
        "state": list_library(workspace, kind, refresh=False),
    }


def upload_items(
    workspace: str,
    kind: str,
    names: Any,
    *,
    force: bool = False,
) -> dict[str, Any]:
    kind = validate_kind(kind)
    repo = require_repo()
    if not isinstance(force, bool):
        raise HubLibraryError("Invalid force flag.", status=400)
    validated = validate_names(names, kind)
    results: list[dict[str, Any]] = []
    try:
        with batch_session(repo):
            for name in validated:
                commit = upload_resource(repo, name, kind, workspace, force=force)
                results.append({
                    "name": name,
                    "status": "current" if commit is None else "uploaded",
                    "commit": commit,
                })
    except LibraryError as exc:
        raise _translate_error(exc) from exc
    return {
        "results": results,
        "state": list_library(workspace, kind, refresh=False),
    }


def remove_items(
    workspace: str,
    kind: str,
    names: Any,
    *,
    scope: str = "local",
) -> dict[str, Any]:
    kind = validate_kind(kind)
    if scope not in ("local", "remote"):
        raise HubLibraryError(f"Invalid removal scope: {scope!r}.", status=400)
    validated = validate_names(names, kind)
    results: list[dict[str, Any]] = []
    try:
        if scope == "local":
            for name in validated:
                path = remove_local_resource(name, kind, workspace)
                results.append({"name": name, "status": "removed", "path": str(path)})
        else:
            repo = require_repo()
            with batch_session(repo):
                for name in validated:
                    commit = remove_resource(repo, name, kind)
                    results.append({"name": name, "status": "removed", "commit": commit})
    except LibraryError as exc:
        raise _translate_error(exc) from exc
    return {
        "results": results,
        "state": list_library(workspace, kind, refresh=False),
    }
