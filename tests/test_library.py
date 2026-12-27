"""Tests for the Git-backed personal skill library."""

import os
import tempfile
from pathlib import Path
import subprocess

import pytest

from ene.personas import read_persona
from ene.skills import read_skill
from ene.library import (
    LibraryError,
    _record_sync,
    _sync_digest,
    _tree_digest,
    _tree_manifest,
    _validate_repo,
    install_resource,
    install_skill,
    list_local_skills,
    list_resources,
    list_skills,
    remove_local_skill,
    remove_resource,
    remove_skill,
    update_resource,
    update_skill,
    upload_resource,
    upload_skill,
)


def _symlinks_supported() -> bool:
    """Windows requires elevated privileges (or Developer Mode) for symlinks."""
    with tempfile.TemporaryDirectory() as d:
        try:
            Path(d, "link").symlink_to(Path(d, "target"))
            return True
        except OSError:
            return False


symlink_required = pytest.mark.skipif(
    not _symlinks_supported(), reason="symlinks not permitted on this system"
)


@pytest.fixture(autouse=True)
def _isolated_home(tmp_path, monkeypatch):
    home = str(tmp_path / "home")
    # Path.home() follows HOME on POSIX, USERPROFILE on Windows.
    monkeypatch.setenv("HOME", home)
    monkeypatch.setenv("USERPROFILE", home)
    # Env-based git identity: works regardless of the (now hidden) gitconfig.
    for var in ("GIT_AUTHOR_NAME", "GIT_COMMITTER_NAME"):
        monkeypatch.setenv(var, "ene-tests")
    for var in ("GIT_AUTHOR_EMAIL", "GIT_COMMITTER_EMAIL"):
        monkeypatch.setenv(var, "ene-tests@example.com")


def _git(*args: str, cwd: Path | None = None) -> str:
    return subprocess.run(
        ["git", *args], cwd=cwd, check=True, text=True, capture_output=True
    ).stdout.strip()


def _skill(root: Path, name: str, description: str = "Useful skill") -> Path:
    path = root / ".ene" / "skills" / name
    path.mkdir(parents=True)
    (path / "SKILL.md").write_text(
        f"---\nname: {name}\ndescription: {description}\n---\nDo it.\n",
        encoding="utf-8",
    )
    return path


def _persona(root: Path, name: str, description: str = "Useful persona") -> Path:
    path = root / ".ene" / "personas" / name
    path.mkdir(parents=True)
    (path / "PERSONA.md").write_text(
        f"---\nname: {name}\ndescription: {description}\n"
        "tools: []\nskills:\n  bundled: []\n  local: false\n---\nYou are useful.\n",
        encoding="utf-8",
    )
    return path


def _remote(tmp_path: Path) -> Path:
    tmp_path.mkdir(parents=True, exist_ok=True)
    remote = tmp_path / "library.git"
    _git("init", "--bare", "--initial-branch=main", str(remote))
    return remote


def _seed_remote(remote: Path, tmp_path: Path, name: str = "alpha") -> None:
    project = tmp_path / f"seed-{name}"
    _skill(project, name)
    upload_skill(str(remote), name, project)


def test_canonical_sync_metadata(tmp_path):
    skill = _skill(tmp_path, "alpha")
    digest = _tree_digest(skill)

    assert _record_sync(skill, digest) is True
    assert (skill / ".ene-lib.json").read_text(encoding="utf-8") == (
        f'{{"ene": 1, "digest": "{digest}"}}\n'
    )
    assert _sync_digest(skill) == digest
    assert ".ene-lib.json" not in _tree_manifest(skill)


def test_invalid_reserved_sync_metadata_is_clear(tmp_path):
    skill = _skill(tmp_path, "alpha")
    path = skill / ".ene-lib.json"
    path.write_text('{"ene": 2, "digest": "abc"}\n', encoding="utf-8")

    with pytest.raises(LibraryError, match="reserved sync metadata is invalid") as exc_info:
        _sync_digest(skill)
    assert str(path) in str(exc_info.value)


