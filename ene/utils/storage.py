"""Inspect and clean project-local ene storage."""

import os
import shutil
import stat
from collections.abc import Collection
from dataclasses import dataclass
from pathlib import Path

from .paths import ENE_DIR_NAME, ENE_GITIGNORE_NAME
from .presence import has_live_agents

# New storage types are retained until explicitly classified as disposable.
DEFAULT_CLEAN_ENTRIES = frozenset({"cache", "pdf-cache", "tool-results"})


@dataclass(frozen=True)
class StorageEntry:
    name: str
    path: Path
    size: int
    is_dir: bool

    @property
    def git_protected(self) -> bool:
        return self.name == "worktrees" or _contains_git(self.path)

    @property
    def default_clean(self) -> bool:
        return (
            self.name in DEFAULT_CLEAN_ENTRIES
            and self.is_dir
            and not self.git_protected
            and not (self.name == "tool-results" and has_live_agents(self.path.parent))
        )


def ene_storage_dir(cwd: str | Path | None = None) -> Path:
    # Inspection and dry runs must not create .ene or rewrite its .gitignore.
    return (Path(cwd) if cwd else Path.cwd()) / ENE_DIR_NAME


def _contains_git(path: Path) -> bool:
    """Protect linked worktrees (.git file) and ordinary checkouts alike."""
    if path.name == ".git":
        return True
    if path.is_symlink() or not path.is_dir():
        return False
    with os.scandir(path) as children:
        for child in children:
            if child.name == ".git" or (
                child.is_dir(follow_symlinks=False) and _contains_git(Path(child.path))
            ):
                return True
    return False


def allocated_size(path: Path) -> int:
    """Return allocated bytes without following symbolic links."""
    info = path.lstat()
    size = getattr(info, "st_blocks", 0) * 512 or info.st_size
    if not stat.S_ISDIR(info.st_mode):
        return size

    with os.scandir(path) as children:
        return size + sum(allocated_size(Path(child.path)) for child in children)


def storage_entries(
    cwd: str | Path | None = None, *, names: Collection[str] | None = None,
) -> list[StorageEntry]:
    root = ene_storage_dir(cwd)
    if root.is_symlink():
        raise ValueError(f"Refusing to follow storage symlink: {root}")
    if not root.exists():
        return []
    return [
        StorageEntry(
            name=path.name,
            path=path,
            size=allocated_size(path),
            is_dir=not path.is_symlink() and path.is_dir(),
        )
        for path in sorted(root.iterdir(), key=lambda path: path.name)
        if path.name != ENE_GITIGNORE_NAME and (names is None or path.name in names)
    ]


def cleanable_entries(cwd: str | Path | None = None) -> list[StorageEntry]:
    """Return entries removed by a default clean without scanning other trees."""
    candidates = storage_entries(cwd, names=DEFAULT_CLEAN_ENTRIES)
    return [entry for entry in candidates if entry.default_clean]


def _check_removal(entry: StorageEntry) -> None:
    if entry.path.parent.is_symlink():
        raise ValueError(f"Refusing to follow storage symlink: {entry.path.parent}")
    if entry.git_protected:
        raise ValueError(
            f"Refusing to clean {entry.name}: protected Git data. "
            "Manage worktrees with git worktree."
        )


def clean_storage(
    cwd: str | Path | None = None,
    entries: list[StorageEntry] | None = None,
    *,
    dry_run: bool = False,
) -> int:
    """Check the whole selection before deleting anything, and return its size."""
    if entries is None:
        entries = cleanable_entries(cwd)
    entries = [entry for entry in entries if entry.name != ENE_GITIGNORE_NAME]
    if dry_run or len(entries) > 1:
        for entry in entries:
            _check_removal(entry)
    if not dry_run:
        for entry in entries:
            # A checkout may have appeared while removing an earlier entry.
            _check_removal(entry)
            if entry.is_dir:
                shutil.rmtree(entry.path)
            else:
                entry.path.unlink()
    return sum(entry.size for entry in entries)


def format_size(size: int) -> str:
    value = float(size)
    for unit in ("B", "KiB", "MiB", "GiB", "TiB"):
        if value < 1024 or unit == "TiB":
            return f"{value:.0f} {unit}" if unit == "B" else f"{value:.1f} {unit}"
        value /= 1024
    raise AssertionError("unreachable")
