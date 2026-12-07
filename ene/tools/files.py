"""File reading, writing, editing, listing, and removal tools."""

import base64
import os
import shutil
from pathlib import Path
from typing import Any

import pathspec

from .constants import (
    MAX_IMAGE_BYTES,
    MAX_READ_LINES,
    MAX_TOOL_OUTPUT_CHARS,
    SKIP_DIRS as _SKIP_DIRS,
)
from .formatting import truncate_text_output


_IMAGE_SIGNATURES = (
    (b"\x89PNG\r\n\x1a\n", "image/png"),
    (b"\xff\xd8\xff", "image/jpeg"),
    (b"GIF87a", "image/gif"),
    (b"GIF89a", "image/gif"),
)


def _image_mime_type(data: bytes) -> str | None:
    for signature, mime_type in _IMAGE_SIGNATURES:
        if data.startswith(signature):
            return mime_type
    if len(data) >= 12 and data.startswith(b"RIFF") and data[8:12] == b"WEBP":
        return "image/webp"
    return None


def _human_size(n: int) -> str:
    """Format a byte count compactly (e.g. 1.2K, 3.4M)."""
    for unit in ("B", "K", "M", "G", "T"):
        if n < 1024 or unit == "T":
            if unit == "B":
                return f"{n}{unit}"
            return f"{n:.1f}{unit}"
        n /= 1024
    return f"{n:.1f}T"


def _normalize_ws(text: str) -> str:
    """Collapse each line's trailing whitespace and unify line endings.

    Used only to *locate* a match when the exact bytes differ by trailing
    whitespace or CRLF/LF — the actual replacement always operates on the
    real file bytes so nothing else is disturbed.
    """
    lines = text.replace("\r\n", "\n").replace("\r", "\n").split("\n")
    return "\n".join(line.rstrip() for line in lines)


def find_match(content: str, old_text: str) -> list[tuple[int, int]]:
    """Locate *old_text* within LF-normalized *content*, tolerating whitespace.

    Returns a list of ``(start, end)`` character offsets for every match.
    An empty list means no match. *content* must already be LF-normalized;
    *old_text* is normalized internally.

    Strategy (first that finds any match wins):
      1. Exact substring match.
      2. Whitespace-tolerant, line-aligned match (ignore per-line trailing
         whitespace), mapped back to exact offsets.
    """
    if not old_text:
        return []

    old_norm_lf = old_text.replace("\r\n", "\n").replace("\r", "\n")

    # Strategy 1: exact
    spans: list[tuple[int, int]] = []
    step = len(old_norm_lf)
    idx = content.find(old_norm_lf)
    while idx != -1:
        spans.append((idx, idx + step))
        idx = content.find(old_norm_lf, idx + step)
    if spans:
        return spans

    # Strategy 2: whitespace-tolerant, line-aligned
    norm_old = _normalize_ws(old_text)
    if not norm_old.strip():
        return []
    # A trailing newline ends the last line rather than adding an empty one:
    # match it as a line break after the last matched line.
    trailing_newline = norm_old.endswith("\n")
    if trailing_newline:
        norm_old = norm_old[:-1]

    lines = content.split("\n")
    offsets: list[int] = []
    pos = 0
    for ln in lines:
        offsets.append(pos)
        pos += len(ln) + 1  # +1 for the '\n'
    norm_lines = [ln.rstrip() for ln in lines]
    old_lines = norm_old.split("\n")
    n = len(old_lines)

    i = 0
    while i <= len(norm_lines) - n:
        if norm_lines[i:i + n] == old_lines and (
            not trailing_newline or i + n < len(lines)
        ):
            last = i + n - 1
            end = offsets[last] + len(lines[last]) + (1 if trailing_newline else 0)
            spans.append((offsets[i], end))
            i += n  # non-overlapping
        else:
            i += 1
    return spans


def apply_edit(content: str, old_text: str, new_text: str, replace_all: bool) -> tuple[str, int, int, str | None]:
    """Apply a single edit to *content*, returning LF-normalized content.

    Returns ``(new_content, count, first_line_num, error)``:
      - error is None on success; otherwise a human-readable message.
      - count is how many occurrences were replaced.
      - first_line_num is the 1-based line number of the first replacement.
    """
    work = content.replace("\r\n", "\n").replace("\r", "\n")
    new_lf = new_text.replace("\r\n", "\n").replace("\r", "\n")

    spans = find_match(work, old_text)
    count = len(spans)
    if count == 0:
        return content, 0, 0, f"Text not found in file: {old_text[:100]}"

    if count > 1 and not replace_all:
        return (
            content, count, 0,
            f"matches {count} locations. Include more surrounding context to make "
            "it unique, or set replace_all=true to replace every occurrence.",
        )

    # Splice replacements at exact offsets (correct even when tolerant matches
    # have differing byte content).
    pieces: list[str] = []
    prev = 0
    for start, end in spans:
        pieces.append(work[prev:start])
        pieces.append(new_lf)
        prev = end
        if not replace_all:
            break
    pieces.append(work[prev:])
    new_content = "".join(pieces)

    line_num = work[:spans[0][0]].count("\n") + 1
    return new_content, (count if replace_all else 1), line_num, None


