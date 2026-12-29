"""Session selection, branchable persistence, loading, and replay."""

import os
import shutil
import time
import uuid
from contextlib import ExitStack, contextmanager, nullcontext
from dataclasses import asdict
from pathlib import Path

from rich.cells import cell_len, chop_cells
from rich.table import Table
from rich.text import Text

from ene.context import (
    CompactionState,
)
from ene.personas import get_persona
from ene.plan import plan_from_history
from ene.session_store import SessionStore
from ene.utils.io import UserSubmission
from ene.utils.presence import PEER_NOTICE_TEXTS
from ene.utils.rewind import CheckoutPlan

_OP_STYLES = {"create": "green", "modify": "yellow", "delete": "red"}

# Human labels for revisions saved by the agent rather than by a user prompt.
_REASON_LABELS = {
    "initial": "(session start)",
    "pre-compaction": "(before compaction)",
    "pre-rewind": "(before rewind)",
    "conversation-rewind": "(after conversation rewind)",
    "code-rewind": "(after code rewind)",
    "resume": "(before resuming another session)",
}


def _reason_label(reason: str) -> str:
    return _REASON_LABELS.get(reason, f"({reason})")


def _shorten(text: str, width: int) -> str:
    if width <= 0:
        return ""
    if cell_len(text) <= width:
        return text
    if width == 1:
        return "…"
    return chop_cells(text, width - 1)[0] + "…"


def _session_choice_labels(rows: list[tuple[str, object, object, str]], width: int) -> list[str]:
    """Format aligned session metadata and use remaining line width for previews."""
    name_width = max(cell_len(name) for name, *_ in rows)
    message_width = max(len(str(message_count)) for _, message_count, _, _ in rows)
    round_width = max(len(str(round_id)) for _, _, round_id, _ in rows)
    labels = []
    for name, message_count, round_id, preview in rows:
        label = (
            f"{name}{' ' * (name_width - cell_len(name))}  "
            f"msgs:{str(message_count):>{message_width}}  rounds:{str(round_id):>{round_width}}"
        )
        separator = "  "
        preview_width = width - cell_len(label) - cell_len(separator)
        if preview and preview_width > 0:
            label += separator + _shorten(preview, preview_width)
        labels.append(label)
    return labels


def _file_label(count: int) -> str:
    return f"{count} file{'s' if count != 1 else ''}" if count else "no files"


def _line_label(added: int, removed: int) -> str:
    return " ".join(part for part in (f"+{added}" if added else "", f"-{removed}" if removed else "") if part)


def _relative_time(timestamp: float) -> str:
    seconds = max(0, int(time.time() - timestamp))
    if seconds < 60:
        return "just now"
    if seconds < 3600:
        return f"{seconds // 60}m ago"
    if seconds < 86400:
        return f"{seconds // 3600}h ago"
    if seconds < 7 * 86400:
        return f"{seconds // 86400}d ago"
    return time.strftime("%Y-%m-%d", time.localtime(timestamp))