def test_upload_list_and_install_skill(tmp_path):
    remote = _remote(tmp_path)
    source = tmp_path / "source"
    skill = _skill(source, "alpha", "Alpha description")
    (skill / "references").mkdir()
    (skill / "references" / "notes.md").write_text("notes", encoding="utf-8")

    commit = upload_skill(str(remote), "alpha", source)
    skills, errors = list_skills(str(remote))
    dest = install_skill(str(remote), "alpha", tmp_path / "target")

    assert len(commit) == 40
    assert skills["alpha"]["description"] == "Alpha description"
    assert errors == []
    assert (dest / "references" / "notes.md").read_text() == "notes"


def test_upload_list_and_install_persona(tmp_path):
    remote = _remote(tmp_path)
    source = tmp_path / "source"
    _persona(source, "helper", "Helpful persona")

    commit = upload_resource(str(remote), "helper", "persona", source)
    personas, errors = list_resources(str(remote), "persona")
    dest = install_resource(str(remote), "helper", "persona", tmp_path / "target")

    assert len(commit) == 40
    assert personas["helper"]["description"] == "Helpful persona"
    assert errors == []
    assert (dest / "PERSONA.md").is_file()

    persona = source / ".ene" / "personas" / "helper" / "PERSONA.md"
    persona.write_text(
        "---\nname: helper\ndescription: Updated\n"
        "tools: []\nskills:\n  bundled: []\n  local: false\n---\nYou are updated.\n",
        encoding="utf-8",
    )
    upload_resource(str(remote), "helper", "persona", source, force=True)
    assert update_resource(str(remote), "helper", "persona", tmp_path / "target") == "pulled"
    assert read_persona(dest).description == "Updated"

    remove_resource(str(remote), "helper", "persona")
    assert list_resources(str(remote), "persona")[0] == {}


def test_remove_skill(tmp_path):
    remote = _remote(tmp_path)
    _seed_remote(remote, tmp_path)

    commit = remove_skill(str(remote), "alpha")
    skills, errors = list_skills(str(remote))

    assert len(commit) == 40
    assert skills == {}
    assert errors == []


def test_update_skill_pulls_changed_library_copy(tmp_path):
    remote = _remote(tmp_path)
    source = tmp_path / "source"
    skill = _skill(source, "alpha", "First")
    upload_skill(str(remote), "alpha", source)

    target = tmp_path / "target"
    dest = install_skill(str(remote), "alpha", target)
    assert update_skill(str(remote), "alpha", target) == "current"

    (skill / "SKILL.md").write_text(
        "---\nname: alpha\ndescription: Second\n---\nUpdated.\n",
        encoding="utf-8",
    )
    upload_skill(str(remote), "alpha", source, force=True)

    assert update_skill(str(remote), "alpha", target) == "pulled"
    assert read_skill(dest)["description"] == "Second"


def test_update_skill_rejects_invalid_force_value(tmp_path):
    with pytest.raises(LibraryError, match="invalid update force flag"):
        update_skill(str(tmp_path / "remote"), "alpha", tmp_path, force="remote")  # type: ignore[arg-type]


def test_update_skill_rejects_conflicting_changes(tmp_path):
    remote = _remote(tmp_path)
    source = tmp_path / "source"
    skill = _skill(source, "alpha", "First")
    upload_skill(str(remote), "alpha", source)

    target = tmp_path / "target"
    dest = install_skill(str(remote), "alpha", target)
    (dest / "SKILL.md").write_text(
        "---\nname: alpha\ndescription: Local\n---\nLocal.\n",
        encoding="utf-8",
    )
    (skill / "SKILL.md").write_text(
        "---\nname: alpha\ndescription: Remote\n---\nRemote.\n",
        encoding="utf-8",
    )
    upload_skill(str(remote), "alpha", source, force=True)

    with pytest.raises(LibraryError, match="both copies changed.*merge.*--force"):
        update_skill(str(remote), "alpha", target)
    assert read_skill(dest)["description"] == "Local"
    assert list_skills(str(remote))[0]["alpha"]["description"] == "Remote"

    assert update_skill(str(remote), "alpha", target, force=True) == "pushed"
    assert list_skills(str(remote))[0]["alpha"]["description"] == "Local"


