from __future__ import annotations

import asyncio
import datetime
import heapq
import os
import re
import subprocess
import threading
import time
import unicodedata
from collections import deque
from contextlib import asynccontextmanager
from pathlib import Path
from typing import AsyncGenerator, Callable, Iterable

from filelock import FileLock
from prompt_toolkit import PromptSession
from prompt_toolkit.application import get_app, run_in_terminal
from prompt_toolkit.buffer import CompletionState
from prompt_toolkit.completion import CompleteEvent, Completer, Completion, merge_completers
from prompt_toolkit.filters import Condition, is_searching
from prompt_toolkit.formatted_text.utils import fragment_list_width
from prompt_toolkit.utils import get_cwidth
from prompt_toolkit.key_binding import KeyBindings
from prompt_toolkit.keys import Keys
from prompt_toolkit.key_binding.bindings.search import accept_search
from prompt_toolkit.history import FileHistory
from prompt_toolkit.lexers import PygmentsLexer
from prompt_toolkit.auto_suggest import AutoSuggestFromHistory
from prompt_toolkit.styles import Style
from prompt_toolkit.validation import Validator, ValidationError
from pygments.lexers.markup import MarkdownLexer

from ene.models import model_icon
from ene.plan import format_plan_status
from ene.ui import ContextStatus
from ene.utils.io import sanitize_unicode


class SlashCommandCompleter(Completer):
    """Auto-complete slash commands when the input starts with ``/``.

    Triggers only while the buffer holds a single ``/word`` token (the
    dispatcher in the backend recognizes commands only at the very start
    of a message).  Each completion shows the command's help line as its
    meta text.
    """

    def __init__(self, commands: dict[str, str]):
        self._commands = commands

    def get_completions(self, document, complete_event):
        text = document.text_before_cursor
        if not re.fullmatch(r"/[\w-]*", text):
            return
        partial = text[1:].lower()
        matches = [name for name in self._commands if name.startswith(partial)]
        if matches == [partial]:
            return  # exact and unambiguous — let Enter submit directly
        for name in matches:
            yield Completion(
                text=f"/{name}",
                start_position=-len(text),
                display=f"/{name}",
                display_meta=self._commands[name],
            )


def _reference_query(text: str, marker: str) -> str | None:
    """Return the query after a word-start marker, including an empty query."""
    pos = text.rfind(marker)
    if pos < 0 or (pos and not text[pos - 1].isspace()):
        return None
    partial = text[pos + 1:]
    return None if any(c.isspace() for c in partial) else partial


_RUNTIME_ID = re.compile(r"[0-9a-f]{32}")
_TAIL_PART = re.compile(r"[^\s\w]*\w+")


def _reference_suffix(query: str, tail: str, fields: tuple[str, ...]) -> int:
    """Only consume whole word parts confirmed by the selected name, ID or path.

    Internal punctuation can belong to a path (le.txt); trailing punctuation
    and unrecognized prose belong to the draft. Keep in sync with the composer.
    """
    end = 0
    if query and tail and not tail[0].isspace():
        folded = tuple(field.casefold() for field in fields)
        while part := _TAIL_PART.match(tail, end):
            if not any((query + tail[:part.end()]).casefold() in field for field in folded):
                break
            end = part.end()
        if tail[end:end + 1] == "/" and any(
            field.endswith((query + tail[:end + 1]).casefold()) for field in folded
        ):
            end += 1
    return end


class _PeerCompletion(Completion):
    def __init__(self, peer_id: str, name: str, cwd: str, state: str, partial: str):
        super().__init__(
            text=f"#{peer_id}", start_position=-len(partial) - 1, display=f"#{name}",
            display_meta=f"{peer_id[:8]} · {state} · {cwd}",
        )
        self.fields = (name, cwd, peer_id) if peer_id.startswith(partial.lower()) else (name, cwd)

    def suffix(self, query: str, tail: str) -> int:
        # A complete address at the original caret need not belong to this row.
        address = re.match(r"[a-fA-F0-9]{32}\b", query + tail)
        if address and len(query) < address.end():
            return address.end() - len(query)
        return _reference_suffix(query, tail, self.fields)


class HashPeerCompleter(Completer):
    """Display names are searchable; only a full live address enters the draft."""

    _TTL = 5.0
    MAX_COMPLETIONS = 30

    def __init__(self, runtime_id: str):
        self._runtime_id = runtime_id
        self._choices: list[dict[str, str]] | None = None
        self._expires = 0.0
        self._lock = threading.Lock()

    def _refresh(self) -> None:
        from ene.peers import peer_choices

        # Prompt cancellation can leave the previous worker thread finishing.
        with self._lock:
            if time.monotonic() < self._expires:
                return
            try:
                self._choices = peer_choices(self._runtime_id)
            except OSError:
                self._choices = None  # Unavailable, not an answered empty directory.
            self._expires = time.monotonic() + self._TTL

    @staticmethod
    def query(document) -> str | None:
        query = _reference_query(document.text_before_cursor, "#")
        if query is None or _RUNTIME_ID.fullmatch(query.lower()):
            return None  # A selected address is complete. Let Enter submit.
        return query

    def answered(self) -> bool:
        return self._choices is not None and time.monotonic() < self._expires

    async def get_completions_async(self, document, complete_event):
        if self.query(document) is None:
            return
        if time.monotonic() >= self._expires:
            await asyncio.to_thread(self._refresh)
        for completion in self.get_completions(document, complete_event):
            yield completion

    def get_completions(self, document, complete_event):
        # Synchronous prompt_toolkit bindings must never access the registry.
        partial = self.query(document)
        if partial is None:
            return
        query = partial.casefold()
        count = 0
        for peer in self._choices or ():
            peer_id = peer.get("peer_id")
            if (
                not isinstance(peer_id, str) or not _RUNTIME_ID.fullmatch(peer_id)
                or peer_id == self._runtime_id
            ):
                continue
            cwd = peer["cwd"]
            name = peer["name"].strip() or Path(cwd).name or "Unnamed session"
            if query not in name.casefold() and not peer_id.startswith(query) and query not in cwd.casefold():
                continue
            yield _PeerCompletion(peer_id, name, cwd, peer["state"], partial)
            count += 1
            if count >= self.MAX_COMPLETIONS:
                return


