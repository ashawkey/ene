"""The file guard is local to an executor, not a read-before-write policy."""

import os
import time
from concurrent.futures import ThreadPoolExecutor
from threading import Barrier
from unittest.mock import Mock

import pytest

from ene.session_store import SessionStore
from ene.tools import ToolExecutor
from ene.tools import files as file_tools
from ene.ui import AgentConsole
from ene.utils.rewind import ChangeTracker


EDIT = {"old_text": "needle", "new_text": "new"}
MUTATIONS = [
    ("write_file", {"content": "new"}),
    ("edit_file", EDIT),
    ("multi_edit", {"edits": [EDIT]}),
]


def call(executor, tool, file, **args):
    return executor.execute(tool, {"file": str(file), **args}, log_call=False)


def assert_stale(result):
    assert not result["success"] and result["stale_file"]
    assert "read_file" in result["error"]


@pytest.mark.parametrize(("tool", "args"), MUTATIONS)
def test_partial_read_guards_all_mutations_until_reread(tmp_path, tool, args):
    path = tmp_path / "source"
    path.write_text("needle\nfirst\n")
    tracker = Mock()
    ex = ToolExecutor(work_dir=str(tmp_path), change_tracker=tracker, get_round_id=lambda: 1)
    assert call(ex, "read_file", "./source", limit=1)["truncated"]
    # The edit still matches; an unrelated change outside the window matters.
    path.write_text("needle\nsomeone else's work\n")
    for _ in range(2):
        assert_stale(call(ex, tool, path, **args))
    assert path.read_text() == "needle\nsomeone else's work\n"
    assert not tracker.mock_calls
    assert call(ex, "read_file", "source")["success"]
    assert call(ex, tool, path, **args)["success"]


@pytest.mark.parametrize(("tool", "args"), MUTATIONS)
def test_unobserved_mutations_allowed_and_refresh_the_version(tmp_path, tool, args):
    path = tmp_path / "source"
    path.write_text("needle")
    ex = ToolExecutor(work_dir=str(tmp_path))
    assert call(ex, tool, "source", **args)["success"]
    assert call(ex, "edit_file", path, old_text="new", new_text="second")["success"]
    path.write_text("external")
    assert_stale(call(ex, "write_file", path, content="third"))


def test_same_size_edit_with_new_timestamp_is_stale(tmp_path):
    path = tmp_path / "f"
    path.write_text("abc")
    ex = ToolExecutor(work_dir=str(tmp_path))
    assert call(ex, "read_file", path)["success"]
    stat = path.stat()
    path.write_text("xyz")
    # Do not depend on timestamp resolution or sleeps.
    os.utime(path, ns=(stat.st_atime_ns, stat.st_mtime_ns + 5_000_000_000))
    assert_stale(call(ex, "write_file", path, content="lost"))


@pytest.mark.skipif(os.name != "posix", reason="requires POSIX change time")
def test_same_inode_size_and_restored_mtime_still_stale(tmp_path):
    path = tmp_path / "value"
    path.write_bytes(b"old")
    ex = ToolExecutor(work_dir=str(tmp_path))
    assert call(ex, "read_file", path)["content"] == "old"
    before = path.stat()
    # Ensure a separate clock tick on common POSIX filesystems.
    time.sleep(0.02)
    path.write_bytes(b"new")
    os.utime(path, ns=(before.st_atime_ns, before.st_mtime_ns))
    after = path.stat()
    assert (after.st_ino, after.st_size, after.st_mtime_ns) == (
        before.st_ino, before.st_size, before.st_mtime_ns,
    )
    if before.st_ctime_ns == after.st_ctime_ns:
        pytest.skip("filesystem did not expose a distinct change time")
    assert_stale(call(ex, "write_file", path, content="lost"))
    assert path.read_bytes() == b"new"


def test_replacement_with_same_size_and_timestamp_is_stale(tmp_path):
    path = tmp_path / "f"
    path.write_text("abc")
    ex = ToolExecutor(work_dir=str(tmp_path))
    assert call(ex, "read_file", path)["success"]
    replacement = tmp_path / "replacement"
    replacement.write_text("xyz")
    stat = path.stat()
    os.utime(replacement, ns=(stat.st_atime_ns, stat.st_mtime_ns))
    replacement.replace(path)
    assert_stale(call(ex, "write_file", path, content="lost"))
    assert path.read_text() == "xyz"


