"""Tests for the web hub skill & persona library endpoints."""

from __future__ import annotations

import subprocess
from pathlib import Path

import pytest

pytest.importorskip("fastapi")
pytest.importorskip("uvicorn")

from fastapi.testclient import TestClient

from ene import config as ene_config
from ene import library as ene_library
from ene.hub import server as hub_module
from ene.hub.server import Hub, RemoteSession


@pytest.fixture(autouse=True)
def _isolated_env(tmp_path, monkeypatch):
    home = str(tmp_path / "home")
    monkeypatch.setenv("HOME", home)
    monkeypatch.setenv("USERPROFILE", home)
    for var in ("GIT_AUTHOR_NAME", "GIT_COMMITTER_NAME"):
        monkeypatch.setenv(var, "ene-tests")
    for var in ("GIT_AUTHOR_EMAIL", "GIT_COMMITTER_EMAIL"):
        monkeypatch.setenv(var, "ene-tests@example.com")
    from ene import starred as starred_module

    monkeypatch.setattr(hub_module, "HUB_ORDER_PATH", tmp_path / "hub-order.json")
    monkeypatch.setattr(starred_module, "STARRED_PATH", tmp_path / "starred.json")


def _git(*args: str, cwd: Path | None = None) -> str:
    return subprocess.run(
        ["git", *args], cwd=cwd, check=True, text=True, capture_output=True
    ).stdout.strip()


def _make_remote(tmp_path: Path) -> Path:
    remote = tmp_path / "library.git"
    _git("init", "--bare", "--initial-branch=main", str(remote))
    return remote


def _write_skill(root: Path, name: str, description: str = "Skill desc", body: str = "Do it.") -> Path:
    path = root / ".ene" / "skills" / name
    path.mkdir(parents=True, exist_ok=True)
    (path / "SKILL.md").write_text(
        f"---\nname: {name}\ndescription: {description}\n---\n{body}\n",
        encoding="utf-8",
    )
    return path


def _write_persona(root: Path, name: str, description: str = "Persona desc") -> Path:
    path = root / ".ene" / "personas" / name
    path.mkdir(parents=True, exist_ok=True)
    (path / "PERSONA.md").write_text(
        f"---\nname: {name}\ndescription: {description}\n"
        "tools: []\nskills:\n  bundled: []\n  local: false\n---\nPrompt body.\n",
        encoding="utf-8",
    )
    return path


def _authed_client(workspace: Path) -> tuple[TestClient, str]:
    hub = Hub(token="secret-token")
    session = RemoteSession("s1", {"cwd": str(workspace), "name": "test"})
    hub._sessions["s1"] = session
    client = TestClient(hub._create_app())
    resp = client.post("/api/login", json={"token": "secret-token"})
    assert resp.status_code == 200
    csrf = resp.json()["csrf"]
    return client, csrf


def test_library_requires_auth_and_csrf(tmp_path, monkeypatch):
    workspace = tmp_path / "ws"
    workspace.mkdir()
    monkeypatch.setattr(ene_config, "conf", {})

    hub = Hub(token="secret-token")
    hub._sessions["s1"] = RemoteSession("s1", {"cwd": str(workspace)})
    client = TestClient(hub._create_app())

    assert client.get("/api/sessions/s1/library").status_code == 403
    assert client.post("/api/sessions/s1/library/refresh", json={"kind": "skill"}).status_code == 403

    csrf = client.post("/api/login", json={"token": "secret-token"}).json()["csrf"]
    # Missing CSRF token on state-changing routes must be rejected.
    for endpoint, payload in (
        ("/api/sessions/s1/library/refresh", {"kind": "skill"}),
        ("/api/sessions/s1/library/install", {"kind": "skill", "names": ["alpha"]}),
        ("/api/sessions/s1/library/update", {"kind": "skill"}),
        ("/api/sessions/s1/library/upload", {"kind": "skill", "names": ["alpha"]}),
        ("/api/sessions/s1/library/remove", {"kind": "skill", "names": ["alpha"], "scope": "local"}),
    ):
        assert client.post(endpoint, json=payload).status_code == 403

    # Invalid kind rejected with 400 when authed + CSRF provided.
    resp = client.post(
        "/api/sessions/s1/library/refresh",
        json={"kind": "bogus"},
        headers={"x-csrf-token": csrf},
    )
    assert resp.status_code == 400