class AtFileCompleter(Completer):
    """Auto-complete file paths when the user types ``@<partial_path>``.

    Only triggers when ``@`` appears at the start of a word (preceded by
    whitespace, beginning-of-line, etc.).  Directories are shown with a
    trailing ``/``.

    Matching strategy mirrors production coding agents (Claude Code /
    Codex CLI):

    * **Candidate index built once, cached in memory.** Every keystroke
      matches against the cached list instead of re-walking the disk, so
      latency is independent of repo size after the first build.  The
      candidate set is sourced from ``git`` (tracked + untracked, honoring
      ``.gitignore``) which is both fast and skips the bulky/ignored dirs
      that would otherwise dominate a raw filesystem walk.  Outside a git
      repo we fall back to a pruned filesystem walk.
    * **fzf-style fuzzy scorer.** A subsequence matcher rewards matches at
      path/word boundaries and consecutive runs, and matches the basename
      before the full path so ``@terminal`` surfaces
      ``ene/terminal.py`` at the top even in a deep tree.

    When a directory separator is present in *partial*, the completer uses
    exact-prefix listing for known directories and repo-wide fuzzy matching
    otherwise. This allows queries such as ``@agent/term`` to match
    ``ene/terminal.py``.
    """

    # Hard limit on completions shown
    MAX_COMPLETIONS = 30

    # Age after which a query triggers a background refresh (the stale
    # index still answers). Short enough to pick up new files during a
    # session, long enough to avoid rebuilding on every burst of keystrokes.
    _INDEX_TTL = 5.0

    # Cap on candidates held in memory. Guards pathological monorepos;
    # git enumeration is cheap so this is rarely hit in practice.
    _MAX_CANDIDATES = 200000

    # Directories skipped during the filesystem-fallback walk (used only
    # when not inside a git repo).
    _SKIP_DIRS: frozenset[str] = frozenset({
        ".git", ".hg", ".svn",
        "__pycache__", ".mypy_cache", ".pytest_cache", ".ruff_cache", ".tox",
        "node_modules", ".venv", "venv", ".env", ".eggs",
        ".ene",  # our own cache dir
    })

    def __init__(
        self, work_dir: str | Path | None = None, *, confine: bool = False,
    ) -> None:
        self._work_dir = Path(work_dir or os.getcwd()).resolve()
        # When set (the web hub), directory listing never leaves work_dir.
        self._confine = confine
        # Cached candidate index: list of (rel_path, is_dir), plus the
        # lowercased match keys ``(candidate, basename)`` aligned with it.
        # Both are swapped in together as one snapshot.
        self._state: tuple[list[tuple[str, bool]], list[tuple[str, str]]] = ([], [])
        self._index_built_at = 0.0
        self._refresh: threading.Thread | None = None
        self._refresh_lock = threading.Lock()
        # Last fuzzy query and the index positions it matched. A longer
        # query that extends it only rescans those (subsequence matches of
        # the longer query are a subset), so typing narrows incrementally.
        self._narrow: tuple[list, str, list[int]] | None = None

    # ------------------------------------------------------------------
    # Public entry-point
    # ------------------------------------------------------------------

    def get_completions(self, document, complete_event):
        partial = _reference_query(document.text_before_cursor, "@")
        if partial is None:
            return

        # Use classic prefix listing when the directory portion is exact.
        # Otherwise keep fuzzy-matching the whole path, including separators.
        has_sep = "/" in partial or "\\" in partial
        if has_sep:
            base_dir, prefix = self._split(partial)
            search_dir = self._work_dir / base_dir if base_dir else self._work_dir
            try:
                search_dir = search_dir.resolve()
            except (OSError, RuntimeError):
                return
            if search_dir.is_dir() and self._may_list(search_dir):
                yield from self._direct_completions(search_dir, base_dir, prefix, partial)
                return

        # Fuzzy-match against the cached, repo-wide index.
        # An empty query lists the top-level entries from the same index
        # so ignored/hidden noise (.git, .venv, ...) stays out.
        if not partial:
            yield from self._toplevel_completions(partial)
            return

        yield from self._fuzzy_completions(partial)

    # ------------------------------------------------------------------
    # Completion strategies
    # ------------------------------------------------------------------

    def _direct_completions(self, search_dir, base_dir, prefix, partial):
        """Classic prefix match inside a single directory."""
        try:
            entries = sorted(
                search_dir.iterdir(),
                key=lambda e: (not e.is_dir(), e.name.lower()),
            )
        except PermissionError:
            return

        for entry in entries:
            name = entry.name
            if not name.lower().startswith(prefix.lower()):
                continue
            yield self._make_completion(name, base_dir, partial, entry.is_dir())

    def _toplevel_completions(self, partial):
        """List top-level entries (dirs first, then files) from the cached
        index, so an empty ``@`` shows a clean listing without ignored or
        hidden noise."""
        seen: set[str] = set()
        entries: list[tuple[str, bool]] = []
        for rel, is_dir in self._get_index():
            top = rel.split("/", 1)[0]
            if top in seen:
                continue
            seen.add(top)
            entries.append((top, is_dir or "/" in rel))
        entries.sort(key=lambda e: (not e[1], e[0].lower()))
        for name, is_dir in entries[: self.MAX_COMPLETIONS]:
            yield self._make_completion(name, "", partial, is_dir)

    def _fuzzy_completions(self, partial):
        """Fuzzy-match *partial* against the cached repo-wide index."""
        for rel, is_dir in self.find(partial, self.MAX_COMPLETIONS):
            yield self._make_completion(rel, "", partial, is_dir)

    def find(self, query: str, limit: int | None = None) -> list[tuple[str, bool]]:
        """Return ``(rel_path, is_dir)`` pairs ranked by fuzzy match.

        The index is built once and reused across keystrokes (see
        :meth:`_get_index`). A C-level subsequence regex rejects
        non-matching candidates before the Python scorer runs, and a query
        extending the previous one only rescans the previous matches.
        Candidates are ranked with an fzf-style scorer that matches the
        basename first (falling back to the full path), so a short query
        finds a deeply-nested file.
        """
        pl = query.lower()
        index, keys = self._snapshot()
        narrow = self._narrow
        if narrow is not None and narrow[0] is index and pl.startswith(narrow[1]):
            positions: Iterable[int] = narrow[2]
        else:
            positions = range(len(index))
        if pl:
            matches = re.compile(".*?".join(map(re.escape, pl)), re.DOTALL).search
            positions = [i for i in positions if matches(keys[i][0])]
        else:
            positions = list(positions)
        self._narrow = (index, pl, positions)

        score_of = self._fuzzy_score
        scored: list[tuple[int, str, bool]] = []  # (score, rel_path, is_dir)
        for i in positions:
            rel, is_dir = index[i]
            candidate, base = keys[i]
            score = score_of(base, pl)
            if score > 0:
                score += 20  # prefer basename hits
            else:
                score = score_of(candidate, pl)
            if score <= 0:
                continue
            # Shallower paths and shorter names rank higher on ties.
            score -= rel.count("/")
            scored.append((score, rel, is_dir))

        # Sort: higher score first, then dirs first, then shorter path, then alpha
        key = lambda x: (-x[0], not x[2], len(x[1]), x[1].lower())
        if limit is not None and limit < len(scored):
            ranked = heapq.nsmallest(limit, scored, key=key)
        else:
            ranked = sorted(scored, key=key)
        return [(rel, is_dir) for _score, rel, is_dir in ranked[:limit]]

    def _may_list(self, directory: Path) -> bool:
        return not self._confine or directory == self._work_dir or self._work_dir in directory.parents

    # ------------------------------------------------------------------
    # Candidate index (built once, cached)
    # ------------------------------------------------------------------

    def _get_index(self) -> list[tuple[str, bool]]:
        """Return the cached (rel_path, is_dir) candidate list."""
        return self._snapshot()[0]

    def _snapshot(self) -> tuple[list[tuple[str, bool]], list[tuple[str, str]]]:
        """Return the cached index and its match keys.

        The first call builds synchronously. Afterwards an expired index
        is still served while a background thread rebuilds it, so a
        keystroke never waits on ``git ls-files`` or a filesystem walk.
        """
        if not self._index_built_at:
            with self._refresh_lock:
                refresh = self._refresh
            if refresh is not None:
                refresh.join()  # a warm-up build is already running
            if not self._index_built_at:
                self._rebuild()
        elif time.monotonic() - self._index_built_at >= self._INDEX_TTL:
            self.warm()
        return self._state

    def warm(self) -> None:
        """Rebuild the index in a background thread unless one is running."""
        with self._refresh_lock:
            if self._refresh is not None and self._refresh.is_alive():
                return
            self._refresh = threading.Thread(
                target=self._rebuild, name="ene-path-index", daemon=True
            )
            self._refresh.start()

    def _rebuild(self) -> None:
        index = self._build_index()
        keys = []
        for rel, is_dir in index:
            lowered = rel.lower()
            keys.append((f"{lowered}/" if is_dir else lowered, lowered.rsplit("/", 1)[-1]))
        self._state = (index, keys)
        self._index_built_at = time.monotonic()

    def _build_index(self) -> list[tuple[str, bool]]:
        index = self._git_index()
        if index is None:
            index = self._walk_index()
        return index[: self._MAX_CANDIDATES]

    def _git_index(self) -> list[tuple[str, bool]] | None:
        """Enumerate candidates via git (tracked + untracked, honoring
        ``.gitignore``).  Returns None when not inside a git repo or git
        is unavailable.

        Git lists files only, so parent directories are synthesized to
        keep directory completions working.
        """
        try:
            result = subprocess.run(
                ["git", "ls-files", "--cached", "--others", "--exclude-standard"],
                capture_output=True, text=True, cwd=str(self._work_dir), timeout=5,
            )
        except (FileNotFoundError, subprocess.TimeoutExpired, OSError):
            return None
        if result.returncode != 0:
            return None

        files: list[str] = []
        dirs: set[str] = set()
        for line in result.stdout.splitlines():
            rel = line.strip()
            if not rel:
                continue
            rel = rel.replace("\\", "/")
            files.append(rel)
            # Synthesize ancestor directories.
            parts = rel.split("/")
            for i in range(1, len(parts)):
                dirs.add("/".join(parts[:i]))

        index: list[tuple[str, bool]] = [(d, True) for d in dirs]
        index.extend((f, False) for f in files)
        return index

    def _walk_index(self) -> list[tuple[str, bool]]:
        """Filesystem fallback used outside a git repo: DFS walk pruning
        hidden and well-known bulky directories."""
        index: list[tuple[str, bool]] = []
        work_dir = str(self._work_dir)
        stack: list[str] = [work_dir]
        while stack and len(index) < self._MAX_CANDIDATES:
            current = stack.pop()
            try:
                it = os.scandir(current)
            except (PermissionError, OSError):
                continue
            with it:
                for entry in it:
                    name = entry.name
                    if name.startswith("."):
                        continue
                    try:
                        is_dir = entry.is_dir()
                    except OSError:
                        continue
                    if is_dir:
                        if name in self._SKIP_DIRS:
                            continue
                        stack.append(entry.path)
                    rel = os.path.relpath(entry.path, work_dir).replace(os.sep, "/")
                    index.append((rel, is_dir))
        return index


    # ------------------------------------------------------------------
    # Helpers
    # ------------------------------------------------------------------

    def _make_completion(
        self, name: str, base_dir: str, partial: str, is_dir: bool
    ) -> Completion:
        """Build a ``Completion`` object."""
        completed = f"{base_dir}/{name}" if base_dir else name
        completed = completed.replace("\\", "/")
        if is_dir:
            completed += "/"
        display = f"{name}/" if is_dir else name
        return Completion(
            text=f"@{completed}",
            start_position=-len(partial) - 1,  # back to the @
            display=display,
        )

    @staticmethod
    def _fuzzy_score(text: str, pattern: str) -> int:
        """fzf-style subsequence score of *pattern* against *text* (both
        lowercase). Returns 0 when *pattern* is not a subsequence.

        Rewards: exact/prefix match, matches at word/path boundaries
        (after ``/ _ - .`` or a start), and consecutive runs. Penalizes
        gaps. Higher is better.
        """
        if not pattern:
            return 1
        if text == pattern:
            return 1000
        if text.startswith(pattern):
            return 500

        start = text.find(pattern[0])
        if start < 0:
            return 0
        score = 0
        pi = 0
        size = len(pattern)
        prev_matched = False
        boundary_chars = "/_-. "
        for i in range(start, len(text)):
            if text[i] == pattern[pi]:
                bonus = 1
                if i == 0 or text[i - 1] in boundary_chars:
                    bonus += 8  # boundary match (word/path segment start)
                if prev_matched:
                    bonus += 5  # consecutive run
                score += bonus
                pi += 1
                if pi == size:
                    return score
                prev_matched = True
            else:
                prev_matched = False
        return 0  # not a subsequence

    @staticmethod
    def _split(path_str: str) -> tuple[str, str]:
        """Split *path_str* into ``(directory, prefix)``."""
        if not path_str:
            return "", ""
        path_str = path_str.replace("\\", "/")
        if path_str.endswith("/"):
            return path_str.rstrip("/"), ""
        if "/" not in path_str:
            return "", path_str
        *dirs, prefix = path_str.rsplit("/", 1)
        return "/".join(dirs), prefix