@pytest.mark.parametrize("reader", ["read_file", "read_image"])
def test_external_deletion_requires_explicit_missing_read_before_recreation(tmp_path, reader):
    path = tmp_path / "value"
    path.write_bytes(b"GIF89a123")
    ex = ToolExecutor(work_dir=str(tmp_path))
    assert call(ex, reader, path)["success"]
    path.unlink()
    for _ in range(2):
        assert_stale(call(ex, "write_file", path, content="resurrected"))
        assert not path.exists()
    missing = call(ex, reader, path)
    assert not missing["success"] and "not found" in missing["error"]
    assert call(ex, "write_file", path, content="deliberate creation")["success"]
    assert path.read_text() == "deliberate creation"


def test_recreation_after_missing_read_requires_reading_new_contents(tmp_path):
    path = tmp_path / "value"
    path.write_text("old")
    ex = ToolExecutor(work_dir=str(tmp_path))
    assert call(ex, "read_file", path)["success"]
    path.unlink()
    assert not call(ex, "read_file", path)["success"]
    path.write_text("another writer's new file")
    assert_stale(call(ex, "write_file", path, content="lost"))
    assert call(ex, "read_file", path)["content"] == "another writer's new file"
    assert call(ex, "write_file", path, content="reviewed")["success"]


@pytest.mark.parametrize("initially_present", [False, True])
def test_file_appearance_or_disappearance_at_write_open_is_stale(tmp_path, monkeypatch, initially_present):
    path = tmp_path / "value"
    tracker = Mock()
    ex = ToolExecutor(work_dir=str(tmp_path), change_tracker=tracker, get_round_id=lambda: 1)
    if initially_present:
        path.write_text("old")
    assert call(ex, "read_file", path)["success"] is initially_present

    def race_at_open(*args, **kwargs):
        if initially_present:
            path.unlink()
        else:
            path.write_text("external creation")
        return open(*args, **kwargs)

    monkeypatch.setattr(file_tools, "open", race_at_open, raising=False)
    assert_stale(call(ex, "write_file", path, content="lost"))
    if initially_present:
        assert not path.exists()
    else:
        assert path.read_text() == "external creation"
    tracker.discard.assert_called_once_with(tracker.track_write.return_value)


def test_unobserved_creation_and_intentional_remove_stay_unrestricted(tmp_path):
    path = tmp_path / "dir" / "value"
    ex = ToolExecutor(work_dir=str(tmp_path))
    assert call(ex, "write_file", path, content="first")["success"]
    assert call(ex, "remove_file", path.parent, recursive=True)["success"]
    path.parent.mkdir()
    path.write_text("an unrelated new file")
    assert call(ex, "write_file", path, content="ok")["success"]


def test_symlink_alias_uses_target_version_and_detects_retarget(tmp_path):
    path = tmp_path / "real"
    link = tmp_path / "link"
    other = tmp_path / "other"
    path.write_text("first")
    other.write_text("second")
    try:
        link.symlink_to(path)
    except OSError as exc:
        pytest.skip(f"Symlinks unavailable: {exc}")
    ex = ToolExecutor(work_dir=str(tmp_path))
    assert call(ex, "read_file", link)["success"]
    path.write_text("external change")
    assert_stale(call(ex, "write_file", path, content="lost"))
    assert call(ex, "read_file", path)["success"]
    assert call(ex, "write_file", path, content="own edit")["success"]
    assert call(ex, "write_file", link, content="through link")["success"]
    link.unlink()
    link.symlink_to(other)
    assert_stale(call(ex, "write_file", link, content="lost"))
    assert other.read_text() == "second"
    assert call(ex, "read_file", link)["success"]
    assert call(ex, "write_file", link, content="ok")["success"]
    assert call(ex, "remove_file", link)["success"]
    other.write_text("changed after unlink")
    assert_stale(call(ex, "write_file", other, content="lost"))


