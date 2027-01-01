"""Owner-only Git write actions (commit and push) for the web hub.

Workspace browsing in :mod:`ene.hub.files` stays strictly read-only. This
module handles explicit user-triggered commits and pushes inside a session's
workspace repository, with non-interactive Git environment settings and
per-repository serialization so overlapping requests cannot race on
``.git/index.lock``.
"""

from __future__ import annotations

import os
import subprocess
import threading
from pathlib import Path

from ene.hub import files as hubfiles


GIT_COMMIT_TIMEOUT = 60.0
GIT_PUSH_TIMEOUT = 90.0
MAX_COMMIT_MESSAGE_BYTES = 64 * 1024
MAX_OUTPUT_CHARS = 2000

_repo_locks_guard = threading.Lock()
_repo_locks: dict[Path, threading.Lock] = {}


class GitActionError(Exception):
    """A Git write request that could not be completed; ``status`` is HTTP."""

    def __init__(self, message: str, status: int = 400):
        super().__init__(message)
        self.status = status


def _repo_lock(repo: Path) -> threading.Lock:
    with _repo_locks_guard:
        lock = _repo_locks.get(repo)
        if lock is None:
            lock = threading.Lock()
            _repo_locks[repo] = lock
        return lock


def _git_env() -> dict[str, str]:
    """Environment that prevents Git or SSH from blocking on terminal prompts."""
    env = dict(os.environ)
    env["GIT_TERMINAL_PROMPT"] = "0"
    env.setdefault("GIT_SSH_COMMAND", "ssh -o BatchMode=yes")
    return env


def _output_tail(result: subprocess.CompletedProcess[str], fallback: str) -> str:
    combined = "\n".join(
        part.strip() for part in (result.stderr, result.stdout) if part and part.strip()
    ).strip()
    if not combined:
        return fallback
    if len(combined) > MAX_OUTPUT_CHARS:
        return combined[-MAX_OUTPUT_CHARS:]
    return combined


def _run_git(
    args: list[str],
    *,
    cwd: Path,
    timeout: float,
    action: str,
) -> subprocess.CompletedProcess[str]:
    try:
        return subprocess.run(
            ["git", *args],
            cwd=cwd,
            env=_git_env(),
            capture_output=True,
            text=True,
            timeout=timeout,
        )
    except subprocess.TimeoutExpired as exc:
        raise GitActionError(
            f"git {action} timed out after {timeout:g}s.", status=504
        ) from exc
    except FileNotFoundError as exc:
        raise GitActionError("git is not installed on the hub host.", status=500) from exc
    except (OSError, subprocess.SubprocessError) as exc:
        raise GitActionError(f"Could not run git {action}: {exc}", status=500) from exc


def _resolve_repo(root: str | Path) -> tuple[Path, Path]:
    try:
        base, _ = hubfiles.resolve_in_workspace(root, "")
    except hubfiles.WorkspaceError as exc:
        raise GitActionError(str(exc), status=exc.status) from exc
    top = _run_git(
        ["rev-parse", "--show-toplevel"],
        cwd=base,
        timeout=hubfiles.GIT_TIMEOUT,
        action="rev-parse",
    )
    if top.returncode != 0:
        raise GitActionError("Workspace is not a Git repository.", status=400)
    return base, Path(top.stdout.strip()).resolve()


def _has_staged_outside_workspace(base: Path, repo: Path) -> bool:
    """True when the repo index has staged changes outside *base*."""
    if base == repo:
        return False
    head = _run_git(
        ["rev-parse", "--verify", "HEAD"],
        cwd=repo,
        timeout=hubfiles.GIT_TIMEOUT,
        action="rev-parse",
    )
    if head.returncode == 0:
        res = _run_git(
            ["diff", "--cached", "--name-only", "-z"],
            cwd=repo,
            timeout=GIT_COMMIT_TIMEOUT,
            action="diff",
        )
    else:
        res = _run_git(
            ["ls-files", "--cached", "-z"],
            cwd=repo,
            timeout=GIT_COMMIT_TIMEOUT,
            action="ls-files",
        )
    if res.returncode != 0:
        raise GitActionError(_output_tail(res, "Could not inspect staged changes."), status=500)
    for rel in res.stdout.split("\x00"):
        if not rel:
            continue
        try:
            (repo / rel).relative_to(base)
        except ValueError:
            return True
    return False


def _has_staged_changes(base: Path, *, scope_workspace: bool = False) -> bool:
    """True when the index has changes to commit (handles unborn HEAD)."""
    pathspec = ["--", "."] if scope_workspace else []
    head = _run_git(
        ["rev-parse", "--verify", "HEAD"],
        cwd=base,
        timeout=hubfiles.GIT_TIMEOUT,
        action="rev-parse",
    )
    if head.returncode == 0:
        diff = _run_git(
            ["diff", "--cached", "--quiet", *pathspec],
            cwd=base,
            timeout=GIT_COMMIT_TIMEOUT,
            action="diff",
        )
        # `git diff --quiet` returns 1 when differences exist, 0 when clean.
        if diff.returncode == 1:
            return True
        if diff.returncode == 0:
            return False
        raise GitActionError(_output_tail(diff, "Could not inspect staged changes."), status=500)
    # Unborn HEAD: any indexed entry counts as staged.
    listed = _run_git(
        ["ls-files", "--cached", *pathspec],
        cwd=base,
        timeout=GIT_COMMIT_TIMEOUT,
        action="ls-files",
    )
    if listed.returncode != 0:
        raise GitActionError(_output_tail(listed, "Could not inspect staged changes."), status=500)
    return bool(listed.stdout.strip())