class MessageValidator(Validator):
    def __init__(
        self,
        has_pending: Callable[[], bool],
        can_submit_while_pending: Callable[[str], bool],
    ):
        self._has_pending = has_pending
        self._can_submit_while_pending = can_submit_while_pending

    def validate(self, document):
        text = document.text.strip()
        if not text:
            raise ValidationError(message="Please enter a message.")
        if self._has_pending() and not self._can_submit_while_pending(text):
            raise ValidationError(
                message="Another message is already pending; commands cannot be combined with it."
            )


class SharedFileHistory(FileHistory):
    """``FileHistory`` safe for multiple concurrent ``ene`` agents.
    """

    def __init__(self, filename):
        super().__init__(filename)
        self._lock = FileLock(f"{filename}.lock")

    def store_string(self, string: str) -> None:
        string = sanitize_unicode(string)
        payload = [f"\n# {datetime.datetime.now()}\n"]
        payload.extend(f"+{line}\n" for line in string.split("\n"))
        data = "".join(payload).encode("utf-8")
        with self._lock:
            with open(self.filename, "ab") as f:
                f.write(data)

    def load_history_strings(self) -> Iterable[str]:
        with self._lock:
            return super().load_history_strings()

    async def load(self) -> AsyncGenerator[str, None]:
        # prompt_toolkit calls load() before every prompt. Drop the cache so we
        # re-read entries appended by other agents since the last prompt.
        self._loaded = False
        self._loaded_strings = []
        async for item in super().load():
            yield item