def test_dangling_symlink_retargeted_during_snapshot_discards_rewind_record(tmp_path, monkeypatch):
    link = tmp_path / "link"
    a, b = tmp_path / "a", tmp_path / "b"
    try:
        link.symlink_to(a.name)
    except OSError as exc:
        pytest.skip(f"Symlinks unavailable: {exc}")
    console = AgentConsole(render_terminal=False)
    tracker = ChangeTracker("session", tmp_path, console, SessionStore(tmp_path / "sessions", "session"))
    ex = ToolExecutor(console=console, work_dir=str(tmp_path), change_tracker=tracker, get_round_id=lambda: 1)
    track_write = tracker.track_write

    def snapshot_then_retarget(*args):
        record = track_write(*args)
        assert record.path == "a"
        link.unlink()
        link.symlink_to(b.name)
        return record

    monkeypatch.setattr(tracker, "track_write", snapshot_then_retarget)
    assert_stale(call(ex, "write_file", link, content="wrong target"))
    assert not a.exists() and not b.exists()
    assert link.readlink().name == b.name
    assert tracker.pending_changes == []


def test_failed_read_does_not_observe_or_refresh(tmp_path):
    path = tmp_path / "bin"
    path.write_bytes(b"\xff")
    ex = ToolExecutor(work_dir=str(tmp_path))
    assert not call(ex, "read_file", path)["success"]
    path.write_text("changed")
    assert call(ex, "write_file", path, content="now observed")["success"]
    path.write_bytes(b"\xff")
    assert not call(ex, "read_file", path)["success"]
    assert_stale(call(ex, "write_file", path, content="lost"))


def test_successful_image_read_is_an_observation(tmp_path):
    path = tmp_path / "image"
    path.write_bytes(b"GIF89a123")
    ex = ToolExecutor(work_dir=str(tmp_path))
    assert call(ex, "read_image", path)["success"]
    path.write_bytes(b"GIF89a12345")
    assert_stale(call(ex, "write_file", path, content="lost"))


def test_observations_are_local_and_resettable(tmp_path):
    path = tmp_path / "f"
    path.write_text("initial")
    first, second = (ToolExecutor(work_dir=str(tmp_path)) for _ in range(2))
    assert call(first, "read_file", path)["success"]
    path.write_text("externally changed")
    assert call(second, "write_file", path, content="fresh executor")["success"]
    assert_stale(call(first, "write_file", path, content="reused executor"))
    first.clear_file_observations()
    assert call(first, "write_file", path, content="reused executor")["success"]
    assert_stale(call(second, "write_file", path, content="lost"))


def test_parallel_reads_keep_observations(tmp_path):
    ex = ToolExecutor(work_dir=str(tmp_path))
    paths = [tmp_path / str(i) for i in range(8)]
    barrier = Barrier(len(paths))

    def read(path):
        path.write_text("first")
        barrier.wait(timeout=10)
        return call(ex, "read_file", path)["success"]

    with ThreadPoolExecutor(max_workers=len(paths)) as pool:
        assert all(pool.map(read, paths))
    for path in paths:
        path.write_text("external change")
        assert_stale(call(ex, "write_file", path, content="lost"))


def test_change_during_read_does_not_bless_unseen_version(tmp_path, monkeypatch):
    path = tmp_path / "f"
    path.write_text("old")
    ex = ToolExecutor(work_dir=str(tmp_path))
    truncate = file_tools.truncate_text_output

    def change_after_read(*args):
        path.write_text("external change")
        return truncate(*args)

    monkeypatch.setattr(file_tools, "truncate_text_output", change_after_read)
    assert call(ex, "read_file", path)["content"] == "old"
    assert_stale(call(ex, "write_file", path, content="lost"))


@pytest.mark.parametrize(("tool", "args"), MUTATIONS)
def test_change_during_snapshot_does_not_clobber_or_record(tmp_path, tool, args):
    path = tmp_path / "f"
    path.write_text("needle")
    tracker, record = Mock(), object()
    ex = ToolExecutor(work_dir=str(tmp_path), change_tracker=tracker, get_round_id=lambda: 1)
    assert call(ex, "read_file", path)["success"]

    def change_during_snapshot(*args):
        path.write_text("external change")
        return record

    tracker.track_write.side_effect = tracker.track_edit_result.side_effect = change_during_snapshot
    assert_stale(call(ex, tool, path, **args))
    tracker.discard.assert_called_once_with(record)
    assert path.read_text() == "external change"