def _read_text_file(file_path: Path) -> tuple[bytes, str, str]:
    """Read UTF-8 text, returning ``(raw_bytes, text, dominant_newline)``.

    Raises ``UnicodeDecodeError`` for non-UTF-8 content. A BOM is kept as a
    leading U+FEFF so writing the text back preserves it.
    """
    raw = file_path.read_bytes()
    text = raw.decode("utf-8")
    crlf = text.count("\r\n")
    newline = "\r\n" if crlf * 2 > text.count("\n") else "\n"
    return raw, text, newline


def _encode_text(content: str, newline: str) -> bytes:
    """Encode LF-normalized *content* with the file's original line endings."""
    if newline != "\n":
        content = content.replace("\n", newline)
    return content.encode("utf-8")


# Counting the lines after a truncated window is informational only; past this
# many bytes the total is reported as a lower bound instead of reading to EOF.
MAX_LINE_COUNT_BYTES = 64 * 1024 * 1024


def _count_lines(f, max_bytes: int = MAX_LINE_COUNT_BYTES) -> tuple[int, bool]:
    """Count the remaining lines of binary file *f* without decoding them.

    Returns ``(count, exact)``; ``exact`` is false when the scan stopped at
    *max_bytes* and *count* is only a lower bound.
    """
    count = 0
    scanned = 0
    last = b""
    while chunk := f.read(64 * 1024):
        count += chunk.count(b"\n")
        last = chunk
        scanned += len(chunk)
        if scanned >= max_bytes:
            return count, False
    if last and not last.endswith(b"\n"):
        count += 1
    return count, True


