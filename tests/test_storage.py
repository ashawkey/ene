"""Tests for project-local agent storage cleanup."""

import shutil
import subprocess

import pytest

from ene.utils import get_ene_dir
from ene.utils.presence import WorkspacePresence
from ene.utils.storage import clean_storage, cleanable_entries, storage_entries


def _write_entry(root, name: str, content: str = "data"):
    path = root / ".ene" / name
    path.mkdir(parents=True)
    (path / "data").write_text(content)
    return path


def _write_file_entry(root, name: str, content: str = "data"):
    path = root / ".ene" / name
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(content)
    return path


def test_ene_dir_ignores_itself_and_all_contents(tmp_path):
    subprocess.run(
        ["git", "init", "--quiet"], cwd=tmp_path, check=True, capture_output=True
    )

    root = get_ene_dir(tmp_path)
    (root / "cache").mkdir()
    (root / "cache" / "data").write_text("data")

    assert (root / ".gitignore").read_text(encoding="utf-8") == "*\n"
    status = subprocess.run(
        ["git", "status", "--porcelain"],
        cwd=tmp_path,
        check=True,
        capture_output=True,
        text=True,
    )
    assert status.stdout == ""


def test_default_clean_removes_only_disposable_entries(tmp_path):
    root = get_ene_dir(tmp_path)
    kept = [
        _write_entry(tmp_path, name) for name in (
            "skills", "personas", "sessions", "batch", "orchestrator", "scratch",
            "worktrees", "artifacts", "plans", "custom-cache", "agents", "processes",
        )
    ]
    kept.append(_write_file_entry(tmp_path, "AGENTS.md"))
    disposable = [_write_entry(tmp_path, name) for name in ("tool-results", "cache", "pdf-cache")]

    assert {entry.path for entry in cleanable_entries(tmp_path)} == set(disposable)
    size = clean_storage(tmp_path, dry_run=True)
    assert size > 0 and all(path.exists() for path in disposable)
    assert clean_storage(tmp_path) == size
    assert all(path.exists() for path in kept)
    assert (root / ".gitignore").read_text(encoding="utf-8") == "*\n"
    assert not any(path.exists() for path in disposable)


def test_default_clean_keeps_live_tool_results_without_reaping_records(tmp_path):
    results = _write_entry(tmp_path, "tool-results")
    agent = WorkspacePresence(tmp_path)
    agent.publish()
    broken = _write_file_entry(tmp_path, "agents/broken.json", "not json")

    assert clean_storage(tmp_path) == 0
    assert results.exists() and broken.exists()
    agent.close()
    assert clean_storage(tmp_path) > 0
    assert not results.exists() and broken.exists()


def test_preview_ignores_out_of_range_pid_without_reaping(tmp_path):
    results = _write_entry(tmp_path, "tool-results")
    record = _write_file_entry(
        tmp_path, "agents/bad.json", '{"agent_id":"bad","pid":999999999999}'
    )
    assert clean_storage(tmp_path, dry_run=True) > 0
    assert record.exists() and results.exists()


def test_cleanup_rechecks_for_checkout_after_removing_another_entry(tmp_path, monkeypatch):
    cache = _write_entry(tmp_path, "cache")
    scratch = _write_entry(tmp_path, "scratch")
    marker = scratch / ".git"
    rmtree = shutil.rmtree

    def remove(path):
        rmtree(path)
        if path == cache:
            marker.write_text("gitdir: /repo/.git/worktrees/new")

    monkeypatch.setattr(shutil, "rmtree", remove)
    with pytest.raises(ValueError, match="git worktree"):
        clean_storage(entries=storage_entries(tmp_path))
    assert not cache.exists() and marker.exists()


def test_git_marker_in_cache_blocks_default_and_explicit_clean(tmp_path):
    cache = _write_entry(tmp_path, "cache")
    entries = storage_entries(tmp_path)
    (cache / "checkout" / ".git").mkdir(parents=True)
    disposable = _write_entry(tmp_path, "pdf-cache")

    assert clean_storage(tmp_path) > 0
    assert cache.exists() and not disposable.exists()
    # Re-check even if the entry was selected before the checkout appeared.
    with pytest.raises(ValueError, match="git worktree"):
        clean_storage(entries=entries)
    assert cache.exists()


def test_cleanup_does_not_follow_symlinks(tmp_path):
    external = tmp_path / "outside"
    external.mkdir()
    (external / ".git").mkdir()
    cache = _write_entry(tmp_path, "cache")
    (cache / "link").symlink_to(external, target_is_directory=True)
    link = cache.parent / "pdf-cache"
    link.symlink_to(external, target_is_directory=True)

    assert clean_storage(tmp_path) > 0
    assert not cache.exists() and link.is_symlink()
    assert (external / ".git").exists()


def test_selected_clean_only_removes_selected_entries(tmp_path):
    skills = _write_entry(tmp_path, "skills")
    pdf_cache = _write_entry(tmp_path, "pdf-cache")
    entries = {entry.name: entry for entry in storage_entries(tmp_path)}

    clean_storage(entries=[entries["skills"]])

    assert not skills.exists()
    assert pdf_cache.exists()
