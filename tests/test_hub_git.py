"""Tests for owner-only Git commit & push endpoints and helpers."""

from __future__ import annotations

import shutil
import subprocess
from pathlib import Path

import pytest

pytest.importorskip("fastapi")
pytest.importorskip("uvicorn")

from fastapi.testclient import TestClient

from ene.hub import git_ops as hubgit
from ene.hub import server as hub_module
from ene.hub.server import Hub, RemoteSession


pytestmark = pytest.mark.skipif(shutil.which("git") is None, reason="git is not installed")


def _git(cwd: Path, *args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["git", "-c", "user.name=Test User", "-c", "user.email=test@example.com", *args],
        cwd=cwd,
        check=True,
        capture_output=True,
        text=True,
    )


def _setup_repo_with_remote(tmp_path: Path) -> tuple[Path, Path]:
    remote = tmp_path / "remote.git"
    work = tmp_path / "work"
    _git(tmp_path, "init", "--bare", "-q", "-b", "main", str(remote))
    _git(tmp_path, "init", "-q", "-b", "main", str(work))
    _git(work, "config", "user.name", "Test User")
    _git(work, "config", "user.email", "test@example.com")
    _git(work, "remote", "add", "origin", str(remote))
    (work / "README.md").write_text("hello\n", encoding="utf-8")
    _git(work, "add", "README.md")
    _git(work, "commit", "-qm", "initial commit")
    _git(work, "push", "-qu", "origin", "main")
    return work, remote


def _make_client_with_session(tmp_path: Path, workspace: Path, monkeypatch):
    from ene import starred as starred_module

    monkeypatch.setattr(hub_module, "HUB_ORDER_PATH", tmp_path / "hub-order.json")
    monkeypatch.setattr(starred_module, "STARRED_PATH", tmp_path / "starred.json")
    hub = Hub(token="secret-token")
    monkeypatch.setattr(hub, "_start_poller", lambda: None)
    hub._sessions["s1"] = RemoteSession("s1", {"cwd": str(workspace), "title": "s1"})
    return hub


def test_commit_and_push_stages_commits_and_pushes_to_remote(tmp_path):
    work, remote = _setup_repo_with_remote(tmp_path)
    (work / "app.py").write_text("print('hi')\n", encoding="utf-8")

    result = hubgit.commit_and_push(work, "Add app.py\n\nDetailed body.", push=True)

    assert result["committed"] is True
    assert result["pushed"] is True
    assert result["commit"]
    assert result["branch"] == "main"
    assert result["upstream"] == "origin/main"
    assert result["push_error"] == ""
    assert result["changes"]["changes"] == []
    assert result["changes"].get("ahead", 0) == 0

    remote_log = _git(remote, "log", "-1", "--format=%B", "main").stdout.strip()
    assert remote_log == "Add app.py\n\nDetailed body."


def test_commit_only_and_then_push_only(tmp_path):
    work, remote = _setup_repo_with_remote(tmp_path)
    (work / "note.txt").write_text("draft\n", encoding="utf-8")

    committed = hubgit.commit_and_push(work, "Local commit", push=False)
    assert committed["committed"] is True
    assert committed["pushed"] is False
    assert committed["changes"]["ahead"] == 1
    assert _git(remote, "log", "-1", "--format=%s", "main").stdout.strip() == "initial commit"

    pushed = hubgit.commit_and_push(work, "", push=True)
    assert pushed["committed"] is False
    assert pushed["pushed"] is True
    assert pushed["changes"]["ahead"] == 0
    assert _git(remote, "log", "-1", "--format=%s", "main").stdout.strip() == "Local commit"


def test_stage_all_false_commits_only_staged_files(tmp_path):
    work, _remote = _setup_repo_with_remote(tmp_path)
    (work / "staged.txt").write_text("staged\n", encoding="utf-8")
    (work / "unstaged.txt").write_text("unstaged\n", encoding="utf-8")
    _git(work, "add", "staged.txt")

    result = hubgit.commit_and_push(work, "Only staged", push=False, stage_all=False)
    assert result["committed"] is True
    remaining = [c["path"] for c in result["changes"]["changes"]]
    assert remaining == ["unstaged.txt"]


def test_commit_succeeds_and_reports_push_error_without_losing_commit(tmp_path):
    work, _remote = _setup_repo_with_remote(tmp_path)
    # Point origin to a broken path so push fails while commit succeeds.
    _git(work, "remote", "set-url", "origin", str(tmp_path / "missing-remote.git"))
    (work / "x.txt").write_text("x\n", encoding="utf-8")

    result = hubgit.commit_and_push(work, "Save locally", push=True)
    assert result["committed"] is True
    assert result["pushed"] is False
    assert result["commit"]
    assert result["push_error"]
    assert result["changes"]["changes"] == []
    assert result["changes"]["ahead"] == 1