class SessionDetach(EOFError):
    """The terminal detached while its persistent worker remains alive."""


class SessionKill(EOFError):
    """The terminal requested that its persistent worker stop."""


class SessionSwitch(EOFError):
    """The terminal requested a different persistent session."""


def _clip_lines(
    fragments: list[tuple[str, str]], width: int
) -> list[tuple[str, str]]:
    """Cut each line of *fragments* to *width* cells, ending a cut line with
    "…", so a long status never wraps onto a second terminal row."""
    lines = "".join(text for _, text in fragments).split("\n")
    if all(get_cwidth(line) <= width for line in lines):
        return fragments
    chars: list[tuple[str, str]] = []
    used = 0
    cut = False
    for style, text in fragments:
        for char in text:
            if char == "\n":
                used, cut = 0, False
            elif cut:
                continue
            elif used + get_cwidth(char) > width:
                # Drop trailing characters until the ellipsis fits.
                while chars and chars[-1][1] != "\n" and used + 1 > width:
                    used -= get_cwidth(chars.pop()[1])
                char, cut = "…", True
                used += 1
            else:
                used += get_cwidth(char)
            chars.append((style, char))
    clipped: list[tuple[str, str]] = []
    for style, char in chars:
        if clipped and clipped[-1][0] == style:
            clipped[-1] = (style, clipped[-1][1] + char)
        else:
            clipped.append((style, char))
    return clipped


def _justify(
    left: list[tuple[str, str]],
    candidates: list[list[tuple[str, str]]],
    width: int,
) -> list[tuple[str, str]]:
    """Put *left* and the first right-hand candidate that fits on one line,
    the right flush with the edge. When none fits beside *left*, the line
    keeps *left* alone; without *left*, the first candidate that fits."""
    used = fragment_list_width(left)
    for right in candidates:
        gap = width - used - fragment_list_width(right)
        if not left and gap >= 0:
            return list(right)
        if gap >= 2:
            return [*left, ("", " " * gap), *right]
    if not left:
        return list(candidates[-1]) if candidates else []
    return list(left)