class FileToolsMixin:
    def _track(self, method: str, *args: Any) -> Any:
        """Record a change with the tracker, returning its record (or None)."""
        if self._change_tracker and self._get_round_id:
            return getattr(self._change_tracker, method)(self._get_round_id(), *args)
        return None

    def _write_tracked(self, file_path: Path, data: str | bytes, record: Any) -> None:
        """Write *data*, dropping *record* if the file could not be opened.

        Once open succeeds the file is truncated, so the record (and its
        before-snapshot) must stay for rewind even if the write then fails.
        """
        try:
            if isinstance(data, bytes):
                f = open(file_path, "wb")
            else:
                f = open(file_path, "w", encoding="utf-8")
        except BaseException:
            if record is not None:
                self._change_tracker.discard(record)
            raise
        with f:
            f.write(data)

    def _resolve_path(self, path: str | os.PathLike[str]) -> Path:
        """Resolve a caller path lexically against the executor's work directory."""
        candidate = Path(path).expanduser()
        if not candidate.is_absolute():
            candidate = Path(self._work_dir) / candidate
        return Path(os.path.abspath(candidate))

    def _read_file(self, file: str, offset: int | None = None, limit: int | None = None) -> dict[str, Any]:
        """Read file contents with optional offset and limit."""
        start = max(1, offset or 1)
        effective_limit = limit if limit is not None else MAX_READ_LINES
        file_path = self._resolve_path(file)
        if not file_path.exists():
            return {"error": f"File not found: {file}", "success": False}
        if not file_path.is_file():
            return {"error": f"Path is not a file: {file}", "success": False}

        # Read only the requested window plus one probe line: the result is
        # capped either way, so materializing a whole large file would cost
        # memory proportional to the file rather than to the answer.
        skip = max(0, (offset or 1) - 1)
        wanted = effective_limit + 1
        lines: list[str] = []
        lines_seen = 0
        remaining_lines = 0
        count_exact = True
        # Lines are split and counted as bytes and only the window is decoded,
        # so content outside it can neither fail the read nor be decoded.
        try:
            with open(file_path, "rb") as f:
                for index, line in enumerate(f):
                    lines_seen = index + 1
                    if index < skip:
                        continue
                    lines.append(line.decode("utf-8").replace("\r\n", "\n"))
                    if len(lines) >= wanted:
                        break
                truncated_by_lines = len(lines) > effective_limit
                if truncated_by_lines:
                    lines.pop()
                    remaining_lines, count_exact = _count_lines(f)
                    remaining_lines += 1
        except UnicodeDecodeError:
            return {"error": f"Cannot read binary file: {file}", "success": False}

        total_lines = (
            skip + len(lines) + remaining_lines if truncated_by_lines else lines_seen
        )
        content = "".join(lines)

        content, truncated_by_chars = truncate_text_output(
            content,
            "Use offset/limit for more.",
        )
        if truncated_by_chars:
            body_before_notice = content.rsplit("\n[output truncated:", 1)[0]
            shown_lines = len(body_before_notice.splitlines())
        else:
            shown_lines = len(lines)
        lines_read = len(content.splitlines())

        if truncated_by_lines and not truncated_by_chars:
            notice = (
                f"\n[output truncated: {len(lines)} of "
                f"{total_lines if count_exact else f'at least {total_lines}'} lines shown. "
                "Use offset/limit for more.]"
            )
            content = content[:MAX_TOOL_OUTPUT_CHARS - len(notice)] + notice

        truncated = truncated_by_lines or truncated_by_chars
        end_line = start + shown_lines - 1 if shown_lines > 0 else 0
        result = {
            "file": file,
            "content": content,
            "lines_read": lines_read,
            "start_line": start,
            "end_line": end_line,
            "total_lines": total_lines,
            "total_lines_exact": count_exact,
            "truncated": truncated,
            "success": True,
        }
        if truncated:
            result["truncation_reason"] = "character cap" if truncated_by_chars else "line cap"
        return result

    def _read_image(self, file: str) -> dict[str, Any]:
        """Read an image into an OpenAI-compatible data URL."""
        file_path = self._resolve_path(file)
        if not file_path.exists():
            return {"error": f"File not found: {file}", "success": False}
        if not file_path.is_file():
            return {"error": f"Path is not a file: {file}", "success": False}

        # Reject oversized files before reading: a mistyped path (a video, a
        # binary dump) would otherwise be read whole and base64-expanded into
        # the provider payload with no bound.
        try:
            size = file_path.stat().st_size
        except OSError as e:
            return {"error": f"Cannot read image: {file}: {e}", "success": False}
        if size > MAX_IMAGE_BYTES:
            return {
                "error": (
                    f"Image too large: {file} ({_human_size(size)} exceeds the "
                    f"{_human_size(MAX_IMAGE_BYTES)} limit)."
                ),
                "success": False,
            }

        data = file_path.read_bytes()
        mime_type = _image_mime_type(data)
        if mime_type is None:
            return {
                "error": f"Unsupported image format: {file}. Use PNG, JPEG, GIF, or WebP.",
                "success": False,
            }

        encoded = base64.b64encode(data).decode("ascii")
        return {
            "message": f"Image loaded: {file} ({mime_type}, {_human_size(len(data))})",
            "image_url": f"data:{mime_type};base64,{encoded}",
            "path": str(file_path),
            "mime_type": mime_type,
            "size": len(data),
            "success": True,
        }

    def _write_file(self, file: str, content: str) -> dict[str, Any]:
        """Write content to file, creating parent directories."""
        file_path = self._resolve_path(file)
        file_path.parent.mkdir(parents=True, exist_ok=True)
        record = self._track("track_write", str(file_path), content)
        self._write_tracked(file_path, content, record)

        return {
            "message": f"Successfully wrote {len(content)} characters to {file}",
            "success": True,
            "diff": {
                "path": file,
                "old_text": "",        # write_file has no "old" — show all as additions
                "new_text": content,
                "line_num": None,
                "count": 1,
            },
        }

    def _edit_file(self, file: str, old_text: str, new_text: str, replace_all: bool = False) -> dict[str, Any]:
        """Make a surgical edit to a file (whitespace-tolerant matching)."""
        file_path = self._resolve_path(file)
        if not file_path.exists():
            return {"error": f"File not found: {file}", "success": False}
        if not file_path.is_file():
            return {"error": f"Path is not a file: {file}", "success": False}

        try:
            raw, content, newline = _read_text_file(file_path)
        except UnicodeDecodeError:
            return {"error": f"Cannot edit binary file: {file}", "success": False}

        new_content, count, line_num, error = apply_edit(content, old_text, new_text, replace_all)
        if error is not None:
            return {"error": f"{error} (in {file})", "success": False}

        data = _encode_text(new_content, newline)
        record = self._track("track_edit_result", str(file_path), raw, data)
        self._write_tracked(file_path, data, record)

        diff_msg = (
            f"Replaced {count} occurrence(s):\n- {old_text}\n+ {new_text}"
            if replace_all
            else f"Line {line_num}:\n- {old_text}\n+ {new_text}"
        )
        return {
            "message": f"Successfully edited {file}\n{diff_msg}",
            "success": True,
            "diff": {
                "path": file,
                "old_text": old_text,
                "new_text": new_text,
                "line_num": None if replace_all else line_num,
                "count": count,
            },
        }

    def _multi_edit(self, file: str, edits: list | None = None) -> dict[str, Any]:
        """Apply an ordered sequence of edits to one file, all-or-nothing."""
        if not edits:
            return {"error": "No edits provided.", "success": False}

        file_path = self._resolve_path(file)
        if not file_path.exists():
            return {"error": f"File not found: {file}", "success": False}
        if not file_path.is_file():
            return {"error": f"Path is not a file: {file}", "success": False}

        try:
            raw, content, newline = _read_text_file(file_path)
        except UnicodeDecodeError:
            return {"error": f"Cannot edit binary file: {file}", "success": False}

        working = content.replace("\r\n", "\n").replace("\r", "\n")
        total_replacements = 0
        diffs: list[dict[str, Any]] = []

        for i, edit in enumerate(edits):
            if not isinstance(edit, dict):
                return {
                    "error": (
                        f"Edit #{i + 1} must be an object with 'old_text'/'new_text' "
                        f"keys, got {type(edit).__name__}. Pass 'edits' as a list of "
                        "objects, e.g. [{\"old_text\": \"a\", \"new_text\": \"b\"}]."
                    ),
                    "success": False,
                }
            old_text = edit.get("old_text", "")
            new_text = edit.get("new_text", "")
            replace_all = bool(edit.get("replace_all", False))
            if not old_text:
                return {"error": f"Edit #{i + 1}: old_text is required.", "success": False}

            working, count, line_num, error = apply_edit(working, old_text, new_text, replace_all)
            if error is not None:
                # All-or-nothing: nothing has been written to disk yet.
                return {"error": f"Edit #{i + 1} failed: {error} (in {file})", "success": False}
            total_replacements += count
            diffs.append({
                "path": file,
                "old_text": old_text,
                "new_text": new_text,
                "line_num": None if replace_all else line_num,
                "count": count,
            })

        data = _encode_text(working, newline)
        record = self._track("track_edit_result", str(file_path), raw, data)
        self._write_tracked(file_path, data, record)

        return {
            "message": (
                f"Successfully applied {len(edits)} edit(s) to {file} "
                f"({total_replacements} replacement(s))."
            ),
            "success": True,
            "diffs": diffs,
        }

    def _ls(self, path: str | None = None, all: bool = False) -> dict[str, Any]:
        """List a directory's immediate contents (gitignore-aware)."""
        base = self._resolve_path(path or ".")
        if not base.exists():
            return {"error": f"Path not found: {path}", "success": False}
        if not base.is_dir():
            return {"error": f"Not a directory: {path}", "success": False}

        ignore_spec = None
        if not all:
            try:
                lines = (base / ".gitignore").read_text(
                    encoding="utf-8", errors="ignore"
                ).splitlines()
            except OSError:
                lines = []
            ignore_spec = pathspec.PathSpec.from_lines("gitwildmatch", lines)

        try:
            with os.scandir(base) as scan:
                entries = [(entry, entry.is_dir()) for entry in scan]
            entries.sort(key=lambda item: (not item[1], item[0].name.lower()))
        except OSError as e:
            return {"error": f"Cannot list directory: {e}", "success": False}

        dirs: list[str] = []
        files: list[str] = []
        skipped = 0
        for entry, is_dir in entries:
            if not all:
                ignored_path = entry.name + ("/" if is_dir else "")
                if (
                    entry.name.startswith(".")
                    or (is_dir and entry.name in _SKIP_DIRS)
                    or ignore_spec.match_file(ignored_path)
                ):
                    skipped += 1
                    continue
            if is_dir:
                dirs.append(f"{entry.name}/")
            else:
                try:
                    size = entry.stat().st_size
                except OSError:
                    size = 0
                files.append(f"{entry.name}  ({_human_size(size)})")

        lines = dirs + files
        content = "\n".join(lines) if lines else "(empty)"
        if skipped and not all:
            content += f"\n[{skipped} hidden/ignored entr{'y' if skipped == 1 else 'ies'} omitted; use all=true to show]"
        content, truncated = truncate_text_output(
            content,
            "Use glob_files with a narrower pattern.",
        )

        result = {
            "content": content,
            "count": len(lines),
            "truncated": truncated,
            "success": True,
        }
        if truncated:
            result["truncation_reason"] = "character cap"
        return result

    def _remove_file(self, file: str, recursive: bool = False) -> dict[str, Any]:
        """Remove a file or symlink, or a directory when recursive=True."""
        target = self._resolve_path(file)
        # lexists: a dangling symlink is still removable.
        if not os.path.lexists(target):
            return {"error": f"Path not found: {file}", "success": False}

        is_real_dir = target.is_dir() and not target.is_symlink()
        if is_real_dir and not recursive:
            return {
                "error": f"Cannot remove directory '{file}' without recursive=true.",
                "success": False,
            }

        self._track("track_remove", str(target))

        # Remove a symlink itself, never the directory it points to.
        if is_real_dir:
            shutil.rmtree(target)
        else:
            target.unlink()

        return {"message": f"Removed {file}", "success": True}