def test_library_unconfigured_lists_local_without_remote(tmp_path, monkeypatch):
    workspace = tmp_path / "ws"
    _write_skill(workspace, "local-tool", "Local helper")
    monkeypatch.setattr(ene_config, "conf", {})

    client, csrf = _authed_client(workspace)
    resp = client.get("/api/sessions/s1/library", params={"kind": "skill"})
    assert resp.status_code == 200
    data = resp.json()
    assert data["configured"] is False
    assert data["cached"] is False
    names = {item["name"]: item for item in data["items"]}
    assert "local-tool" in names
    assert names["local-tool"]["in_project"] is True
    assert names["local-tool"]["effective_source"] == "project"
    assert names["local-tool"]["project_path"] == ".ene/skills/local-tool/SKILL.md"
    # Bundled skills are also discovered.
    assert any(item["effective_source"] == "bundled" for item in data["items"])

    # Refresh fails cleanly with 400 when unconfigured.
    ref = client.post(
        "/api/sessions/s1/library/refresh",
        json={"kind": "skill"},
        headers={"x-csrf-token": csrf},
    )
    assert ref.status_code == 400
    assert "ene_lib is not configured" in ref.json()["detail"]


def test_library_offline_first_then_refresh_preview_install_sync_and_remove(tmp_path, monkeypatch):
    remote = _make_remote(tmp_path)
    seed = tmp_path / "seed"
    _write_skill(seed, "alpha", "Alpha remote skill", "Alpha instructions.")
    _write_persona(seed, "helper", "Helper remote persona")
    ene_library.upload_resource(str(remote), "alpha", "skill", seed)
    ene_library.upload_resource(str(remote), "helper", "persona", seed)

    # Clear the cache created during seeding so workspace starts uncloned.
    cache_dir = Path.home() / ".ene" / "library"
    for child in cache_dir.iterdir():
        if child.is_dir():
            import shutil
            shutil.rmtree(child)

    workspace = tmp_path / "ws"
    _write_skill(workspace, "beta", "Beta local skill", "Beta instructions.")
    monkeypatch.setattr(ene_config, "conf", {"ene_lib": str(remote)})

    client, csrf = _authed_client(workspace)
    headers = {"x-csrf-token": csrf}

    # 1. Offline GET does NOT call git.
    git_calls = []
    real_git = ene_library._git

    def spy_git(*args, **kwargs):
        git_calls.append(args)
        return real_git(*args, **kwargs)

    monkeypatch.setattr(ene_library, "_git", spy_git)
    initial = client.get("/api/sessions/s1/library", params={"kind": "skill"})
    assert initial.status_code == 200
    assert initial.json()["configured"] is True
    assert initial.json()["cached"] is False
    assert git_calls == []

    # 2. Explicit refresh fetches remote.
    monkeypatch.setattr(ene_library, "_git", real_git)
    refreshed = client.post(
        "/api/sessions/s1/library/refresh",
        json={"kind": "skill"},
        headers=headers,
    )
    assert refreshed.status_code == 200
    state = refreshed.json()
    assert state["cached"] is True
    by_name = {item["name"]: item for item in state["items"]}
    assert by_name["alpha"]["in_remote"] is True
    assert by_name["alpha"]["in_project"] is False
    assert by_name["alpha"]["sync_status"] == "not_installed"
    assert by_name["beta"]["in_project"] is True
    assert by_name["beta"]["sync_status"] == "local_only"

    # 3. Cached remote entry exposes remote_path so the standard file viewer can open it.
    remote_path = by_name["alpha"]["remote_path"]
    assert remote_path and remote_path.endswith("/skills/alpha/SKILL.md")
    preview = client.get(
        "/api/sessions/s1/file",
        params={"path": remote_path},
    )
    assert preview.status_code == 200
    assert "Alpha instructions." in preview.json()["text"]

    # 4. Install alpha into workspace.
    inst = client.post(
        "/api/sessions/s1/library/install",
        json={"kind": "skill", "names": ["alpha"]},
        headers=headers,
    )
    assert inst.status_code == 200
    assert inst.json()["results"][0]["status"] == "installed"
    assert (workspace / ".ene" / "skills" / "alpha" / "SKILL.md").is_file()
    by_name = {item["name"]: item for item in inst.json()["state"]["items"]}
    assert by_name["alpha"]["sync_status"] == "synced"

    # 5. Upload beta to remote.
    up = client.post(
        "/api/sessions/s1/library/upload",
        json={"kind": "skill", "names": ["beta"]},
        headers=headers,
    )
    assert up.status_code == 200
    assert up.json()["results"][0]["status"] == "uploaded"
    by_name = {item["name"]: item for item in up.json()["state"]["items"]}
    assert by_name["beta"]["sync_status"] == "synced"

    # 6. Create a conflict on alpha, verify 409, then force push.
    _write_skill(seed, "alpha", "Alpha seed edit", "Seed version.")
    ene_library.update_resource(str(remote), "alpha", "skill", seed)
    _write_skill(workspace, "alpha", "Alpha local edit", "Local version.")

    conflict = client.post(
        "/api/sessions/s1/library/update",
        json={"kind": "skill", "names": ["alpha"], "force": False},
        headers=headers,
    )
    assert conflict.status_code == 409

    forced = client.post(
        "/api/sessions/s1/library/update",
        json={"kind": "skill", "names": ["alpha"], "force": True},
        headers=headers,
    )
    assert forced.status_code == 200
    assert forced.json()["results"][0]["status"] == "pushed"

    # 7. Remove local copy of alpha, then remove remote copy of beta.
    rm_local = client.post(
        "/api/sessions/s1/library/remove",
        json={"kind": "skill", "names": ["alpha"], "scope": "local"},
        headers=headers,
    )
    assert rm_local.status_code == 200
    assert not (workspace / ".ene" / "skills" / "alpha").exists()

    rm_remote = client.post(
        "/api/sessions/s1/library/remove",
        json={"kind": "skill", "names": ["beta"], "scope": "remote"},
        headers=headers,
    )
    assert rm_remote.status_code == 200
    by_name = {item["name"]: item for item in rm_remote.json()["state"]["items"]}
    assert by_name["beta"]["in_remote"] is False
    assert by_name["beta"]["sync_status"] == "remote_removed"

    # 8. Personas also work end-to-end.
    p_list = client.get("/api/sessions/s1/library", params={"kind": "persona"})
    assert p_list.status_code == 200
    p_names = {item["name"]: item for item in p_list.json()["items"]}
    assert p_names["helper"]["in_remote"] is True
    assert p_names["helper"]["in_project"] is False

    p_inst = client.post(
        "/api/sessions/s1/library/install",
        json={"kind": "persona", "names": ["helper"]},
        headers=headers,
    )
    assert p_inst.status_code == 200
    assert (workspace / ".ene" / "personas" / "helper" / "PERSONA.md").is_file()


