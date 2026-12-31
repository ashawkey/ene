"""Gitignore-aware glob and grep tools."""

from collections import deque
import json
import locale
import os
import queue
import shutil
import subprocess
import threading
import time
from pathlib import Path
from typing import Any

import pathspec

# pathspec >=1.0 deprecated "gitwildmatch" in favor of "gitignore", while
# pathspec 0.x deprecated "gitignore" in favor of "gitwildmatch".
GITIGNORE_PATTERN = (
    "gitignore" if hasattr(pathspec.patterns, "gitignore") else "gitwildmatch"
)

from ene.utils.process import windows_hidden_process_kwargs

from .constants import (
    GLOB_TIMEOUT_SECONDS,
    GREP_TIMEOUT_SECONDS,
    MAX_GLOB_RESULTS,
    MAX_GREP_MATCHES,
    MAX_TOOL_OUTPUT_CHARS,
    SKIP_DIRS as _SKIP_DIRS,
)
from .process_util import _terminate_process


def _decode_bytes(b: bytes | None) -> str:
    """Decode subprocess output bytes using the preferred locale encoding."""
    if not b:
        return ""
    encoding = locale.getpreferredencoding()
    try:
        return b.decode(encoding)
    except UnicodeDecodeError:
        return b.decode("utf-8", errors="replace")


