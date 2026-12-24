"""Render queued inbox notifications as one conversation message."""

from __future__ import annotations

import re
import time
from html import escape, unescape
from typing import Any

from ene.tools.process_manager import WATCHER_GLYPH
from ene.utils.io import InboxEvent

INBOX_HEADER = (
    "[Inbox: asynchronous notifications delivered by the harness, not typed by "
    "the user. Act on them within the current task; end your turn when nothing "
    "needs doing.]"
)
# Appended to a one-shot run's last delivery: the reply becomes its result.
FINAL_DELIVERY_NOTE = (
    "[Nothing else is pending: no managed process can notify you again. Your "
    "reply to this message ends the run and is returned as its final result, "
    "so give the complete final answer to the original task, not only a "
    "reaction to these events.]"
)
_DISPLAY_LINE_CHARS = 160
_DISPLAY_LABEL_CHARS = 40
# Event text is untrusted (process output, external clients), so tags that
# delimit the inbox structure are neutralized inside it.
_STRUCTURE_TAG_RE = re.compile(r"<(?=/?(?:event|dropped)\b)", re.IGNORECASE)
_NEUTRALIZED_TAG_RE = re.compile(r"&lt;(?=/?(?:event|dropped)\b)", re.IGNORECASE)
_EVENT_BLOCK_RE = re.compile(
    r'<event source="([^"]*)" time="([^"]*)">\n(.*?)\n</event>',
    re.DOTALL,
)
_DROPPED_BLOCK_RE = re.compile(r"<dropped>(.*?)</dropped>", re.DOTALL)
_DROPPED_TEXT_RE = re.compile(
    r"^(\d+) older event\(s\) from (.*) were dropped because the inbox overflowed\.$",
    re.DOTALL,
)


def _neutralize(text: str) -> str:
    return _STRUCTURE_TAG_RE.sub("&lt;", text)


def _restore_neutralized(text: str) -> str:
    return _NEUTRALIZED_TAG_RE.sub("<", text)


def display_source(source: str) -> str:
    """Show ``process:5 build`` or ``agent:a1 review`` like process status."""
    for prefix in ("process:", "agent:"):
        if source.startswith(prefix):
            item_id, _, label = source[len(prefix):].partition(" ")
            if len(label) > _DISPLAY_LABEL_CHARS:
                label = label[: _DISPLAY_LABEL_CHARS - 1] + "…"
            return f"{WATCHER_GLYPH} {item_id}" + (f" [{label}]" if label else "")
    return f"[{source}]"


_display_source = display_source


def format_inbox_payload(
    events: list[InboxEvent],
    dropped: dict[str, int] | None = None,
) -> dict[str, Any]:
    """Build structured notification data for UI clients (preserving verbatim text)."""
    return {
        "events": [
            {
                "source": event.source,
                "label": display_source(event.source),
                "text": event.text,
                "time": time.strftime("%Y-%m-%dT%H:%M:%S", time.localtime(event.created_at)),
                "created_at": event.created_at,
            }
            for event in events
        ],
        "dropped": [
            {
                "source": source,
                "label": display_source(source),
                "count": count,
            }
            for source, count in sorted((dropped or {}).items())
        ],
    }


def parse_inbox_payload(text: str) -> dict[str, Any] | None:
    """Reconstruct structured notification data from a persisted inbox message."""
    if not text:
        return None
    events = [
        {
            "source": unescape(match.group(1)),
            "label": display_source(unescape(match.group(1))),
            "text": _restore_neutralized(match.group(3)),
            "time": unescape(match.group(2)),
        }
        for match in _EVENT_BLOCK_RE.finditer(text)
    ]
    dropped = []
    for match in _DROPPED_BLOCK_RE.finditer(text):
        note = unescape(match.group(1))
        parsed = _DROPPED_TEXT_RE.match(note)
        if parsed:
            source = parsed.group(2)
            dropped.append({
                "source": source,
                "label": display_source(source),
                "count": int(parsed.group(1)),
            })
    if not events and not dropped:
        return None
    return {"events": events, "dropped": dropped}


def idle_timeout_notice(seconds: float) -> str:
    """Notification that ends a one-shot run's wait for background work."""
    return (
        f"No notification arrived for {seconds:g} seconds, so the harness stopped "
        "every managed process. Their results will not arrive."
    )


def format_inbox_message(
    events: list[InboxEvent],
    dropped: dict[str, int] | None = None,
    *,
    final: bool = False,
) -> tuple[str, str]:
    """Return ``(model_text, display_text)`` for a delivered batch.

    *final* marks a one-shot run's last delivery, whose reply is its result.
    """
    blocks = [INBOX_HEADER]
    display = []
    for event in events:
        stamp = time.strftime("%Y-%m-%dT%H:%M:%S", time.localtime(event.created_at))
        blocks.append(
            f'<event source="{escape(event.source)}" time="{stamp}">\n'
            f"{_neutralize(event.text)}\n</event>"
        )
        first = " ".join(event.text.split())
        if len(first) > _DISPLAY_LINE_CHARS:
            first = first[: _DISPLAY_LINE_CHARS - 1] + "…"
        display.append(f"{_display_source(event.source)} {first}")
    for source, count in sorted((dropped or {}).items()):
        note = f"{count} older event(s) from {source} were dropped because the inbox overflowed."
        blocks.append(f"<dropped>{escape(note)}</dropped>")
        display.append(f"{_display_source(source)} {count} older event(s) dropped")
    if final:
        blocks.append(FINAL_DELIVERY_NOTE)
    return "\n\n".join(blocks), "\n".join(display)