class TerminalInput:
    TITLE_ANIMATION_INTERVAL = 0.7
    TITLE_ANIMATION_FRAMES = ("◐", "◑")

    def __init__(
        self,
        history_path: str | Path | None = None,
        prompt_label: str = "> ",
        work_dir: str | Path | None = None,
        commands: dict[str, str] | None = None,
        system_message: Callable[[str], None] = print,
        persistent: bool = False,
        title_name: str = "",
        session_label: str = "",
        peer_runtime_id: str = "",
    ):
        self._prompt_label = prompt_label
        self._system_message = system_message
        self._persistent = persistent
        self._editor_drafts: deque[str] = deque(maxlen=1)
        self._last_ctrl_c = 0.0  # timestamp of last Ctrl+C on an empty buffer
        self._busy = False
        self._status: list[tuple[str, str]] = []
        self._context_status: ContextStatus | None = None
        self._process_status = ""
        self._plan_status = ""
        self._session_label = self._clean_title_name(session_label) if session_label else ""
        self._status_lock = threading.Lock()
        self._cancel: Callable[[], None] | None = None
        self._pending_text: Callable[[], str | None] | None = None
        self._edit_pending: Callable[[], str | None] | None = None
        self._can_submit_while_pending: Callable[[str], bool] | None = None
        fallback_title = Path(work_dir).name if work_dir else "session"
        self._title_name = self._clean_title_name(title_name or fallback_title)
        self._title_condition = threading.Condition()
        self._title_generation = 0
        self._title_frame = 1
        self._title_closed = False
        self.style = Style.from_dict({
            "prompt": "bold ansiyellow",
            "prompt.busy": "bold ansicyan",
            "status.model": "bold ansiyellow",
            "status.spinner": "bold ansigreen",
            "status.text": "#949494",
            "status.detail": "ansibrightblack",
            "status.model_name": "#949494",
            "status.rate": "ansibrightblack",
            "status.pending": "ansimagenta",
            "status.process": "ansibrightblack",
            "status.plan": "ansiblue",
            "status.progress": "ansicyan",
            "status.context.low": "ansicyan",
            "status.context.medium": "ansiyellow",
            "status.context.high": "ansired",
            "status.track": "ansibrightblack",
            "separator": "ansibrightblack",
            "separator.busy": "ansicyan",
            "": "ansiyellow",
        })

        completers: list[Completer] = [SlashCommandCompleter(commands)] if commands else []
        completers.append(AtFileCompleter(work_dir))
        self._peers = HashPeerCompleter(peer_runtime_id) if _RUNTIME_ID.fullmatch(peer_runtime_id) else None
        if self._peers:
            completers.append(self._peers)
        self.history = SharedFileHistory(str(history_path)) if history_path else None
        self._session = PromptSession(
            multiline=True,
            style=self.style,
            history=self.history,
            auto_suggest=AutoSuggestFromHistory(),
            key_bindings=self._create_keybindings(),
            # Synchronize near the visible lines instead of reparsing the whole
            # multiline buffer on every keystroke.
            lexer=PygmentsLexer(MarkdownLexer, sync_from_start=False),
            validator=MessageValidator(
                self._has_pending, self._allows_submission_while_pending
            ),
            validate_while_typing=False,
            completer=merge_completers(completers),
            erase_when_done=True,
        )
        self._title_thread: threading.Thread | None = None
        self._schedule_title("✓", expected_busy=False)

    @staticmethod
    def _clean_title_name(name: str) -> str:
        """Keep terminal titles single-line and free of control sequences."""
        cleaned = "".join(
            " " if char.isspace() else char
            for char in str(name)
            if not unicodedata.category(char).startswith("C") or char.isspace()
        )
        return " ".join(cleaned.split())[:80] or "session"

    def _schedule_title(
        self, marker: str | None, *, expected_busy: bool | None = None
    ) -> None:
        """Write the latest title through prompt_toolkit's platform output."""
        with self._title_condition:
            if expected_busy is not None and self._busy != expected_busy:
                return
            self._title_generation += 1
            generation = self._title_generation
            title = f"{marker} ene {self._title_name}" if marker else None

        def write() -> None:
            with self._title_condition:
                if generation != self._title_generation:
                    return
            try:
                output = self._session.app.output
                if title is None:
                    output.clear_title()
                else:
                    output.set_title(title)
                output.flush()
            except Exception:
                pass  # Terminal titles are best-effort display metadata.

        app = getattr(self._session, "app", None)
        loop = getattr(app, "loop", None)
        if app is not None and app.is_running and loop is not None:
            loop.call_soon_threadsafe(write)
        else:
            write()

    def _animate_title(self) -> None:
        while True:
            with self._title_condition:
                while not self._busy and not self._title_closed:
                    self._title_condition.wait()
                if self._title_closed:
                    return
                self._title_condition.wait(self.TITLE_ANIMATION_INTERVAL)
                if self._title_closed:
                    return
                if not self._busy:
                    continue
                marker = self.TITLE_ANIMATION_FRAMES[self._title_frame]
                self._title_frame = (
                    self._title_frame + 1
                ) % len(self.TITLE_ANIMATION_FRAMES)
            self._schedule_title(marker, expected_busy=True)

    @staticmethod
    def _visual_cursor_positions(event):
        """Return rendered cursor positions grouped by visual row.

        prompt_toolkit's Buffer navigation only knows newline-delimited lines,
        not lines soft-wrapped by the Window.  The Window's last render is the
        source of truth for translating those visual rows back to the buffer.
        """
        app = getattr(event, "app", None)
        layout = getattr(app, "layout", None)
        if layout is None:
            return None
        control = layout.current_control
        window = layout.current_window
        info = window.render_info
        get_processed_line = getattr(control, "_last_get_processed_line", None)
        rowcol_to_yx = getattr(info, "_rowcol_to_yx", None)
        if get_processed_line is None or not rowcol_to_yx:
            return None

        buf = event.current_buffer
        document = buf.document
        positions: dict[int, list[tuple[int, int]]] = {}
        for (row, display_col), (y, x) in rowcol_to_yx.items():
            if row >= document.line_count:
                continue
            processed = get_processed_line(row)
            source_col = processed.display_to_source(display_col)
            if not 0 <= source_col <= len(document.lines[row]):
                continue
            # Exclude prompt and suggestion characters inserted by processors.
            if processed.source_to_display(source_col) != display_col:
                continue
            index = document.translate_row_col_to_index(row, source_col)
            positions.setdefault(y, []).append((x, index))

        row = document.cursor_position_row
        col = document.cursor_position_col
        display_col = get_processed_line(row).source_to_display(col)
        current = rowcol_to_yx.get((row, display_col))
        if current is None:
            return None
        return positions, current

    def _move_visual_vertical(self, event, direction: int) -> bool:
        visual = self._visual_cursor_positions(event)
        if visual is None:
            return False
        positions, (current_y, current_x) = visual
        target = positions.get(current_y + direction * event.arg)
        if not target:
            return False

        buf = event.current_buffer
        preferred_x = buf.preferred_column
        if preferred_x is None:
            preferred_x = current_x
        _, index = min(target, key=lambda item: (abs(item[0] - preferred_x), item[0]))
        buf.cursor_position = index
        buf.preferred_column = preferred_x
        return True

    def _move_visual_boundary(self, event, *, end: bool) -> bool:
        visual = self._visual_cursor_positions(event)
        if visual is None:
            return False
        positions, (current_y, _) = visual
        current = positions.get(current_y)
        if not current:
            return False

        buf = event.current_buffer
        indexes = [index for _, index in current]
        index = max(indexes) if end else min(indexes)
        if end and index < len(buf.text) and buf.text[index] != "\n":
            # Cursor positions are rendered before their character.  At a soft
            # wrap, the position after the final visible character is mapped
            # to the beginning of the following visual row.
            index += 1
        buf.cursor_position = index
        return True

    def _create_keybindings(self) -> KeyBindings:
        kb = KeyBindings()

        peers = getattr(self, "_peers", None)

        def after_escape(event):
            return [key.key for key in event.previous_key_sequence] == [Keys.Escape]

        def original(buf):
            return buf.complete_state.original_document if buf.complete_state else buf.document

        def apply(buf, completion):
            # A browsed PTK row is a preview; match the tail at the original caret.
            doc = original(buf)
            suffix = 0
            if completion.text.startswith(("@", "#")):
                query = doc.text_before_cursor[completion.start_position:][1:]
                if isinstance(completion, _PeerCompletion):
                    suffix = completion.suffix(query, doc.text_after_cursor)
                else:
                    suffix = _reference_suffix(query.replace("\\", "/"), doc.text_after_cursor.replace("\\", "/"), (completion.text[1:],))
            buf.apply_completion(completion)
            if suffix:
                buf.delete(count=suffix)

        @kb.add("enter", filter=~is_searching)
        def _(event):
            buf = event.current_buffer
            state = buf.complete_state
            doc = original(buf)
            if state and state.completions:
                row = state.current_completion or state.completions[0]
                if state.current_completion or not (row.text.startswith(("#", "@")) and row.start_position == -1):
                    apply(buf, row)
                    return
            elif peers and peers.query(doc) and not after_escape(event):
                # A fast Enter may precede even PTK's empty loading state.
                # Never send a partial address while discovery is outstanding.
                if not peers.answered():
                    if not state:
                        buf.start_completion()
                    return
                row = next(peers.get_completions(doc, None), None)
                if row:
                    apply(buf, row)
                    return
            buf.cancel_completion()
            buf.validate_and_handle()

        @Condition
        def reference_tab():
            doc = original(get_app().current_buffer)
            return bool(peers and peers.query(doc) is not None) or (
                bool(doc.text_after_cursor[:1].strip()) and _reference_query(doc.text_before_cursor, "@") is not None
            )

        @kb.add("tab", filter=reference_tab & ~is_searching)
        def _(event):
            buf = event.current_buffer
            state = buf.complete_state
            if state and state.completions:
                apply(buf, state.current_completion or state.completions[0])
                return
            # With a closed menu PTK's default Tab inserts the common suffix
            # directly, bypassing apply_completion and duplicating the tail.
            # This state also cancels our deferred pick on edit, move or Esc.
            doc = buf.document
            pending = buf.complete_state = CompletionState(doc)

            async def pick_first():
                async for row in buf.completer.get_completions_async(doc, CompleteEvent(completion_requested=True)):
                    if buf.complete_state is pending:
                        apply(buf, row)
                    break
                if buf.complete_state is pending:
                    buf.cancel_completion()

            event.app.create_background_task(pick_first())

        @kb.add("escape", "enter", filter=~is_searching)
        def _(event):
            event.current_buffer.insert_text("\n")

        # CSI-u encodes Command (Super) as modifier 9. Terminals that intercept
        # Command shortcuts must instead map them to the corresponding Ctrl key.
        @kb.add("escape", *"[122;9u", filter=~is_searching, save_before=lambda event: False)
        @kb.add("c-z", filter=~is_searching, save_before=lambda event: False)
        def _(event):
            event.current_buffer.undo()

        @kb.add("c-c", filter=~is_searching)
        def _(event):
            buf = event.current_buffer
            if buf.text:
                # Clear a draft before cancelling, even while the agent is busy.
                buf.reset()
                self._last_ctrl_c = 0.0
                return
            if self._busy:
                if self._cancel is not None:
                    self._cancel()
                return
            # Empty prompt: arm on first press, quit on a second within 1s.
            now = time.monotonic()
            if self._last_ctrl_c and now - self._last_ctrl_c < 1.0:
                exception = SessionKill if getattr(self, "_persistent", False) else EOFError
                event.app.exit(exception=exception)
            else:
                self._last_ctrl_c = now
                run_in_terminal(
                    lambda: self._system_message("press Ctrl+C again to exit")
                )

        @kb.add("escape", filter=~is_searching)
        def _(event):
            buf = event.current_buffer
            if buf.complete_state or (peers and peers.query(buf.document) and not peers.answered() and not after_escape(event)):
                buf.cancel_completion()
            elif self._busy and self._cancel is not None:
                self._cancel()

        if getattr(self, "_persistent", False):
            @kb.add("c-d", filter=~is_searching)
            def _(event):
                event.app.exit(exception=SessionDetach)

            @kb.add("c-k", filter=~is_searching)
            def _(event):
                event.app.exit(exception=SessionKill)

            @kb.add("c-s", filter=~is_searching)
            def _(event):
                event.app.exit(exception=SessionSwitch)

        @kb.add("up", filter=~is_searching)
        def _(event):
            pending = (
                self._pending_text()
                if self._pending_text is not None
                else None
            )
            if pending is not None and not event.current_buffer.text:
                text = self._edit_pending() if self._edit_pending is not None else None
                if text is not None:
                    event.current_buffer.text = text
                    event.current_buffer.cursor_position = len(text)
                return
            buf = event.current_buffer
            if buf.complete_state is not None or not self._move_visual_vertical(event, -1):
                buf.auto_up(count=event.arg)

        @kb.add("down", filter=~is_searching)
        def _(event):
            buf = event.current_buffer
            if buf.complete_state is not None or not self._move_visual_vertical(event, 1):
                buf.auto_down(count=event.arg)

        @kb.add("home", filter=~is_searching)
        def _(event):
            buf = event.current_buffer
            if not self._move_visual_boundary(event, end=False):
                buf.cursor_position += buf.document.get_start_of_line_position()

        @kb.add("end", filter=~is_searching)
        def _(event):
            buf = event.current_buffer
            if not self._move_visual_boundary(event, end=True):
                buf.cursor_position += buf.document.get_end_of_line_position()

        @kb.add("tab", filter=is_searching)
        def _(event):
            accept_search.call(event)

        return kb

    def _has_pending(self) -> bool:
        return bool(
            self._pending_text is not None and self._pending_text() is not None
        )

    def _allows_submission_while_pending(self, text: str) -> bool:
        return bool(
            self._can_submit_while_pending is not None
            and self._can_submit_while_pending(text)
        )

    def _message(self):
        pending = self._pending_text() if self._pending_text is not None else None
        with self._status_lock:
            activity = list(self._status)
            context_status = getattr(self, "_context_status", None)
            process_status = self._process_status
            plan_status = getattr(self, "_plan_status", "")
            session_label = self._session_label
        width = max(1, self._session.app.output.get_size().columns - 1)

        # Left: model and what is happening now. Right: context usage, session.
        if self._busy and not activity:
            activity = [
                ("class:status.spinner", "⠋ "),
                ("class:status.text", "Working..."),
            ]
        process_lines = process_status.split("\n") if process_status else []
        if process_lines:
            process_fragment = ("class:status.process", process_lines[0])
            activity = [*activity, ("", " · "), process_fragment] if activity else [process_fragment]
        if context_status is not None and context_status.model:
            # The marker and the name it stands for stay together, first.
            model = [
                ("class:status.model", f"{model_icon(context_status.model)} "),
                ("class:status.model_name", context_status.model),
            ]
            activity = [*model, ("", " · "), *activity] if activity else model

        # Right-hand forms, most detailed first; the first that fits is used.
        has_context = any(style.startswith("class:status.context.") for style, _ in activity)
        contexts: list[list[tuple[str, str]]] = [[]]
        if context_status is not None and not has_context:
            contexts = [
                context_status.prompt_fragments(),
                context_status.prompt_fragments(compact=True),
            ]
        candidates = []
        for context in contexts:
            if session_label:
                session_fragment = ("class:status.detail", session_label)
                candidates.append([*context, ("", " · "), session_fragment] if context else [session_fragment])
            if context:
                candidates.append(context)
        status = _justify(activity, candidates, width)
        for line in process_lines[1:]:
            status.append(("class:status.process", f"\n{line}"))
        if plan_status:
            if status:
                status.append(("class:status.plan", f"\n{plan_status}"))
            else:
                status = [("class:status.plan", plan_status)]
        if pending is not None:
            preview = pending.replace("\n", " ")
            if len(preview) > 20:
                preview = preview[:20] + "..."
            label = f"pending: {preview} · runs next"
            if status:
                status.append(("class:status.pending", f"\n{label}"))
            else:
                status = [("class:status.pending", label)]
        status = _clip_lines(status, width)
        separator = (
            "class:separator.busy" if self._busy else "class:separator",
            "─" * width,
        )
        prompt = [
            separator,
            ("", "\n"),
            (
                "class:prompt.busy" if self._busy else "class:prompt",
                self._prompt_label,
            ),
        ]
        if status:
            return [separator, ("", "\n"), *status, ("", "\n"), *prompt]
        return prompt

    def set_runtime_state(
        self,
        *,
        cancel: Callable[[], None],
        pending_text: Callable[[], str | None],
        edit_pending: Callable[[], str | None],
        can_submit_while_pending: Callable[[str], bool] | None = None,
    ) -> None:
        self._cancel = cancel
        self._pending_text = pending_text
        self._edit_pending = edit_pending
        self._can_submit_while_pending = can_submit_while_pending

    def set_busy(self, busy: bool) -> None:
        with self._title_condition:
            changed = self._busy != busy
            self._busy = busy
            if busy and changed:
                self._title_frame = 1
            if busy and self._title_thread is None:
                self._title_thread = threading.Thread(
                    target=self._animate_title,
                    name="ene-terminal-title",
                    daemon=True,
                )
                self._title_thread.start()
            if changed:
                self._title_condition.notify_all()
        if changed:
            marker = self.TITLE_ANIMATION_FRAMES[0] if busy else "✓"
            self._schedule_title(marker, expected_busy=busy)
        app = self._session.app
        if app.is_running:
            app.invalidate()

    def set_title_name(self, name: str) -> None:
        with self._title_condition:
            self._title_name = self._clean_title_name(name)
            busy = self._busy
        marker = self.TITLE_ANIMATION_FRAMES[0] if busy else "✓"
        self._schedule_title(marker, expected_busy=busy)

    def close_title(self) -> None:
        """Stop title animation and return title ownership to the shell."""
        with self._title_condition:
            if self._title_closed:
                return
            self._title_closed = True
            self._busy = False
            self._title_condition.notify_all()
        if self._title_thread is not None:
            self._title_thread.join(timeout=1.0)
        self._schedule_title(None)

    def set_status(self, status: list[tuple[str, str]] | None) -> None:
        with self._status_lock:
            self._status = status or []
        app = self._session.app
        if app.is_running:
            app.invalidate()

    def set_context_status(self, status: ContextStatus) -> None:
        with self._status_lock:
            self._context_status = status
        app = self._session.app
        if app.is_running:
            app.invalidate()

    def set_session_label(self, label: str) -> None:
        with self._status_lock:
            self._session_label = self._clean_title_name(label) if label else ""
        app = self._session.app
        if app.is_running:
            app.invalidate()

    def set_process_status(self, status: str) -> None:
        with self._status_lock:
            self._process_status = status
        app = self._session.app
        if app.is_running:
            app.invalidate()

    def set_plan(self, plan: list[dict[str, str]]) -> None:
        """Show unfinished plan progress as its own status line."""
        with self._status_lock:
            self._plan_status = format_plan_status(plan)
        app = self._session.app
        if app.is_running:
            app.invalidate()

    def restore_draft(self, text: str) -> None:
        """Restore on the editor thread, even if replay precedes the first prompt."""
        self._editor_drafts.append(text)
        loop = self.app.loop
        if loop is not None and self.app.is_running:
            loop.call_soon_threadsafe(self._apply_draft)

    def _apply_draft(self) -> None:
        if self._editor_drafts:
            text = self._editor_drafts.pop()
            buffer = self._session.default_buffer
            buffer.text = text
            buffer.cursor_position = len(text)

    def prompt(
        self,
        default: str = "",
        *,
        pre_run: Callable[[], None] | None = None,
    ) -> str:
        """Read a line of input from the terminal.

        Raises:
            KeyboardInterrupt: When the user presses Ctrl+C.
            EOFError: When the user presses Ctrl+D (end of input).
        """
        def on_open() -> None:
            self._apply_draft()
            if pre_run is not None:
                pre_run()

        return self._session.prompt(self._message, default=default, pre_run=on_open)

    async def prompt_async(self, default: str = "") -> str:
        """Read input without moving prompt_toolkit off the main thread."""
        return await self._session.prompt_async(self._message, default=default)

    def clear_screen(self) -> None:
        """Clear terminal history while the prompt application is stopped."""
        output = self._session.app.output
        output.write_raw("\033[3J\033[2J\033[H")
        output.flush()

    @property
    def app(self):
        return self._session.app

    @property
    def text(self) -> str:
        return self._session.default_buffer.text