def test_push_sets_upstream_for_new_branch(tmp_path):
    work, remote = _setup_repo_with_remote(tmp_path)
    _git(work, "checkout", "-qb", "feat/ui")
    (work / "ui.txt").write_text("ui\n", encoding="utf-8")

    result = hubgit.commit_and_push(work, "Add ui branch", push=True)
    assert result["committed"] is True
    assert result["pushed"] is True
    assert result["upstream"] == "origin/feat/ui"
    assert _git(remote, "log", "-1", "--format=%s", "feat/ui").stdout.strip() == "Add ui branch"


def test_commit_and_push_validation_errors(tmp_path):
    non_repo = tmp_path / "plain"
    non_repo.mkdir()
    with pytest.raises(hubgit.GitActionError) as exc:
        hubgit.commit_and_push(non_repo, "msg", push=False)
    assert exc.value.status == 400

    work, _remote = _setup_repo_with_remote(tmp_path)
    with pytest.raises(hubgit.GitActionError) as exc:
        hubgit.commit_and_push(work, "   ", push=False)
    assert exc.value.status == 400

    with pytest.raises(hubgit.GitActionError) as exc:
        hubgit.commit_and_push(work, "Nothing changed", push=False)
    assert exc.value.status == 400


def test_commit_push_endpoint_requires_owner_csrf_and_blocks_collaborators(tmp_path, monkeypatch):
    work, remote = _setup_repo_with_remote(tmp_path)
    (work / "endpoint.txt").write_text("from web\n", encoding="utf-8")
    hub = _make_client_with_session(tmp_path, work, monkeypatch)
    try:
        with TestClient(hub.app) as client:
            # Unauthenticated request is rejected.
            unauth = client.post(
                "/api/sessions/s1/git/commit-push",
                json={"message": "nope", "push": True},
            )
            assert unauth.status_code in (401, 403)

            login_resp = client.post("/api/login", json={"token": "secret-token"})
            assert login_resp.status_code == 200
            csrf = login_resp.json()["csrf"]

            # Missing CSRF header is rejected.
            no_csrf = client.post(
                "/api/sessions/s1/git/commit-push",
                json={"message": "missing csrf", "push": True},
            )
            assert no_csrf.status_code == 403

            # Collaborator share namespace does not expose git write endpoint.
            shared = client.post(
                "/s/share123/api/sessions/s1/git/commit-push",
                headers={"x-csrf-token": csrf},
                json={"message": "guest", "push": True},
            )
            assert shared.status_code == 404

            # Owner with valid CSRF succeeds, including multi-KB commit messages (> MAX_BODY_BYTES).
            long_message = "Web UI commit\n\n" + ("line of context\n" * 400)
            ok = client.post(
                "/api/sessions/s1/git/commit-push",
                headers={"x-csrf-token": csrf},
                json={"message": long_message, "push": True},
            )
            assert ok.status_code == 200, ok.text
            payload = ok.json()
            assert payload["committed"] is True
            assert payload["pushed"] is True
            assert payload["changes"]["changes"] == []
            assert _git(remote, "log", "-1", "--format=%s", "main").stdout.strip() == "Web UI commit"
    finally:
        hub.stop()


def test_nested_workspace_rejects_staged_changes_outside_workspace(tmp_path):
    work, _remote = _setup_repo_with_remote(tmp_path)
    sub = work / "pkg"
    sub.mkdir()
    (sub / "inside.py").write_text("x = 1\n", encoding="utf-8")
    (work / "outside.py").write_text("y = 2\n", encoding="utf-8")
    _git(work, "add", "outside.py")

    with pytest.raises(hubgit.GitActionError) as exc:
        hubgit.commit_and_push(sub, "Subdir commit", push=False, stage_all=True)
    assert exc.value.status == 409

    # After unstaging outside.py, committing inside the nested workspace only commits pkg/.
    _git(work, "reset", "-q", "HEAD", "--", "outside.py")
    res = hubgit.commit_and_push(sub, "Subdir commit", push=False, stage_all=True)
    assert res["committed"] is True
    committed_files = _git(work, "show", "--name-only", "--format=", "HEAD").stdout.splitlines()
    assert committed_files == ["pkg/inside.py"]