def test_batch_session_refreshes_the_checkout_once(tmp_path, monkeypatch):
    import ene.library as library

    remote = _remote(tmp_path)
    source = tmp_path / "source"
    _skill(source, "alpha")
    _skill(source, "beta")

    refreshes = []
    original = library._sync_checkout
    monkeypatch.setattr(
        library,
        "_sync_checkout",
        lambda root: (refreshes.append(root), original(root))[1],
    )

    with library.batch_session(str(remote)):
        assert upload_skill(str(remote), "alpha", source) is not None
        assert upload_skill(str(remote), "beta", source) is not None
        target = tmp_path / "target"
        install_skill(str(remote), "alpha", target)
        assert update_skill(str(remote), "alpha", target) == "current"

    assert len(refreshes) == 1
    assert set(list_skills(str(remote))[0]) == {"alpha", "beta"}


def test_batch_session_pushes_once_at_the_end(tmp_path, monkeypatch):
    import ene.library as library

    remote = _remote(tmp_path)
    source = tmp_path / "source"
    _skill(source, "alpha")
    _skill(source, "beta")

    pushes = []
    original = library._git

    def spy(*args, **kwargs):
        if args[0] == "push":
            pushes.append(args)
        return original(*args, **kwargs)

    monkeypatch.setattr(library, "_git", spy)

    with library.batch_session(str(remote)):
        upload_skill(str(remote), "alpha", source)
        upload_skill(str(remote), "beta", source)
        # Commits stay local until the batch ends.
        assert pushes == []

    assert len(pushes) == 1
    assert set(list_skills(str(remote))[0]) == {"alpha", "beta"}


def test_batch_session_publishes_commits_made_before_a_failure(tmp_path):
    import ene.library as library

    remote = _remote(tmp_path)
    source = tmp_path / "source"
    _skill(source, "alpha")

    with pytest.raises(LibraryError, match="local project skill not found"):
        with library.batch_session(str(remote)):
            upload_skill(str(remote), "alpha", source)
            upload_skill(str(remote), "missing", source)

    assert set(list_skills(str(remote))[0]) == {"alpha"}


def test_operations_outside_a_batch_still_push_immediately(tmp_path):
    remote = _remote(tmp_path)
    source = tmp_path / "source"
    _skill(source, "alpha")

    upload_skill(str(remote), "alpha", source)
    assert set(list_skills(str(remote))[0]) == {"alpha"}


@symlink_required
def test_library_rejects_symlinked_skills_root(tmp_path):
    remote = _remote(tmp_path)
    seed = tmp_path / "seed"
    seed.mkdir()
    victim = tmp_path / "victim"
    victim.mkdir()
    (seed / "skills").symlink_to(victim, target_is_directory=True)
    _git("init", "--initial-branch=main", cwd=seed)
    _git("add", "skills", cwd=seed)
    _git("commit", "-m", "symlink skills", cwd=seed)
    _git("remote", "add", "origin", str(remote), cwd=seed)
    _git("push", "origin", "main", cwd=seed)

    with pytest.raises(LibraryError, match="skills directory is a symlink"):
        list_skills(str(remote))
    assert victim.is_dir()