def _build_search_result(
    matches: list,
    truncated: bool,
    guidance: str,
    *,
    extra: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Build a search result, dropping trailing matches until it fits."""

    def build(count: int, truncated: bool, reason: str | None) -> dict[str, Any]:
        result: dict[str, Any] = {
            "matches": matches[:count],
            "count": count,
            "truncated": truncated,
            "success": True,
        }
        if extra:
            result.update(extra)
        if truncated:
            result["truncation_reason"] = reason
            result["guidance"] = guidance
        return result

    def fits(result: dict[str, Any]) -> bool:
        return len(json.dumps(result, indent=2)) <= MAX_TOOL_OUTPUT_CHARS

    result = build(len(matches), truncated, "item cap" if truncated else None)
    if fits(result):
        return result
    # Binary search for the longest prefix that fits, instead of re-serializing
    # the whole result after every single dropped match.
    low, high = 0, len(matches) - 1
    while low < high:
        middle = (low + high + 1) // 2
        if fits(build(middle, True, "character cap")):
            low = middle
        else:
            high = middle - 1
    return build(low, True, "character cap")


class SearchToolsMixin:
    def _glob_files(self, pattern: str, base_dir: str | None = None, recursive: bool = True, include_ignored: bool = False) -> dict[str, Any]:
        """Find files matching a glob pattern (gitignore-aware)."""
        base = self._resolve_path(base_dir or ".")
        if not base.is_dir():
            return {"error": f"Not a directory: {base}", "success": False}
        if not recursive:
            if "**" in pattern:
                return {
                    "error": "recursive=False but pattern contains '**'. "
                    "Use recursive=True for recursive globbing, or remove '**' for a flat search.",
                    "success": False,
                }
            return self._glob_flat(pattern, base, include_ignored)
        if not shutil.which("rg"):
            return {
                "error": "glob_files requires ripgrep (rg). Install ripgrep and retry.",
                "success": False,
            }
        return self._glob_ripgrep(pattern, base, include_ignored)

    def _glob_spec(self, pattern: str) -> pathspec.PathSpec:
        if pattern.startswith("!"):
            pattern = "\\" + pattern
        return pathspec.PathSpec.from_lines(GITIGNORE_PATTERN, [pattern])

    def _glob_result(self, matches: list[str], truncated: bool) -> dict[str, Any]:
        matches.sort()
        return _build_search_result(
            matches,
            truncated,
            "Use a narrower glob pattern or base_dir.",
        )

    def _glob_flat(self, pattern: str, base: Path, include_ignored: bool) -> dict[str, Any]:
        ignore_spec = None
        if not include_ignored:
            try:
                lines = (base / ".gitignore").read_text(
                    encoding="utf-8", errors="ignore"
                ).splitlines()
            except OSError:
                lines = []
            ignore_spec = pathspec.PathSpec.from_lines(GITIGNORE_PATTERN, lines)

        spec = self._glob_spec(pattern)
        matches = []
        truncated = False
        deadline = time.monotonic() + GLOB_TIMEOUT_SECONDS
        try:
            entries = os.scandir(base)
        except OSError as e:
            return {"error": f"Cannot scan directory: {e}", "success": False}
        with entries:
            for entry in entries:
                if self.cancellation is not None and self.cancellation.cancelled:
                    return {"error": "Glob search interrupted.", "success": False, "interrupted": True}
                if time.monotonic() >= deadline:
                    return {
                        "error": f"Glob search timed out after {GLOB_TIMEOUT_SECONDS}s. Use a narrower pattern or base_dir.",
                        "success": False,
                    }
                if entry.name in _SKIP_DIRS:
                    continue
                try:
                    if not entry.is_file(follow_symlinks=True):
                        continue
                except OSError:
                    continue
                if ignore_spec is not None and ignore_spec.match_file(entry.name):
                    continue
                if not spec.match_file(entry.name):
                    continue
                if len(matches) >= MAX_GLOB_RESULTS:
                    truncated = True
                    break
                matches.append(entry.name)
        return self._glob_result(matches, truncated)

    def _glob_ripgrep(self, pattern: str, base: Path, include_ignored: bool) -> dict[str, Any]:
        # --no-require-git: outside a git repository rg ignores .gitignore
        # entirely, which would contradict this tool's gitignore-aware contract.
        # Parent .gitignore files still apply, matching grep_files.
        cmd = ["rg", "--files", "--null", "--hidden", "--no-require-git"]
        if include_ignored:
            cmd.append("--no-ignore")
        for directory in _SKIP_DIRS:
            cmd.extend(["--glob", f"!**/{directory}/**"])
        match_spec = self._glob_spec(pattern)

        process_kwargs = (
            windows_hidden_process_kwargs(subprocess.CREATE_NEW_PROCESS_GROUP)
            if os.name == "nt"
            else {"start_new_session": True}
        )
        try:
            proc = subprocess.Popen(
                cmd,
                cwd=base,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                **process_kwargs,
            )
        except FileNotFoundError:
            return {
                "error": "glob_files requires ripgrep (rg). Install ripgrep and retry.",
                "success": False,
            }

        output: queue.Queue[str | None] = queue.Queue(maxsize=256)
        stop_reader = threading.Event()

        def emit(value: str | None) -> bool:
            while not stop_reader.is_set():
                try:
                    output.put(value, timeout=0.05)
                    return True
                except queue.Full:
                    pass
            return False

        def read_stdout() -> None:
            pending = b""
            while not stop_reader.is_set():
                chunk = proc.stdout.read(8192)
                if not chunk:
                    break
                fields = (pending + chunk).split(b"\0")
                pending = fields.pop()
                for field in fields:
                    if not emit(os.fsdecode(field)):
                        return
            if pending:
                emit(os.fsdecode(pending))
            emit(None)

        stderr_parts: list[bytes] = []
        stderr_size = 0

        def read_stderr() -> None:
            nonlocal stderr_size
            while chunk := proc.stderr.read(8192):
                if stderr_size < MAX_TOOL_OUTPUT_CHARS:
                    stderr_parts.append(chunk)
                    stderr_size += len(chunk)

        reader = threading.Thread(target=read_stdout, daemon=True)
        error_reader = threading.Thread(target=read_stderr, daemon=True)
        reader.start()
        error_reader.start()
        matches = []
        truncated = False
        error = None
        deadline = time.monotonic() + GLOB_TIMEOUT_SECONDS
        try:
            while True:
                if self.cancellation is not None and self.cancellation.cancelled:
                    error = {
                        "error": "Glob search interrupted.",
                        "success": False,
                        "interrupted": True,
                    }
                    break
                if time.monotonic() >= deadline:
                    error = {
                        "error": f"Glob search timed out after {GLOB_TIMEOUT_SECONDS}s. Use a narrower pattern or base_dir.",
                        "success": False,
                    }
                    break
                try:
                    line = output.get(timeout=0.05)
                except queue.Empty:
                    continue
                if line is None:
                    break
                if not match_spec.match_file(line):
                    continue
                if len(matches) >= MAX_GLOB_RESULTS:
                    truncated = True
                    break
                matches.append(line)
        finally:
            stop_reader.set()
            if proc.poll() is None:
                _terminate_process(proc)
            try:
                proc.wait(timeout=5)
            except subprocess.TimeoutExpired:
                proc.kill()
                proc.wait()
            reader.join(timeout=1)
            error_reader.join(timeout=1)
            if not reader.is_alive() and proc.stdout is not None:
                proc.stdout.close()
            if not error_reader.is_alive() and proc.stderr is not None:
                proc.stderr.close()
            stderr = _decode_bytes(b"".join(stderr_parts))

        if error is not None:
            return error
        if not truncated and proc.returncode not in (0, 1):
            return {"error": f"ripgrep error: {stderr.strip()}", "success": False}
        return self._glob_result(matches, truncated)

    def _grep_files(
        self,
        pattern: str,
        path: str | None = None,
        file_glob: str | None = None,
        case_insensitive: bool = False,
        files_only: bool = False,
        context_lines: int = 0,
        fixed_strings: bool = False,
    ) -> dict[str, Any]:
        """Search file contents using a regex (or literal) pattern."""
        if (
            isinstance(context_lines, bool)
            or not isinstance(context_lines, int)
            or not 0 <= context_lines <= 5
        ):
            return {
                "error": "context_lines must be an integer between 0 and 5.",
                "success": False,
            }
        base = self._resolve_path(path or ".")

        if not shutil.which("rg"):
            return {
                "error": "grep_files requires ripgrep (rg). Install ripgrep and retry.",
                "success": False,
            }
        return self._grep_ripgrep(
            pattern,
            base,
            file_glob,
            case_insensitive,
            files_only=files_only,
            context_lines=0 if files_only else context_lines,
            fixed_strings=fixed_strings,
        )

    def _grep_ripgrep(
        self,
        pattern: str,
        base: Path,
        file_glob: str | None,
        case_insensitive: bool,
        *,
        files_only: bool = False,
        context_lines: int = 0,
        fixed_strings: bool = False,
    ) -> dict[str, Any]:
        """Search using ripgrep with structured JSON output (or file list mode).

        JSON mode avoids fragile ``file:line:text`` delimiter parsing: paths,
        line numbers and match text are explicit fields, so filenames containing
        ``:`` and matched text containing ``:`` are handled correctly, as is the
        single-file case (where rg's text output omits the filename prefix).
        """
        cmd = [
            "rg",
            "--files-with-matches" if files_only else "--json",
            "--path-separator", "/",
            "--no-require-git",
        ]
        if case_insensitive:
            cmd.append("--ignore-case")
        if fixed_strings:
            cmd.append("--fixed-strings")
        if context_lines > 0 and not files_only:
            cmd.extend(["--context", str(context_lines)])
        if file_glob:
            cmd.extend(["--glob", file_glob])
        cmd.extend(["--", pattern, str(base)])

        # Streamed rather than buffered: a broad pattern can make ripgrep emit
        # hundreds of megabytes of JSON, of which only MAX_GREP_MATCHES entries
        # are ever kept. Reading line by line and killing rg at the cap bounds
        # memory by the result size instead of by the repository size.
        process_kwargs = (
            windows_hidden_process_kwargs(subprocess.CREATE_NEW_PROCESS_GROUP)
            if os.name == "nt"
            else {"start_new_session": True}
        )
        try:
            proc = subprocess.Popen(
                cmd,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                **process_kwargs,
            )
        except FileNotFoundError:
            return {
                "error": "grep_files requires ripgrep (rg). Install ripgrep and retry.",
                "success": False,
            }

        stderr_parts: list[bytes] = []

        def read_stderr() -> None:
            size = 0
            while chunk := proc.stderr.read(8192):
                if size < MAX_TOOL_OUTPUT_CHARS:
                    stderr_parts.append(chunk)
                    size += len(chunk)

        error_reader = threading.Thread(target=read_stderr, daemon=True)
        error_reader.start()

        # Lines are handed over by a reader thread rather than iterated here:
        # a search that matches nothing for minutes produces no output at all,
        # and blocking on the pipe would ignore the deadline and Escape until
        # ripgrep decided to speak.
        output: queue.Queue[bytes | None] = queue.Queue(maxsize=256)
        stop_reader = threading.Event()

        def emit(value: bytes | None) -> bool:
            while not stop_reader.is_set():
                try:
                    output.put(value, timeout=0.05)
                    return True
                except queue.Full:
                    pass
            return False

        def read_stdout() -> None:
            for line in proc.stdout:
                if not emit(line):
                    return
            emit(None)

        reader = threading.Thread(target=read_stdout, daemon=True)
        reader.start()

        matches: list[Any] = []
        truncated = False
        base_is_dir = base.is_dir()
        interrupted = False
        timed_out = False
        deadline = time.monotonic() + GREP_TIMEOUT_SECONDS
        recent_context: deque[tuple[int, str]] = deque(maxlen=max(context_lines, 1))
        active_after_match: dict[str, Any] | None = None

        def _rel_path(file_str: str) -> str:
            if base_is_dir:
                try:
                    return str(Path(file_str).relative_to(base))
                except ValueError:
                    return file_str
            return file_str

        try:
            while True:
                if self.cancellation is not None and self.cancellation.cancelled:
                    interrupted = True
                    break
                if time.monotonic() >= deadline:
                    timed_out = True
                    break
                try:
                    raw_line = output.get(timeout=0.05)
                except queue.Empty:
                    continue
                if raw_line is None:
                    break
                if files_only:
                    file_str = _decode_bytes(raw_line).rstrip("\r\n")
                    if not file_str:
                        continue
                    if len(matches) >= MAX_GREP_MATCHES:
                        truncated = True
                        break
                    matches.append(_rel_path(file_str))
                    continue

                prefix = raw_line[:24]
                if context_lines == 0:
                    # Only match events are used; skip decoding begin/end/summary.
                    if b'"type":"match"' not in prefix:
                        continue
                elif not (
                    b'"type":"match"' in prefix
                    or b'"type":"context"' in prefix
                    or b'"type":"begin"' in prefix
                    or b'"type":"end"' in prefix
                ):
                    continue
                try:
                    event = json.loads(raw_line)
                except (json.JSONDecodeError, UnicodeDecodeError):
                    continue
                event_type = event.get("type")
                if event_type in ("begin", "end"):
                    recent_context.clear()
                    active_after_match = None
                    continue
                if event_type == "context":
                    if context_lines <= 0:
                        continue
                    data = event["data"]
                    if "text" not in data["path"]:
                        continue
                    line_num = data["line_number"]
                    text = data["lines"].get("text", "").rstrip("\r\n")[:200]
                    formatted_ctx = f"{line_num}: {text}"
                    if (
                        active_after_match is not None
                        and line_num <= active_after_match["line"] + context_lines
                    ):
                        active_after_match.setdefault("after", []).append(formatted_ctx)
                    recent_context.append((line_num, formatted_ctx))
                    continue
                if event_type != "match":
                    continue
                data = event["data"]
                # ripgrep emits {"text": ...} for valid UTF-8 or {"bytes": <base64>}
                # for non-UTF-8 paths/lines; skip the latter rather than guess.
                path_obj = data["path"]
                if "text" not in path_obj:
                    continue
                # Stop once a match beyond the cap is seen, so an exact-cap result
                # (with no further matches) is not falsely flagged as truncated.
                if len(matches) >= MAX_GREP_MATCHES:
                    truncated = True
                    break
                file_str = path_obj["text"]
                lines_obj = data["lines"]
                text = lines_obj.get("text", "").rstrip("\r\n")
                line_num = data["line_number"]

                # make path relative to base when base is a directory; when base is
                # a single file, rg reports that file's own path, so keep it as-is.
                rel = _rel_path(file_str)
                entry: dict[str, Any] = {
                    "file": rel,
                    "line": line_num,
                    "text": text[:200],
                }
                if context_lines > 0:
                    before = [
                        ctx
                        for ctx_line, ctx in recent_context
                        if line_num - context_lines <= ctx_line < line_num
                    ]
                    if before:
                        entry["before"] = before
                    active_after_match = entry
                    recent_context.clear()
                matches.append(entry)
        finally:
            stop_reader.set()
            if proc.poll() is None:
                _terminate_process(proc)
            try:
                proc.wait(timeout=5)
            except subprocess.TimeoutExpired:
                proc.kill()
                proc.wait()
            reader.join(timeout=1)
            error_reader.join(timeout=1)
            if not reader.is_alive() and proc.stdout is not None:
                # Closing while the reader still holds the pipe would raise in
                # that thread; the process is dead either way, so it ends soon.
                proc.stdout.close()
            if not error_reader.is_alive() and proc.stderr is not None:
                proc.stderr.close()
            stderr = _decode_bytes(b"".join(stderr_parts))

        if interrupted:
            return {"error": "Grep search interrupted.", "success": False, "interrupted": True}
        if timed_out:
            return {
                "error": f"ripgrep timed out after {GREP_TIMEOUT_SECONDS}s. "
                "Use a narrower regex, path, or file_glob.",
                "success": False,
            }
        # A cap hit kills rg mid-write, so its exit status is only meaningful
        # when the stream was read to completion (0 = matches, 1 = none).
        if not truncated and proc.returncode not in (0, 1):
            return {"error": f"ripgrep error: {stderr.strip()}", "success": False}

        if files_only:
            matches.sort()
        return _build_search_result(
            matches,
            truncated,
            "Use a narrower regex, path, or file_glob.",
            extra={"files_only": True} if files_only else None,
        )