def test_library_batch_update_and_validation_edges(tmp_path, monkeypatch):
    remote = _make_remote(tmp_path)
    seed = tmp_path / "seed"
    _write_skill(seed, "pull-me", "Pull v1", "v1")
    _write_skill(seed, "push-me", "Push v1", "v1")
    _write_skill(seed, "conflict-me", "Conflict v1", "v1")
    with ene_library.batch_session(str(remote)):
        for name in ("pull-me", "push-me", "conflict-me"):
            ene_library.upload_resource(str(remote), name, "skill", seed)

    workspace = tmp_path / "ws"
    with ene_library.batch_session(str(remote)):
        for name in ("pull-me", "push-me", "conflict-me"):
            ene_library.install_resource(str(remote), name, "skill", workspace)

    # Modify pull-me and conflict-me remotely via seed.
    _write_skill(seed, "pull-me", "Pull v2", "v2")
    _write_skill(seed, "conflict-me", "Conflict remote", "remote")
    with ene_library.batch_session(str(remote)):
        ene_library.update_resource(str(remote), "pull-me", "skill", seed)
        ene_library.update_resource(str(remote), "conflict-me", "skill", seed)

    # Modify push-me and conflict-me locally in workspace.
    _write_skill(workspace, "push-me", "Push v2", "local v2")
    _write_skill(workspace, "conflict-me", "Conflict local", "local")

    monkeypatch.setattr(ene_config, "conf", {"ene_lib": str(remote)})
    client, csrf = _authed_client(workspace)
    headers = {"x-csrf-token": csrf}

    # Sync all (names omitted) reports per-item results without aborting on conflict.
    resp = client.post(
        "/api/sessions/s1/library/update",
        json={"kind": "skill"},
        headers=headers,
    )
    assert resp.status_code == 200
    statuses = {entry["name"]: entry["status"] for entry in resp.json()["results"]}
    assert statuses == {
        "pull-me": "pulled",
        "push-me": "pushed",
        "conflict-me": "conflict",
    }

    # Oversized names list is rejected with 400.
    too_many = client.post(
        "/api/sessions/s1/library/install",
        json={"kind": "skill", "names": [f"s{i}" for i in range(105)]},
        headers=headers,
    )
    assert too_many.status_code == 400

    # Unknown session returns 404.
    missing_session = client.get(
        "/api/sessions/unknown/library",
        params={"kind": "skill"},
    )
    assert missing_session.status_code == 404

    # Embedded HTTPS credentials are redacted from repo display.
    monkeypatch.setattr(
        ene_config,
        "conf",
        {"ene_lib": "https://user:supersecret@github.com/org/skills.git"},
    )
    redacted = client.get("/api/sessions/s1/library", params={"kind": "skill"})
    assert redacted.status_code == 200
    assert "supersecret" not in (redacted.json()["repo"] or "")
    assert redacted.json()["repo"] == "https://***@github.com/org/skills.git"