def test_python_bytecode_caches_are_ignored_in_manifest_upload_install_and_update(tmp_path):
    remote = _remote(tmp_path)
    source = tmp_path / "source"
    skill = _skill(source, "alpha", "Alpha")
    (skill / "tools.py").write_text("TOOLS = []\n", encoding="utf-8")
    (skill / "__pycache__").mkdir()
    (skill / "__pycache__" / "tools.cpython-314.pyc").write_bytes(b"local-pyc")
    (skill / "stale.pyc").write_bytes(b"loose-pyc")
    (skill / "scripts").mkdir()
    (skill / "scripts" / "helper.py").write_text("x = 1\n", encoding="utf-8")
    (skill / "scripts" / "__pycache__").mkdir()
    (skill / "scripts" / "__pycache__" / "helper.cpython-314.pyc").write_bytes(b"nested-pyc")

    manifest = _tree_manifest(skill)
    assert set(manifest) == {"SKILL.md", "tools.py", "scripts/helper.py"}

    upload_skill(str(remote), "alpha", source)

    inspect_clone = tmp_path / "inspect"
    _git("clone", str(remote), str(inspect_clone))
    remote_skill = inspect_clone / "skills" / "alpha"
    assert not (remote_skill / "__pycache__").exists()
    assert not (remote_skill / "stale.pyc").exists()
    assert not (remote_skill / "scripts" / "__pycache__").exists()

    target = tmp_path / "target"
    dest = install_skill(str(remote), "alpha", target)
    assert not (dest / "__pycache__").exists()

    # Generating new local bytecode must not make the skill look modified.
    (dest / "__pycache__").mkdir()
    (dest / "__pycache__" / "tools.cpython-311.pyc").write_bytes(b"different-pyc")
    assert update_skill(str(remote), "alpha", target) == "current"

    # Legacy remote copy that already has __pycache__ committed should not conflict
    # and should be cleaned up automatically when synced.
    (remote_skill / "__pycache__").mkdir()
    (remote_skill / "__pycache__" / "tools.cpython-311.pyc").write_bytes(b"remote-pyc")
    _git("add", "--all", "--force", "skills/alpha", cwd=inspect_clone)
    _git("commit", "-m", "legacy pycache", cwd=inspect_clone)
    _git("push", "origin", "main", cwd=inspect_clone)

    assert update_skill(str(remote), "alpha", target) == "current"
    _git("pull", "--ff-only", "origin", "main", cwd=inspect_clone)
    assert not (remote_skill / "__pycache__").exists()

    # Remote update still pulls cleanly even when local has __pycache__, and the
    # pulled copy stays free of bytecode artifacts.
    (skill / "SKILL.md").write_text(
        "---\nname: alpha\ndescription: Updated\n---\nUpdated.\n",
        encoding="utf-8",
    )
    upload_skill(str(remote), "alpha", source, force=True)
    assert update_skill(str(remote), "alpha", target) == "pulled"
    assert read_skill(dest)["description"] == "Updated"
    assert not (dest / "__pycache__").exists()