class SessionMixin:
    SESSIONS_DIR_NAME = "sessions"
    REWIND_PROMPT_WIDTH = 56
    REWIND_MAX_FILES = 12
    REWIND_MAX_DROPPED = 6

    def _session_switch_guard(self, target: str):
        """A live worker holds both IDs and suspends peer admission through cleanup."""
        return nullcontext(True)

    @contextmanager
    def _identity_change(self, *, switch_to: str | None = None):
        """Exclude instant /name from switches, including their snapshot and rollback.

        Don't wait: an attachment must stay responsive, and a delayed rename
        could silently apply to a different conversation. Pickers run outside.
        """
        lock = getattr(self, "_identity_lock", None)
        if lock is not None and not lock.acquire(blocking=False):
            self.console.warn("Session identity is changing; retry the command when it finishes.")
            yield False
            return
        try:
            guard = self._session_switch_guard(switch_to) if switch_to is not None else nullcontext(True)
            with guard as acquired:
                yield acquired
        finally:
            if lock is not None:
                lock.release()

    def _restore_identity(self, session_id: str, name: str) -> None:
        if self._session_changed is not None:
            try:
                self._session_changed(session_id, name)
            except Exception as exc:
                self.console.error(f"Could not restore session identity: {exc}")

    def _session_store_for(self, name: str) -> SessionStore:
        return SessionStore(self._sessions_dir(), name)

    def _pick_session(self) -> str | None:
        sessions_dir = self._sessions_dir()
        paths = sorted(
            (path for path in sessions_dir.iterdir() if path.is_dir() and (path / "history.jsonl").exists()),
            key=lambda path: path.stat().st_mtime,
            reverse=True,
        )
        paths = [path for path in paths if path.name != self._session_id]
        if not paths:
            self.console.system(f"No other saved sessions in {sessions_dir}")
            return None

        rows: list[tuple[str, object, object, str]] = []
        for path in paths:
            name = path.name
            try:
                meta = SessionStore.load_summary(sessions_dir, name)
                display_name = f"{meta['session_name']} ({name})" if meta.get("session_name") else name
                row = (
                    display_name,
                    meta["message_count"],
                    meta["round_id"],
                    meta["last_user_message"],
                )
            except Exception:
                row = (name, "?", "?", "unreadable")
            rows.append(row)

        # Leave room for questionary's selection indicator and padding.
        labels = _session_choice_labels(rows, max(1, self.console.width - 4))
        names = [path.name for path in paths]
        picked = self.console.select(message="Pick a session to resume", choices=labels)
        if picked is None:
            return None
        return names[labels.index(picked)]

    def _cmd_resume(self, raw: str):
        parts = raw.split(maxsplit=1)
        if len(parts) > 1:
            target = parts[1].strip()
        else:
            # Picker rows contain private previews of OTHER saved sessions.
            with getattr(self, "_session_picker_guard", nullcontext)():
                target = self._pick_session()
        if target is None:
            self.console.system("Resume cancelled.")
            return
        if target == self._session_id:
            self.console.system(f"Already in session '{target}'.")
            return

        with self._identity_change(switch_to=target) as acquired, ExitStack() as diagnostics:
            if not acquired:
                return
            # SessionStore caches its revision indexes on construction. Only
            # open it once the previous owner can no longer append a final save.
            try:
                target_store = self._session_store_for(target)
            except ValueError as e:
                self.console.error(str(e))
                return
            if not target_store.exists:
                self.console.error(f"Session not found: {target}")
                return
            old_id = self._session_id
            old_name = self.session_name
            if old_id and self.context.messages:
                try:
                    self.save_session(old_id, reason="resume")
                except Exception as e:
                    # Report once on the final timeline, including on rollback.
                    diagnostics.callback(self.console.warn, f"Could not save current session: {e}", owner_only=True)

            callback = self._session_changed  # Non-worker, single-phase identity callback.
            if callback is not None:
                try:
                    callback(target, target_store.session_name)
                except Exception as exc:
                    self.console.error(str(exc))
                    return
            self.session_name = ""
            try:
                self.load_session(target, store=target_store)
            finally:
                if self._session_id == old_id:
                    self.session_name = old_name
                    self._restore_identity(old_id, old_name)
                else:
                    try:
                        self._discard_background_work()
                    finally:
                        self._install_change_tracker()

    def _cmd_name(self, raw: str):
        with self._identity_change() as acquired:
            if acquired:
                self._show_or_set_name(raw)

    def _show_or_set_name(self, raw: str):
        parts = raw.split(maxsplit=1)
        if len(parts) == 1:
            current = getattr(self, "session_name", "")
            self.console.system(
                f"Session name: {current}" if current else "This session is unnamed."
            )
            return
        requested = parts[1].strip()
        old_name = getattr(self, "session_name", "")
        try:
            callback = getattr(self, "_session_name_changed", None)
            if callback is not None:
                requested = callback(requested)
        except Exception as exc:
            self.console.error(str(exc))
            return
        self.session_name = requested
        try:
            store = getattr(self, "_session_store", None)
            if store is None or store.session_id != self._session_id:
                store = self._session_store_for(self._session_id)
                self._session_store = store
            store.rename(requested)
        except Exception as exc:
            self.session_name = old_name
            if callback is not None:
                try:
                    callback(old_name)
                except Exception:
                    pass
            self.console.error(f"Could not save session name: {exc}")
            return
        self.presence.update(session=requested)
        if requested:
            self.console.system(f"Session named '{requested}'.")
        else:
            self.console.system("Session name cleared.")

    def _turn_command_ready(self, action: str) -> bool:
        """Whether a session exists to move through; *action* names the command."""
        if not self._session_id or not self.changes or self._session_store is None:
            self.console.warn(
                f"{action} is only available in interactive chat mode with a session."
            )
            return False
        return True

    def _checkpoint(self, reason: str) -> bool:
        try:
            self.save_session(self._session_id, reason=reason)
        except Exception as e:
            self.console.error(f"Could not checkpoint current state: {e}")
            return False
        return True

    def _reply_target(self, raw: str) -> tuple[float | None, str, bool]:
        """Split ``/<cmd> [--reply <time>] [rest]`` into the reply time and the rest.

        The Web UI names a reply by its ``created_at``. The last item is false
        when ``--reply`` is not followed by a time.
        """
        parts = raw.split(maxsplit=1)
        rest = parts[1].strip() if len(parts) > 1 else ""
        words = rest.split(maxsplit=2)
        if not words or words[0] != "--reply":
            return None, rest, True
        try:
            created_at = float(words[1])
        except (IndexError, ValueError):
            return None, rest, False
        return created_at, words[2].strip() if len(words) > 2 else "", True

    def _reply_round(self, created_at: float) -> str | None:
        """The round revision that ended with the reply, or None after reporting why."""
        revision_id = self._session_store.reply_round(created_at, self._session_revision_id)
        if revision_id is None:
            self.console.warn(
                "That reply is not part of this conversation's saved rounds."
            )
        return revision_id

    def _branch_turns(self) -> list[dict]:
        """User-prompt boundaries on the current branch, oldest first.

        A ``/continue`` round shares its prompt's boundary; it is listed once.
        """
        store = self._session_store
        chain = set(store.revision_ancestors(self._session_revision_id))
        turns: dict[str, dict] = {}
        for candidate in store.candidates():
            if not candidate["current"] and candidate["source_id"] in chain:
                turns.setdefault(candidate["id"], candidate)
        return list(turns.values())

    def _turn_for_reply(self, created_at: float | None) -> tuple[dict | None, int]:
        """The user turn a reply answered (the latest turn without one).

        Returns the turn and how many later turns moving before it drops;
        notification rounds since that prompt belong to its turn.
        """
        turns = self._branch_turns()
        if created_at is not None:
            source_id = self._reply_round(created_at)
            if source_id is None:
                return None, 0
            store = self._session_store
            limit = store.revisions[source_id]["state"].get("round_id", 0)
            earlier = [
                turn for turn in turns
                if store.revisions[turn["source_id"]]["state"].get("round_id", 0) <= limit
            ]
            if not earlier:
                self.console.warn("No user prompt of this session precedes that reply.")
                return None, 0
            return earlier[-1], len(turns) - len(earlier)
        return (turns[-1], 0) if turns else (None, 0)

    def _restorable(self, target_id: str, target: dict) -> bool:
        """Restoring fails on a persona that no longer exists; check before moving anything."""
        saved_persona = target.get("persona")
        if saved_persona:
            try:
                get_persona(saved_persona, personas=self.personas, allow_prefix=False)
            except ValueError as e:
                self.console.error(f"Cannot rewind to revision {target_id[:10]}: {e}")
                return False
        return True

    def _checkout_turn(self, target_id: str, target: dict, plan: CheckoutPlan, *, code: bool) -> None:
        """Restore the conversation at *target_id*, and its files when *code*, then redraw."""
        with getattr(self, "_session_redraw_guard", nullcontext)():
            if code:
                self._apply_code_plan(plan, target_id)
                data = self._session_store.checkout(target_id)
                self._session_revision_id = target_id
                self._restore_session_data(data)
            else:
                self._restore_session_data(target)
                self._session_revision_id = target_id
                self.save_session(self._session_id, reason="conversation-rewind")
            self.console.reset_timeline()
            self._replay_context()

    def _cmd_rewind(self, raw: str = "/rewind"):
        """Move to the checkpoint before a prompt; subsequent work branches.

        ``/rewind --reply <time>`` goes straight to the prompt that reply answered.
        """
        if not self._turn_command_ready("Rewind"):
            return
        created_at, _, valid = self._reply_target(raw)
        if not valid:
            self.console.warn("Usage: /rewind [--reply <time>]")
            return
        if not self._checkpoint("pre-rewind"):
            return

        store = self._session_store
        if created_at is not None:
            candidate, _ = self._turn_for_reply(created_at)
            if candidate is None:
                return
        else:
            candidates = store.candidates()
            if not any(not candidate["current"] for candidate in candidates):
                self.console.system("No earlier prompts to rewind to.")
                return
            candidate = self._pick_revision(candidates)
            if candidate is None:
                self.console.system("Rewind cancelled.")
                return

        target_id = candidate["id"]
        target = store.materialize(target_id)
        plan = self.changes.plan_checkout(target.get("code_revision_id"))
        self._print_rewind_preview(target_id, target, plan, candidate["prompt"])

        mode = self._pick_rewind_mode(target, plan)
        if mode is None:
            self.console.system("Rewind cancelled.")
            return

        if mode == "code":
            self._apply_code_plan(plan, target_id)
            self.save_session(self._session_id, reason="code-rewind")
            # The conversation is untouched, so the transcript on screen still
            # matches it — redrawing would only erase the preview above.
            self.console.system(
                f"Code checked out from revision {target_id[:10]}; conversation unchanged. "
                f"New work will branch from revision {self._session_revision_id[:10]}."
            )
            return

        if not self._restorable(target_id, target):
            return
        self._checkout_turn(target_id, target, plan, code=mode == "both")
        self._set_rewind_draft(candidate["text"])
        self.console.system(
            f"Checked out revision {self._session_revision_id[:10]} at round {self.round_id}. "
            "The selected prompt is ready to edit; new work will branch from here."
        )

    def _cmd_retry(self, raw: str = "/retry") -> None:
        """Drop the latest turn (or the one a reply answered) and send its prompt again."""
        if not self._turn_command_ready("Retry"):
            return
        created_at, rest, valid = self._reply_target(raw)
        if not valid or rest:
            self.console.warn("Usage: /retry [--reply <time>]")
            return
        if not self._checkpoint("pre-rewind"):
            return

        candidate, later = self._turn_for_reply(created_at)
        if candidate is None:
            if created_at is None:
                self.console.system("There is no prompt to retry yet.")
            return

        target_id = candidate["id"]
        target = self._session_store.materialize(target_id)
        plan = self.changes.plan_checkout(target.get("code_revision_id"))
        dropped = f" and {later} later prompt(s)" if later else ""
        prompt = _shorten(candidate["prompt"], self.REWIND_PROMPT_WIDTH)
        code = False
        if plan and not plan.dirty and not plan.skipped:
            choices = [
                f"1. Revert {plan.files} file(s) (+{plan.added} / -{plan.removed}) and retry",
                "2. Retry, keeping the files as they are",
                "3. Cancel",
            ]
            picked = self.console.select(
                message=f"Retry “{prompt}”{dropped}: revert the files it changed?",
                choices=choices,
            )
            if picked is None or picked == choices[2]:
                self.console.system("Retry cancelled.")
                return
            code = picked == choices[0]
        elif later:
            choices = [f"1. Drop {later} later prompt(s) and retry", "2. Cancel"]
            picked = self.console.select(message=f"Retry “{prompt}”?", choices=choices)
            if picked != choices[0]:
                self.console.system("Retry cancelled.")
                return

        if not self._restorable(target_id, target):
            return
        self._checkout_turn(target_id, target, plan, code=code)
        if plan.dirty or plan.skipped:
            self.console.system(
                "Files were left as they are: some changed on disk or were not backed up."
            )
        with getattr(self.console, "command_output", nullcontext)(False):
            self._process_query(UserSubmission(candidate["text"], "retry", uuid.uuid4().hex))

    def fork_choices(self) -> list[dict[str, float | str]]:
        """Committed final replies on this session's branch, newest first."""
        store = self._session_store
        return store.fork_choices() if store is not None else []

    def fork_reply(self, created_at: float, name: str = "") -> str:
        """Launch a separate live session at an exact completed reply timestamp.

        Never checkpoints or switches the parent. Invalid/stale targets raise
        ValueError; persistence and live-launch failures propagate to the caller.
        The launcher returns the child's runtime ID, independent of its name.
        """
        store = self._session_store
        launcher = getattr(self, "_fork_launcher", None)
        if store is None or launcher is None:
            raise ValueError("Forking a reply requires a live session")
        if not isinstance(name, str):
            raise ValueError("Expected a string session name")
        name = name.strip()
        target_store = self._create_fork(store.fork_snapshot(created_at), name)
        try:
            return launcher(target_store.session_id, name, "", announce=False)
        except Exception:
            shutil.rmtree(target_store.path, ignore_errors=True)
            raise

    def _create_fork(self, target: dict, name: str) -> SessionStore:
        """Start a fresh revision DAG from an already materialized snapshot."""
        target.pop("revision_id", None)
        target.pop("code_revision_id", None)
        target["round_history_base"] = target.pop("round_history", [])
        target["session_name"] = name
        target_store = self._session_store_for(self._reserve_session_id())
        try:
            target_store.commit(
                target, parent_id=None, code_parent_id=None, changes=[],
                reason="initial", session_name=name,
            )
        except Exception:
            shutil.rmtree(target_store.path, ignore_errors=True)
            raise
        return target_store

    def _cmd_fork(self, raw: str) -> None:
        """Start a new session at an earlier prompt boundary.

        ``/fork --reply <time> [name]`` forks the conversation through that
        reply's round instead, with an empty editor.
        """
        if not self._turn_command_ready("Fork"):
            return

        created_at, requested_name, valid = self._reply_target(raw)
        if not valid:
            self.console.warn("Usage: /fork [--reply <time>] [name]")
            return
        source_store = self._session_store
        source_id = self._session_id
        if not self._checkpoint("pre-fork"):
            return

        source_data = source_store.materialize()
        if created_at is not None:
            target_id = self._reply_round(created_at)
            if target_id is None:
                return
            draft = ""
        else:
            candidates = source_store.candidates()
            if not any(not candidate["current"] for candidate in candidates):
                self.console.system("No earlier prompts to fork from.")
                return
            candidate = self._pick_revision(candidates, action="fork")
            if candidate is None:
                self.console.system("Fork cancelled.")
                return
            target_id, draft = candidate["id"], candidate["text"]

        target = source_store.materialize(target_id)
        try:
            target_store = self._create_fork(target, requested_name)
        except Exception as exc:
            self.console.error(f"Could not create fork: {exc}")
            return

        session_id = target_store.session_id
        name_note = f" named '{requested_name}'" if requested_name else ""
        launcher = getattr(self, "_fork_launcher", None)
        if launcher is not None:
            # A live session keeps running; the fork becomes its own session.
            self.console.system("Starting the forked session…")
            try:
                handle = launcher(session_id, requested_name, draft)
            except Exception as exc:
                shutil.rmtree(target_store.path, ignore_errors=True)
                self.console.error(f"Could not start fork: {exc}")
                return
            ready = "; the selected prompt is ready to edit there" if draft else ""
            self.console.system(
                f"Forked round {target.get('round_id', 0)} into new live session "
                f"'{session_id}'{name_note}{ready}. This session is unchanged. "
                f"Switch to it with /switch or `ene attach {handle}`."
            )
            return

        callback = getattr(self, "_session_changed", None)
        with self._identity_change(switch_to=session_id) as acquired:
            if not acquired:
                shutil.rmtree(target_store.path, ignore_errors=True)
                return
            source_name = self.session_name
            try:
                if callback is not None:
                    callback(session_id, requested_name)
            except Exception as exc:
                shutil.rmtree(target_store.path, ignore_errors=True)
                self.console.error(str(exc))
                return

            self.session_name = requested_name
            try:
                self._restore_session_data(target)
            except Exception as exc:
                self.session_name = source_name
                try:
                    self._restore_session_data(source_data)
                except Exception:
                    pass
                self._restore_identity(source_id, source_name)
                shutil.rmtree(target_store.path, ignore_errors=True)
                self.console.error(f"Could not restore fork: {exc}")
                return

            self._session_id = session_id
            self._session_store = target_store
            self._session_revision_id = target_store.head_id
            self._discard_background_work()
            self._install_change_tracker()
        if draft:
            self._set_rewind_draft(draft)
        self.console.reset_timeline()
        self._replay_context()
        self.console.system(
            f"Forked session '{source_id}' at round {self.round_id} into "
            f"new session '{session_id}'{name_note}."
            + (" The selected prompt is ready to edit." if draft else "")
        )

    def _apply_code_plan(self, plan: CheckoutPlan, target_id: str) -> None:
        """Move files to the planned state; this is what advances the code revision."""
        operations = self.changes.apply_plan(plan)
        if plan:
            self.console.system(
                f"Code moved to revision {target_id[:10]}: "
                f"{plan.files} file(s) changed, {operations} operation(s) applied."
            )
        else:
            self.console.system("Code already matched that revision; no files changed.")

    def _pick_revision(
        self, candidates: list[dict], *, action: str = "rewind"
    ) -> dict | None:
        """Select a user-prompt boundary, showing the most recent prompt first."""
        ordered_candidates = list(
            reversed([candidate for candidate in candidates if not candidate["current"]])
        )

        labels = []
        for index, revision in enumerate(ordered_candidates, start=1):
            round_label = f"round {revision['round_id']}"
            prompt = revision["prompt"]
            if revision["reason"] == "initial":
                prompt += f"  {_reason_label('initial')}"
            labels.append(
                f"{index:>2}. {round_label:<9} · {revision['reason']:<11} · "
                f"{_relative_time(revision['created_at']):<9} · {_file_label(revision['files']):<8} · "
                f"{_shorten(prompt, self.REWIND_PROMPT_WIDTH)}"
            )
        message = (
            "Pick a prompt to rewind to"
            if action == "rewind"
            else "Pick a prompt to fork from"
        )
        picked = self.console.select(message=message, choices=labels)
        if picked is None:
            return None
        return ordered_candidates[labels.index(picked)]

    def _discard_background_work(self) -> None:
        """Stop processes and drop their queued notifications.

        Used when the conversation changes to another session: the old work
        and anything it reported no longer belong to the active conversation.
        Stopping comes first, so nothing it produced can arrive after the clear.
        """
        try:
            self.tool_executor.shutdown_processes(clear=True)
        finally:
            if self.input_broker is not None:
                self.input_broker.clear_events()

    def _set_rewind_draft(self, prompt: str) -> None:
        """Put the selected, now-removed prompt back in terminal and web editors."""
        self._rewind_draft = prompt
        events = getattr(self, "events", None)
        if events is not None:
            events.publish("draft_set", text=prompt)

    def _print_rewind_preview(
        self, target_id: str, target: dict, plan: CheckoutPlan, prompt: str
    ) -> None:
        """Show what checking out *target_id* would do to history and to files."""
        store = self._session_store
        revision = store.revisions[target_id]
        detail = Table.grid(padding=(0, 1))
        detail.add_column(width=12, style="dim", no_wrap=True)
        detail.add_column(overflow="fold")

        detail.add_row(
            "Revision",
            Text(
                f"{target_id[:10]}  ·  round {target.get('round_id', 0)}  ·  "
                f"{_relative_time(revision['createdAt'])}  ·  saved as {revision['reason']}"
            ),
        )
        detail.add_row("Prompt", Text(prompt))
        detail.add_row(
            "Conversation",
            Text(
                f"{len(self.context.messages)} → {len(target['messages'])} messages, "
                f"round {self.round_id} → {target.get('round_id', 0)}"
            ),
        )
        for line, style in self._dropped_rounds(target_id):
            detail.add_row("", Text(line, style=style))

        if plan:
            change = "would change" if plan.dirty or plan.skipped else "will change"
            detail.add_row(
                "Files",
                Text(f"{plan.files} {change}  (+{plan.added} / -{plan.removed})", style="yellow"),
            )
            for delta in plan.deltas[: self.REWIND_MAX_FILES]:
                detail.add_row(
                    "",
                    Text(f"{delta.op:<7} {delta.path}", style=_OP_STYLES[delta.op]).append(
                        f"   {_line_label(*store.text_stats(delta.before, delta.after))}", style="dim"
                    ),
                )
            hidden = plan.files - self.REWIND_MAX_FILES
            if hidden > 0:
                detail.add_row("", Text(f"… and {hidden} more file(s)", style="dim"))
            if plan.skipped:
                detail.add_row(
                    "",
                    Text(
                        f"! Code cannot be reverted because {len(plan.skipped)} file(s) were not "
                        f"backed up (10 MiB limit): {', '.join(plan.skipped[:5])}",
                        style="bold yellow",
                    ),
                )
            if plan.dirty:
                detail.add_row(
                    "",
                    Text(
                        f"! Code cannot be reverted because {len(plan.dirty)} file(s) changed "
                        f"on disk since they were recorded: {', '.join(plan.dirty[:5])}",
                        style="bold red",
                    ),
                )
        else:
            detail.add_row("Files", Text("no files will change", style="green"))

        self.console.print(detail)

    def _dropped_rounds(self, target_id: str) -> list[tuple[str, str]]:
        """Describe the rounds between the current revision and *target_id*."""
        store = self._session_store
        chain = store.revision_ancestors(self._session_revision_id)
        if target_id not in chain:
            return [("target is on a different branch — messages are replaced, not truncated", "yellow")]

        # Several revisions can share a round (autosave, pre-compaction, pre-rewind);
        # the target's own round is not "dropped", only the rounds built on top of it.
        target_round = store.revisions[target_id]["state"].get("round_id", 0)
        seen: set[int] = {target_round}
        dropped: list[tuple[int, str]] = []
        for revision_id in chain[: chain.index(target_id)]:
            round_id = store.revisions[revision_id]["state"].get("round_id", 0)
            if round_id in seen:
                continue
            seen.add(round_id)
            dropped.append((round_id, store.revision_prompt(revision_id)))
        if not dropped:
            return []

        lines = [(f"{len(dropped)} round(s) will be dropped:", "dim")]
        for round_id, prompt in dropped[: self.REWIND_MAX_DROPPED]:
            lines.append((f"  round {round_id}  {_shorten(prompt, self.REWIND_PROMPT_WIDTH)}", "dim"))
        if len(dropped) > self.REWIND_MAX_DROPPED:
            lines.append((f"  … and {len(dropped) - self.REWIND_MAX_DROPPED} more", "dim"))
        return lines

    def _pick_rewind_mode(self, target: dict, plan: CheckoutPlan) -> str | None:
        """Select a rewind mode from options labelled with their actual effect.

        Returns ``"both"``, ``"conversation"``, ``"code"``, or ``None`` to cancel.
        """
        conversation = f"{len(self.context.messages)} → {len(target['messages'])} messages"
        if not plan or plan.dirty or plan.skipped:
            modes = ["conversation"]
            choices = [
                f"1. Conversation only — {conversation}, files untouched",
                "2. Cancel",
            ]
        else:
            code = f"{plan.files} file(s) reverted (+{plan.added} / -{plan.removed})"
            modes = ["both", "conversation", "code"]
            choices = [
                f"1. Conversation + code — {conversation}, {code}",
                f"2. Conversation only — {conversation}, files untouched",
                f"3. Code only — conversation kept, {code}",
                "4. Cancel",
            ]
        picked = self.console.select(message="Choose rewind mode", choices=choices)
        if picked is None:
            return None
        index = choices.index(picked)
        return modes[index] if index < len(modes) else None

    def _sessions_dir(self) -> Path:
        directory = self._ene_dir() / self.SESSIONS_DIR_NAME
        directory.mkdir(parents=True, exist_ok=True)
        return directory

    def _session_data(self) -> dict:
        return {
            "model": self.model,
            "model_alias": self.model_alias,
            "provider": self.provider_name,
            "round_id": self.round_id,
            "token_totals": self.token_totals,
            "tool_compaction_totals": self.tool_compaction_totals,
            "compaction_totals": self.compaction_totals,
            "system_prompt": self.context.system_prompt.to_wire(),
            "prompt_skills": self._prompt_skills,
            "persona": self.persona.name,
            "persona_digest": self.persona.digest,
            "session_name": getattr(self, "session_name", ""),
            "peers_announced": self._peers_announced,
            "loaded_skills": sorted(self.tool_executor._loaded_skills),
            "skill_loads": self.tool_executor._skill_loads,
            "messages": self.context.messages,
            "compaction_state": asdict(self.context.compaction_state),
            **(
                self._round_session_data()
                if hasattr(self, "_round_session_data") else {}
            ),
        }

    def save_session(self, name: str | None = None, *, reason: str = "autosave") -> Path:
        name = name or self._session_timestamp()
        if self._session_store is None or self._session_store.session_id != name:
            self._session_store = self._session_store_for(name)
            self._session_revision_id = self._session_store.head_id

        changes = self.changes.pending_changes if self.changes and self.changes.session_id == name else []
        code_parent = self.changes.code_revision_id if self.changes and self.changes.session_id == name else None
        revision_id, code_revision_id, _ = self._session_store.commit(
            self._session_data(),
            parent_id=self._session_revision_id,
            code_parent_id=code_parent,
            changes=changes,
            reason=reason,
            session_name=getattr(self, "session_name", ""),
        )
        self._session_revision_id = revision_id
        if self.changes and self.changes.session_id == name:
            self.changes.mark_committed(code_revision_id)
        return self._session_store.history_path

    def load_session(self, name: str, *, store: SessionStore | None = None) -> bool:
        try:
            if store is None:
                store = self._session_store_for(name)
            if not store.exists:
                self.console.error(f"Session not found: {name}")
                return False
            data = store.materialize(store.head_id)
            data["session_name"] = store.summary().get("session_name", "")
        except (OSError, ValueError) as e:
            self.console.error(f"Failed to read session: {e}")
            return False

        # Older/non-live histories may carry a name the registry cannot
        # publish. Reject it while we can still roll back without adopting it.
        validate = getattr(self, "_validate_session_name", None)
        if validate and data["session_name"] and not self.session_name:
            try:
                data["session_name"] = validate(data["session_name"])
            except Exception as exc:
                self.console.error(f"Invalid saved session name: {exc}")
                return False

        try:
            self._restore_session_data(data, store=store)
        except ValueError as e:
            if self._session_store is store:
                # Its messages have been adopted; do not roll back just its identity.
                raise
            self.console.error(f"Failed to restore session: {e}")
            return False

        self.console.system(
            f"Loaded session '{name}' ({len(self.context.messages)} messages, round {self.round_id}, "
            f"revision {self._session_revision_id[:10]})"
        )
        self._replay_context()
        return True

    def _restore_session_data(self, data: dict, *, store: SessionStore | None = None) -> None:
        persona = self.persona
        saved_persona = data.get("persona")
        if saved_persona:
            persona = get_persona(saved_persona, personas=self.personas, allow_prefix=False)
        # Sessions saved before compaction state was carried structurally simply
        # start empty; the next pass rebuilds it from whatever history remains.
        carried = data.get("compaction_state") or {}
        compaction_state = CompactionState(
            original_request=carried.get("original_request", ""),
            user_messages=tuple(carried.get("user_messages", ())),
            omitted_user_messages=carried.get("omitted_user_messages", 0),
            summary=carried.get("summary", ""),
            read_files=tuple(carried.get("read_files", ())),
            modified_files=tuple(carried.get("modified_files", ())),
            skills=tuple(carried.get("skills", ())),
            plan=tuple(
                (str(item[0]), str(item[1]))
                for item in carried.get("plan", ())
                if isinstance(item, (list, tuple)) and len(item) == 2
            ),
            transcripts=tuple(carried.get("transcripts", ())),
        )
        # Read the snapshot as a pair. Older revisions may have prompt text
        # but no catalog baseline; an empty saved catalog, however, is known.
        saved_prompt = data.get("system_prompt")
        prompt_text = (
            saved_prompt.get("content")
            if isinstance(saved_prompt, dict) and saved_prompt.get("role") == "system"
            else None
        )
        prompt_skills = data.get("prompt_skills")
        if not isinstance(prompt_skills, dict) or not all(
            isinstance(k, str) and isinstance(v, str) for k, v in prompt_skills.items()
        ):
            prompt_skills = None
        messages = data["messages"]
        revision_id = data["revision_id"] if store is not None else None
        # Resource teardown can raise. Leave the outgoing conversation intact
        # until it succeeds, then adopt the messages and their owner together.
        self.tool_executor.reset_skill_tools()
        self.tool_executor.clear_file_observations()
        self.context.replace_messages(messages)
        if store is not None:
            outgoing = getattr(self, "_session_id", None)
            self._session_store = store
            self._session_revision_id = revision_id
            self._session_id = store.session_id
            if outgoing and outgoing != self._session_id:
                # Only reset after adoption, but before rendering the target's
                # diagnostics, round stats and plan onto the new timeline.
                self.console.reset_timeline()
        saved_model = data.get("model", "")
        saved_provider = data.get("provider", "openai")
        if saved_model != self.model or saved_provider != self.provider_name:
            self.console.system(
                f"Note: session was saved with '{saved_provider}/{saved_model}', "
                f"current model is '{self.provider_name}/{self.model}'"
            )
        saved_digest = data.get("persona_digest")
        if saved_persona and saved_digest and saved_digest != persona.digest:
            self.console.warn(f"Persona '{saved_persona}' changed since this session was saved.")
        self.context.compaction_state = compaction_state
        self.round_id = data.get("round_id", 0)
        if not getattr(self, "session_name", ""):
            self.session_name = data.get("session_name", "")
        self.persona = persona
        self.presence.update(session=self.session_name, persona=persona.name)
        if isinstance(prompt_text, str):
            self.system_prompt = prompt_text
            self._prompt_skills = prompt_skills
        else:
            self.system_prompt = self._build_system_prompt()
        self.context.system_prompt.content = self.system_prompt
        self._sync_skill_catalog()
        if "peers_announced" in data:
            self._peers_announced = bool(data["peers_announced"])
        else:  # Histories saved before the flag was persisted.
            self._peers_announced = any(
                m.is_user and m.text in PEER_NOTICE_TEXTS for m in messages
            )
        self.token_totals.update(data.get("token_totals") or {})
        self.tool_compaction_totals.update(data.get("tool_compaction_totals") or {})
        self.compaction_totals.update(data.get("compaction_totals") or {})
        restore_rounds = getattr(self, "_restore_round_history", None)
        if restore_rounds is not None:
            restore_rounds(data)

        available = set(self.skills)
        self.tool_executor._loaded_skills = {
            name for name in data.get("loaded_skills", []) if name in available
        }
        for name in list(self.tool_executor._loaded_skills):
            error = self.tool_executor._register_skill_tools(name, self.skills[name].get("dir"))
            if error is not None:
                self.console.warn(error)
                self.tool_executor._loaded_skills.discard(name)
        self.tool_executor._skill_loads = {
            name: count for name, count in (data.get("skill_loads") or {}).items()
            if isinstance(count, int)
        }
        self._sync_plan()

    def _sync_plan(self) -> None:
        """Re-derive the live plan from the conversation and republish it.

        Called whenever history is replaced wholesale (load, rewind, fork,
        clear, a retried round), so every client shows the restored plan.
        """
        plan = plan_from_history(
            self.context.messages, self.context.compaction_state.plan_steps()
        )
        self.tool_executor.plan = plan
        with getattr(self.console, "command_output", nullcontext)(False):
            self.console.plan_update(plan, replay=True)


    def _install_change_tracker(self) -> None:
        work_dir = self.tool_executor._work_dir or os.getcwd()
        if self.changes is not None:
            self.changes.close()
        code_revision_id = None
        if self._session_store and self._session_store.exists:
            code_revision_id = self._session_store.materialize(self._session_revision_id).get("code_revision_id")
        self.changes = self._create_change_tracker(
            self._session_id, work_dir, self._session_store, code_revision_id
        )
        self.tool_executor._change_tracker = self.changes
        self.tool_executor._get_round_id = lambda: self.round_id

    def _replay_context(self):
        """Replay the conversation, not the answer of the command that loaded it."""
        from ene.context import SUMMARY_MARKER
        from ene.replay import HiddenMessages, compact_replay, hidden_message

        def is_summary(msg) -> bool:
            return msg.is_user and msg.text.startswith(SUMMARY_MARKER)

        msgs = compact_replay(
            self.context.messages,
            is_user=lambda msg: (
                (msg.is_user_input or msg.is_inbox) and not is_summary(msg)
            ),
            is_assistant=lambda msg: msg.is_assistant or is_summary(msg),
            has_text=lambda msg: bool(msg.text.strip()),
        )
        if not msgs:
            return

        with getattr(self.console, "command_output", nullcontext)(False):
            self.console.system("── Session context (replay) ──")
            for msg in msgs:
                if isinstance(msg, HiddenMessages):
                    self.console.system(hidden_message(msg.count))
                elif is_summary(msg):
                    # Only one handoff is ever in context; show the model-written
                    # part, as it was shown when the compaction ran.
                    summary = self.context.compaction_state.summary
                    self.console.response(
                        summary or msg.text.removeprefix(SUMMARY_MARKER).strip(),
                        created_at=None,
                    )
                elif msg.is_inbox:
                    from ene.backend.inbox import parse_inbox_payload

                    self.console.user_input(
                        msg.display,
                        source="inbox",
                        created_at=msg.created_at,
                        inbox=parse_inbox_payload(msg.text),
                    )
                elif msg.is_user:
                    self.console.user_input(msg.display, created_at=msg.created_at)
                else:
                    self.console.response(
                        msg.text, created_at=msg.created_at, model=msg.model
                    )
            self.console.system("── End of replay ──")