def _head_commit(base: Path) -> str:
    res = _run_git(
        ["rev-parse", "--short", "HEAD"],
        cwd=base,
        timeout=hubfiles.GIT_TIMEOUT,
        action="rev-parse",
    )
    return res.stdout.strip() if res.returncode == 0 else ""


def _remote_names(base: Path) -> list[str]:
    res = _run_git(
        ["remote"],
        cwd=base,
        timeout=hubfiles.GIT_TIMEOUT,
        action="remote",
    )
    if res.returncode != 0:
        return []
    return [line.strip() for line in res.stdout.splitlines() if line.strip()]


def _do_push(base: Path, branch_info: dict) -> tuple[bool, str, str]:
    """Push current branch. Returns ``(pushed, upstream, error_message)``."""
    tracking = hubfiles._tracking(base)
    upstream = tracking.get("upstream", "")
    if upstream:
        res = _run_git(
            ["push"],
            cwd=base,
            timeout=GIT_PUSH_TIMEOUT,
            action="push",
        )
        if res.returncode == 0:
            return True, upstream, ""
        return False, upstream, _output_tail(res, "git push failed.")

    if branch_info.get("detached") or not branch_info.get("branch"):
        return False, "", "Cannot push from a detached HEAD."

    remotes = _remote_names(base)
    if not remotes:
        return False, "", "No Git remote is configured for this repository."
    remote = "origin" if "origin" in remotes else (remotes[0] if len(remotes) == 1 else "")
    if not remote:
        return (
            False,
            "",
            f"No upstream branch is set and multiple remotes exist ({', '.join(remotes)}). "
            "Set an upstream branch first.",
        )

    branch = branch_info["branch"]
    res = _run_git(
        ["push", "-u", remote, branch],
        cwd=base,
        timeout=GIT_PUSH_TIMEOUT,
        action="push",
    )
    if res.returncode == 0:
        refreshed = hubfiles._tracking(base)
        return True, refreshed.get("upstream", f"{remote}/{branch}"), ""
    return False, "", _output_tail(res, "git push failed.")


def commit_and_push(
    root: str | Path,
    message: str = "",
    *,
    push: bool = True,
    stage_all: bool = True,
) -> dict:
    """Stage, commit, and/or push workspace changes.

    When *message* is non-empty, stages (if *stage_all*) and creates a commit,
    then pushes if *push* is true. When *message* is empty and *push* is true,
    pushes existing local commits without creating a new commit.

    If the commit succeeds and the subsequent push fails, returns a 200 payload
    with ``committed: True``, ``pushed: False``, ``commit: <sha>``, and
    ``push_error: <detail>`` so the UI can show the created commit and offer a
    direct push retry without duplicating the commit.
    """
    if not isinstance(message, str):
        raise GitActionError("Commit message must be a string.", status=400)
    if not isinstance(push, bool) or not isinstance(stage_all, bool):
        raise GitActionError("Invalid commit/push options.", status=400)

    cleaned = message.strip()
    if len(cleaned.encode("utf-8")) > MAX_COMMIT_MESSAGE_BYTES:
        raise GitActionError("Commit message is too long.", status=400)
    if not cleaned and not push:
        raise GitActionError("Commit message is required.", status=400)

    base, repo = _resolve_repo(root)
    with _repo_lock(repo):
        branch_info = hubfiles.git_branch(base)
        if not branch_info.get("git"):
            raise GitActionError("Workspace is not a Git repository.", status=400)

        committed = False
        commit_sha = ""
        if cleaned:
            scoped = base != repo
            if scoped and _has_staged_outside_workspace(base, repo):
                raise GitActionError(
                    "Staged changes exist outside this workspace. Commit from the repository root or unstage them first.",
                    status=409,
                )
            if stage_all:
                add = _run_git(
                    ["add", "-A", "--", "."],
                    cwd=base,
                    timeout=GIT_COMMIT_TIMEOUT,
                    action="add",
                )
                if add.returncode != 0:
                    raise GitActionError(
                        _output_tail(add, "git add failed."), status=500
                    )

            if not _has_staged_changes(base, scope_workspace=scoped):
                raise GitActionError(
                    "No changes to commit."
                    if stage_all
                    else "No staged changes to commit.",
                    status=400,
                )

            commit = _run_git(
                ["commit", "-m", cleaned],
                cwd=base,
                timeout=GIT_COMMIT_TIMEOUT,
                action="commit",
            )
            if commit.returncode != 0:
                raise GitActionError(
                    _output_tail(commit, "git commit failed."), status=500
                )
            committed = True
            commit_sha = _head_commit(base)

        pushed = False
        upstream = hubfiles._tracking(base).get("upstream", "")
        push_error = ""
        if push:
            if not committed:
                # Push-only path: verify HEAD exists before pushing.
                if not _head_commit(base):
                    raise GitActionError("No commits to push.", status=400)
            pushed, upstream, push_error = _do_push(base, branch_info)
            if not pushed and not committed:
                raise GitActionError(push_error or "git push failed.", status=500)

        refreshed = hubfiles.git_changes(base)
        return {
            "committed": committed,
            "pushed": pushed,
            "commit": commit_sha,
            "branch": refreshed.get("branch", branch_info.get("branch", "")),
            "upstream": upstream or refreshed.get("upstream", ""),
            "push_error": push_error,
            "changes": refreshed,
        }