def test_inspect_library_state_offline_and_sync_statuses(tmp_path, monkeypatch):
    import ene.library as library

    remote = _remote(tmp_path)
    project_a = tmp_path / "project-a"
    project_b = tmp_path / "project-b"
    _skill(project_a, "synced-skill", "Synced")
    _skill(project_a, "local-ahead", "Local ahead")
    _skill(project_a, "remote-ahead", "Remote ahead")
    _skill(project_a, "conflict-skill", "Conflict")
    _skill(project_a, "removed-skill", "Removed remotely")
    _skill(project_a, "remote-only", "Remote only")

    # Before any fetch, offline inspection returns cached=False without invoking git.
    git_calls = []
    original_git = library._git

    def spy_git(*args, **kwargs):
        git_calls.append(args)
        return original_git(*args, **kwargs)

    monkeypatch.setattr(library, "_git", spy_git)
    unfetched = library.inspect_library_state(str(remote), "skill", project_a, refresh=False)
    assert unfetched["configured"] is True
    assert unfetched["cached"] is False
    assert unfetched["remote"] == {}
    assert "synced-skill" in unfetched["local_project"]
    assert git_calls == []

    # Seed remote from project_a.
    monkeypatch.setattr(library, "_git", original_git)
    with library.batch_session(str(remote)):
        for name in (
            "synced-skill",
            "local-ahead",
            "remote-ahead",
            "conflict-skill",
            "removed-skill",
            "remote-only",
        ):
            upload_skill(str(remote), name, project_a)

    # Install subset into project_b and create each sync state.
    with library.batch_session(str(remote)):
        for name in (
            "synced-skill",
            "local-ahead",
            "remote-ahead",
            "conflict-skill",
            "removed-skill",
        ):
            install_skill(str(remote), name, project_b)

    _skill(project_b, "local-only", "Only in project B")
    # local_ahead: edit in project_b
    (project_b / ".ene" / "skills" / "local-ahead" / "SKILL.md").write_text(
        "---\nname: local-ahead\ndescription: Local change\n---\nNew local body.\n",
        encoding="utf-8",
    )
    # remote_ahead: edit in project_a and push
    (project_a / ".ene" / "skills" / "remote-ahead" / "SKILL.md").write_text(
        "---\nname: remote-ahead\ndescription: Remote change\n---\nNew remote body.\n",
        encoding="utf-8",
    )
    update_skill(str(remote), "remote-ahead", project_a)
    # conflict: edit both project_a (pushed) and project_b
    (project_a / ".ene" / "skills" / "conflict-skill" / "SKILL.md").write_text(
        "---\nname: conflict-skill\ndescription: Remote conflict\n---\nRemote side.\n",
        encoding="utf-8",
    )
    update_skill(str(remote), "conflict-skill", project_a)
    (project_b / ".ene" / "skills" / "conflict-skill" / "SKILL.md").write_text(
        "---\nname: conflict-skill\ndescription: Local conflict\n---\nLocal side.\n",
        encoding="utf-8",
    )
    # remote_removed: remove from remote
    remove_skill(str(remote), "removed-skill")

    # Now inspect offline: zero git calls, exact sync statuses from cache.
    git_calls.clear()
    monkeypatch.setattr(library, "_git", spy_git)
    state = library.inspect_library_state(str(remote), "skill", project_b, refresh=False)
    assert git_calls == []
    assert state["cached"] is True
    assert state["fetched_at"] is not None
    assert state["sync_status"] == {
        "conflict-skill": "conflict",
        "local-ahead": "local_ahead",
        "local-only": "local_only",
        "remote-ahead": "remote_ahead",
        "remote-only": "not_installed",
        "removed-skill": "remote_removed",
        "synced-skill": "synced",
    }
    remote_doc = Path(state["remote_paths"]["remote-only"])
    assert remote_doc.name == "SKILL.md"
    assert "Remote only" in remote_doc.read_text(encoding="utf-8")


def test_inspect_library_state_unconfigured(tmp_path):
    import ene.library as library

    _skill(tmp_path, "local-one", "Local")
    state = library.inspect_library_state(None, "skill", tmp_path, refresh=False)
    assert state["configured"] is False
    assert state["cached"] is False
    assert "local-one" in state["local_project"]
    with pytest.raises(LibraryError, match="ene_lib is not configured"):
        library.inspect_library_state(None, "skill", tmp_path, refresh=True)


def test_concurrent_batch_sessions_are_thread_safe(tmp_path):
    import concurrent.futures
    import ene.library as library

    remote = _remote(tmp_path)
    p1 = tmp_path / "p1"
    p2 = tmp_path / "p2"
    _skill(p1, "skill-one", "One")
    _skill(p2, "skill-two", "Two")

    def upload_from(project: Path, name: str) -> str | None:
        with library.batch_session(str(remote)):
            return upload_skill(str(remote), name, project)

    with concurrent.futures.ThreadPoolExecutor(max_workers=2) as pool:
        f1 = pool.submit(upload_from, p1, "skill-one")
        f2 = pool.submit(upload_from, p2, "skill-two")
        assert f1.result() is not None
        assert f2.result() is not None

    skills, errors = list_skills(str(remote))
    assert errors == []
    assert set(skills) == {"skill-one", "skill-two"}