class PromptDriver:
    """Own the one prompt task a terminal session may have at a time.

    ``PromptSession`` reuses a single prompt_toolkit ``Application``, so starting
    a second prompt while one is alive raises "Application is already running".
    Suspending the editor to ask something else (a rewind picker, a session
    picker) therefore has to stop the current prompt, ask, and start the next one
    as one indivisible step: a browser or Escape answer resolves the prompt
    broker from another thread, which returns to the caller *before* this loop
    has finished tearing the editor down, so back-to-back asks used to overlap.
    """

    def __init__(self, terminal: TerminalInput):
        self.terminal = terminal
        self.task: asyncio.Task | None = None
        self.suspended = False
        self._lock = asyncio.Lock()
        self._resumed = asyncio.Event()
        self._resumed.set()

    def start(self, default: str = "") -> None:
        """Begin a prompt; the previous one must already have finished."""
        if self.task is not None and not self.task.done():
            raise RuntimeError("A terminal prompt is already running")
        self.task = asyncio.create_task(self.terminal.prompt_async(default))

    async def stop(self) -> None:
        """Cancel the live prompt and wait for its application to shut down."""
        task, self.task = self.task, None
        if task is None:
            return
        task.cancel()
        try:
            await task
        except (asyncio.CancelledError, EOFError, KeyboardInterrupt):
            pass

    async def restart(self, default: str = "") -> None:
        """Replace a finished prompt with the next one."""
        async with self._lock:
            await self.stop()
            self.start(default)

    async def reset_timeline(self) -> None:
        """Clear terminal history before reopening the editor."""
        async with self.paused():
            self.terminal.clear_screen()

    @asynccontextmanager
    async def paused(self) -> AsyncGenerator[None, None]:
        """Hold the editor closed for the body, then reopen it with its draft."""
        async with self._lock:
            self.suspended = True
            self._resumed.clear()
            draft = self.terminal.text
            await self.stop()
            try:
                yield
            finally:
                self.start(draft)
                self.suspended = False
                self._resumed.set()

    async def wait_resumed(self) -> None:
        await self._resumed.wait()
