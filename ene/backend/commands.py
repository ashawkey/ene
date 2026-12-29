"""Interactive slash commands for :class:`LLMAgent`."""

import json
import math
import time
from contextlib import contextmanager, nullcontext
from pathlib import Path

from rich.cells import cell_len, set_cell_size
from rich.markup import escape

from ene.context import (
    SUMMARY_MARKER,
    build_tool_name_index,
    resolve_compaction_ratio,
)
from ene.messages import ORIGIN_SKILL_CATALOG, Message
from ene.models import (
    REASONING_EFFORTS,
    coerce_reasoning_effort,
    parse_configured_reasoning_efforts,
    resolve_model_alias,
    resolve_model_profile,
)
from ene.providers import (
    AuthInteraction,
    CompletionRequest,
    ProviderSettings,
    create_provider,
)
from ene.personas import DEFAULT_PERSONA, PersonaInfo, discover_personas, get_persona
from ene.tools.constants import MAX_PROCESS_LOG_TAIL_CHARS
from ene.tools.registry import BUILTIN_SOURCE
from ene.utils.interrupt import RequestInterrupted, run_interruptible
from ene.utils.io import EVENT_TEXT_LIMIT, is_slash_command


def _available_reasoning_efforts(agent) -> tuple[str, ...]:
    if hasattr(agent, "supported_reasoning_efforts"):
        return agent.supported_reasoning_efforts
    return getattr(agent.profile, "reasoning_efforts", ())


def _effort_source_label(agent) -> str:
    if hasattr(agent, "_reasoning_source_label"):
        return agent._reasoning_source_label()
    return agent.profile.reasoning or "configured"


_RECAP_INPUT_MAX_CHARS = 24_000
_RECAP_MAX_OUTPUT_TOKENS = 128
_RECAP_TIMEOUT_SECONDS = 60
_TRANSLATION_LANGUAGES = {"cn": "Simplified Chinese", "en": "English"}
# Web/terminal event rendering happens at a fixed 120 columns, so rows wider
# than that wrap and stop being one line per context message.
_CONTEXT_LIST_WIDTH = 120
# Row width of the listing sent to clients that wrap lines themselves (Web UI).
_CONTEXT_WIDE_WIDTH = 320
_CONTEXT_PREVIEW_MIN = 24
# Each published event field is clipped at EVENT_TEXT_LIMIT characters, which
# would silently drop the *newest* messages of a long listing. Emitting the
# listing in chunks well under that limit keeps the whole context visible.
_CONTEXT_CHUNK_CHARS = EVENT_TEXT_LIMIT // 4


def _fit_segments(segments: list[tuple[str, str]], budget: int) -> str:
    """Render ``(style, text)`` segments as markup clipped to *budget* cells."""
    parts = []
    for style, text in segments:
        if budget <= 0:
            break
        if cell_len(text) > budget:
            text = set_cell_size(text, max(budget - 3, 1)).rstrip() + "..."
        budget -= cell_len(text)
        text = escape(text)
        parts.append(f"[{style}]{text}[/{style}]" if style else text)
    return "".join(parts)


def _context_role(message: Message) -> str:
    """Role label for /context; delivered notifications are not user input."""
    if message.origin == ORIGIN_SKILL_CATALOG:
        return "catalog"
    return "inbox" if message.is_inbox else message.role


def _format_elapsed(seconds: float) -> str:
    """Compact wall-clock age for process listings."""
    total = max(0, math.ceil(seconds))
    hours, remainder = divmod(total, 3600)
    minutes, seconds = divmod(remainder, 60)
    if hours:
        return f"{hours}h {minutes:02d}m"
    if minutes:
        return f"{minutes}m {seconds:02d}s"
    return f"{seconds}s"


class AgentCommandsMixin:
    @contextmanager
    def _round_timer(self, *, record: bool = True):
        """Time one round for the status bar and, unless *record* is false,
        record its statistics (see :mod:`ene.backend.rounds`)."""
        timer = getattr(self.console, "round_timer", None)
        track = getattr(self, "_track_round", None) if record else None
        with timer() if timer is not None else nullcontext():
            with track() if track is not None else nullcontext():
                yield

    # Single source of truth for slash commands: name → help line.
    # Drives dispatch (COMMANDS), /help output, and terminal auto-completion.
    COMMAND_HELP = {
        "help": "Show this help message",
        "context": "List context; user|assistant filters; <id> shows one in full (-1 is the newest)",
        "system_prompt": "Print the current full system prompt",
        "compact": "Force context compaction via LLM summarization",
        "recap": "Summarize the conversation's task in one sentence",
        "export": "Export the last assistant response (/export <path/filename>)",
        "tr": "Translate the last assistant response (/tr [cn|en], default cn)",
        "continue": "Resume an unfinished round without adding a user message",
        "usage": "Show token usage for this session and recent rounds",
        "ps": "List processes; /ps <label|id> [tail-chars] inspects; /ps stop <label|id> stops",
        "agents": "List ene agents working in this workspace",
        "model": "Show or switch LLM model (/model <name>)",
        "login": "Log in to an OAuth provider (/login [provider|model-alias])",
        "logout": "Remove stored OAuth credentials (/logout [provider|model-alias])",
        "auth": "Show authentication status (/auth [provider|model-alias])",
        "effort": "Show or set reasoning effort (/effort <level>)",
        "skills": "List skills; /skills <name> to load one, /skills reload to re-scan",
        "tools": "List registered tools; /tools <name> inspects one tool's schema",
        "persona": "List/switch personas by name or prefix; /persona reload to re-scan",
        "wait": "Send a prompt after the current round, optionally delayed (/wait [30s|5m|1h] <prompt>)",
        "retry": "Drop the latest user turn and send its prompt again",
        "rewind": "Return to before a user prompt, edit it, then branch",
        "fork": "Open a new session from an earlier turn, even while working (/fork [name])",
        "resume": "Save current, then resume a previous session (/resume [session_id])",
        "name": "Show or set the live session name (/name [name])",
        "star": "Star or unstar this session (/star [on|off])",
        "exit": "Exit the agent (also: /quit)",
        "quit": "Exit the agent (alias of /exit)",
    }
    COMMANDS = set(COMMAND_HELP)

    # Commands that answer while an agent round is in flight instead of queueing
    # behind it. A round owns the conversation, the provider, and the terminal
    # prompt, so only commands that do not mutate conversation/provider state
    # (including managed-process controls) or affect only the *next* API call qualify.
    INSTANT_COMMANDS = frozenset({
        "help", "usage", "ps", "agents", "context", "system_prompt", "tools",
        "auth", "effort", "name", "star",
    })
    # The same, but only in their bare inspection/listing form: given an
    # argument these mutate state used or persisted by the running round.
    INSTANT_LISTING_COMMANDS = frozenset({"model", "persona", "skills"})
    # Commands rejected, rather than queued, while the agent is working: their
    # answer is only meaningful for the conversation as it is right now.
    IDLE_ONLY_COMMANDS = frozenset({"tr"})

    def check_submission(self, text: str) -> None:
        """Raise ``ValueError`` when *text* cannot be accepted right now."""
        if not is_slash_command(text):
            return
        cmd = text.split(maxsplit=1)[0][1:].lower()
        cancellation = getattr(self, "cancellation", None)
        if (
            cmd in self.IDLE_ONLY_COMMANDS
            and cancellation is not None
            and cancellation.operation_id is not None
        ):
            raise ValueError(
                f"/{cmd} is unavailable while the agent is working; "
                "try again when it finishes."
            )

    def is_instant_command(self, raw: str) -> bool:
        """Whether ``raw`` can run now rather than queue behind a live round."""
        if not is_slash_command(raw):
            return False
        parts = raw.split(maxsplit=1)
        cmd = parts[0][1:].lower()
        if cmd in self.COMMANDS:
            if cmd in self.INSTANT_COMMANDS:
                return True
            return cmd in self.INSTANT_LISTING_COMMANDS and len(parts) == 1
        if cmd in getattr(self, "skills", {}):
            # Explicit skill invocation starts a model round.
            return False
        # A typo is worth reporting immediately rather than after the round.
        return True

    def _handle_command(self, raw: str) -> bool:
        """Handle a /command.  Returns True if the agent loop should stop."""
        command_output = getattr(self.console, "command_output", None)
        name = raw.split(maxsplit=1)[0].lower()
        with command_output(name=name) if command_output is not None else nullcontext():
            try:
                return self._dispatch_command(raw)
            except Exception as exc:
                # Keep unexpected failures inside the same privacy boundary as
                # expected errors; the outer round handler has no command origin.
                self.console.warn(f"{name} failed: {exc}", exc_info=getattr(self, "verbose", False))
                return False

    def _dispatch_command(self, raw: str) -> bool:
        cmd = raw.split()[0][1:].lower()

        if cmd in ("exit", "quit"):
            return True

        if cmd == "help":
            self._cmd_help()
        elif cmd == "compact":
            self._cmd_compact()
        elif cmd == "recap":
            self._cmd_recap(raw)
        elif cmd == "export":
            self._cmd_export(raw)
        elif cmd == "tr":
            self._cmd_tr(raw)
        elif cmd == "continue":
            self._cmd_continue(raw)
        elif cmd == "usage":
            self._cmd_usage()
        elif cmd == "ps":
            self._cmd_ps(raw)
        elif cmd == "agents":
            self._cmd_agents()
        elif cmd == "resume":
            self._cmd_resume(raw)
        elif cmd == "name":
            self._cmd_name(raw)
        elif cmd == "star":
            self._cmd_star(raw)
        elif cmd == "model":
            self._cmd_model(raw)
        elif cmd == "login":
            self._cmd_login(raw)
        elif cmd == "logout":
            self._cmd_logout(raw)
        elif cmd == "auth":
            self._cmd_auth(raw)
        elif cmd == "effort":
            self._cmd_effort(raw)
        elif cmd == "context":
            self._cmd_context(raw)
        elif cmd == "system_prompt":
            self._cmd_system_prompt()
        elif cmd == "retry":
            self._cmd_retry(raw)
        elif cmd == "rewind":
            self._cmd_rewind(raw)
        elif cmd == "fork":
            self._cmd_fork(raw)
        elif cmd == "skills":
            self._cmd_skills(raw)
        elif cmd == "tools":
            self._cmd_tools(raw)
        elif cmd == "persona":
            self._cmd_persona(raw)
        elif cmd not in self.COMMANDS:
            self.console.warn(f"Unknown command: /{cmd}. Type /help for available commands.")

        return False

    def _slash_command_help(self) -> dict[str, str]:
        """Return built-in commands plus currently discovered skills."""
        commands = dict(self.COMMAND_HELP)
        for name, info in getattr(self, "skills", {}).items():
            if name not in commands:
                commands[name] = f"Skill — {info.get('description', '')}"
        return commands

    def _refresh_slash_commands(self) -> None:
        """Refresh completion data without replacing the terminal's shared dict."""
        commands = self._slash_command_help()
        if hasattr(self, "_slash_commands"):
            self._slash_commands.clear()
            self._slash_commands.update(commands)
        else:
            self._slash_commands = commands
        if self.events is not None:
            self.events.publish("commands", commands=commands)

    def _cmd_help(self):
        width = max(len(name) for name in self.COMMAND_HELP) + 1  # +1 for the slash
        lines = ["  [cyan]!<cmd>[/cyan]" + " " * (width - 5) + "— Run a shell command directly (e.g. !ls, !git diff)"]
        for name, desc in self.COMMAND_HELP.items():
            if name == "quit":  # alias of /exit, already mentioned there
                continue
            lines.append(f"  [cyan]/{name}[/cyan]{' ' * (width - len(name))}— {desc}")
        self.console.print(
            "[bold blue]Available commands:[/bold blue]\n"
            "\n"
            + "\n".join(lines)
            + "\n\n"
            "  Press [bold]Enter[/bold] to send, [bold]Escape → Enter[/bold] for a newline.\n"
            "  Invoke a discovered skill with [cyan]/<skill-name> [optional task][/cyan].\n"
            "  While the agent is working, messages queue and further messages append;\n"
            "  commands that do not touch the conversation (such as /usage and\n"
            "  /context) run right away."
        )

    def _cmd_compact(self):
        if len(self.context.messages) <= 2:
            self.console.system("Not enough messages to compact.")
            return
        # Inside an operation so Escape can cancel the summarization round-trip;
        # CancellationToken.cancel() is a no-op when no operation is active.
        with self._operation("manual compaction"):
            try:
                self._run_compaction("Manual compaction requested")
            except RequestInterrupted:
                self.console.system("Compaction cancelled.")

    def _recap_input(self) -> str:
        """Render a bounded, user-focused view of the current conversation."""
        requests: list[str] = []
        state = self.context.compaction_state
        # Compaction removes the user's messages from history but carries them
        # verbatim, so they still count as requests.
        live = [
            message.display for message in self.context.messages
            if message.is_user_input and not message.text.startswith(SUMMARY_MARKER)
        ]
        for text in (state.original_request, *state.user_messages, *live):
            text = text.strip()
            if text and text not in requests:
                requests.append(text)

        if not requests:
            return ""

        opening_limit = (
            _RECAP_INPUT_MAX_CHARS // 2 if len(requests) > 1
            else _RECAP_INPUT_MAX_CHARS
        )
        opening = requests[0][:opening_limit]
        remaining = _RECAP_INPUT_MAX_CHARS - len(opening)
        recent: list[str] = []
        for text in reversed(requests[1:]):
            if remaining <= 0:
                break
            kept = text[:remaining]
            if kept:
                recent.append(kept)
                remaining -= len(kept)

        parts = [f"Opening request:\n{opening}"]
        if recent:
            parts.append(
                "Later user requests (chronological):\n"
                + "\n\n".join(reversed(recent))
            )
        return "\n\n".join(parts)

    def _recap_provider(self):
        """Return the configured recap provider, model, and ownership flag."""
        from ene.config import conf

        alias = conf.get("recap_model")
        if alias is None:
            return self.provider, self.model, False
        if not isinstance(alias, str) or not alias.strip():
            raise ValueError("'recap_model' must be a non-empty model alias")
        alias = alias.strip()
        model_conf = conf.get("openai", {}).get(alias)
        if not isinstance(model_conf, dict):
            raise ValueError(
                f"Recap model '{alias}' not found under 'openai' in the configuration"
            )
        model = model_conf.get("model", alias)
        profile = resolve_model_profile(model, model_conf.get("model_profile"))
        provider_name = model_conf.get("provider", "openai")
        provider = create_provider(provider_name, ProviderSettings(
            api_key=model_conf.get("api_key", ""),
            base_url=model_conf.get("base_url", ""),
            api=model_conf.get("api", "chat_completions"),
            reasoning_style=profile.reasoning,
            reasoning_efforts=profile.reasoning_efforts or None,
        ))
        return provider, model, True

    def _cmd_recap(self, raw: str = "/recap") -> None:
        """Summarize the user-authored task without changing conversation state."""
        if len(raw.split()) != 1:
            self.console.warn("Usage: /recap")
            return
        recap_input = self._recap_input()
        if not recap_input:
            self.console.system("There is no conversation to recap yet.")
            return

        provider = None
        owned = False
        try:
            provider, model, owned = self._recap_provider()
            prompt = (
                "Write exactly one concise plain-text sentence that reminds the user "
                "what this conversation is about and what task they are trying to "
                "complete. Base it primarily on the user's requests below. Do not "
                "mention tools, implementation process, this instruction, or that you "
                "are summarizing a conversation.\n\n"
                f"{recap_input}"
            )
            text = self._side_completion(
                provider, model, prompt,
                label="conversation recap",
                spinner="Recapping",
                max_output_tokens=_RECAP_MAX_OUTPUT_TOKENS,
                timeout=_RECAP_TIMEOUT_SECONDS,
            )
            recap = " ".join(text.split())
            if not recap:
                raise RuntimeError("Recap provider returned no text")
            self.console.print(f"Recap: {recap}", markup=False)
        except RequestInterrupted:
            self.console.system("Recap cancelled.")
        except Exception as e:
            self.console.warn(f"Could not generate recap: {e}")
        finally:
            if owned and provider is not None:
                provider.close()

    def _side_completion(
        self,
        provider,
        model: str,
        prompt: str,
        *,
        label: str,
        spinner: str,
        max_output_tokens: int,
        timeout: float | None,
    ) -> str:
        """Run one cancellable request outside the conversation and return its text.

        Nothing is added to the context; only token usage is accounted.
        """
        with self._operation(label):
            with self.console.thinking(label=spinner, progress=True):
                result = run_interruptible(
                    lambda: provider.complete(CompletionRequest(
                        model=model,
                        messages=[Message.user(prompt)],
                        stream=False,
                        max_output_tokens=max_output_tokens,
                        reasoning_effort="low",
                        timeout=timeout,
                    )),
                    self.cancellation,
                    on_cancel=provider.cancel,
                )
        if self.cancellation is not None and self.cancellation.cancelled:
            raise RequestInterrupted()
        if result.usage is not None:
            self._accumulate_usage(result.usage)
        return result.message.text

    def _cmd_tr(self, raw: str = "/tr") -> None:
        """Translate the last assistant response without changing conversation state."""
        parts = raw.split()
        code = parts[1].lower() if len(parts) == 2 else "cn"
        if len(parts) > 2 or code not in _TRANSLATION_LANGUAGES:
            self.console.warn("Usage: /tr [cn|en]")
            return
        language = _TRANSLATION_LANGUAGES[code]
        source = self._last_assistant_text()
        if source is None:
            self.console.system("There is no assistant response to translate yet.")
            return

        provider = None
        owned = False
        try:
            provider, model, owned = self._recap_provider()
            prompt = (
                f"Translate the text below into {language}. Output only the "
                "translation, with no preamble or notes. Preserve the Markdown "
                "structure, and keep code blocks, inline code, commands, file "
                "paths, identifiers, and URLs unchanged. If the text is already in "
                f"{language}, return it unchanged.\n\n"
                f"<text>\n{source}\n</text>"
            )
            text = self._side_completion(
                provider, model, prompt,
                label="translation",
                spinner="Translating",
                max_output_tokens=self._summary_output_cap(model, owned, len(prompt)),
                # The provider default, like compaction: a long reply takes a
                # while to translate, and Escape still cancels.
                timeout=None,
            ).strip()
            if not text:
                raise RuntimeError("Translation provider returned no text")
            self.console.markdown(f"**Translation ({language}):**\n\n{text}")
        except RequestInterrupted:
            self.console.system("Translation cancelled.")
        except Exception as e:
            self.console.warn(f"Could not translate: {e}")
        finally:
            if owned and provider is not None:
                provider.close()

    def _last_assistant_text(self) -> str | None:
        """Text of the newest assistant message that has any."""
        return next(
            (
                message.text
                for message in reversed(self.context.messages)
                if message.is_assistant and message.text
            ),
            None,
        )

    def _cmd_export(self, raw: str = "/export") -> None:
        """Write the most recent assistant response to a file."""
        parts = raw.split(maxsplit=1)
        if len(parts) != 2 or not parts[1].strip():
            self.console.warn("Usage: /export <path/filename>")
            return

        response = self._last_assistant_text()
        if response is None:
            self.console.warn("There is no assistant response to export yet.")
            return

        path = Path(parts[1].strip()).expanduser()
        if not path.is_absolute():
            path = Path(self.work_dir) / path
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(response, encoding="utf-8")
        except OSError as e:
            self.console.warn(f"Could not export assistant response: {e}")
            return

        self.console.system(f"Exported the last assistant response to {path}.")

    def _cmd_continue(self, raw: str = "/continue"):
        """Resume a transcript that is waiting for an assistant response."""
        if len(raw.split()) != 1:
            self.console.warn("Usage: /continue")
            return

        messages = self.context.messages
        index = len(messages) - 1
        while index >= 0 and messages[index].origin == ORIGIN_SKILL_CATALOG:
            index -= 1
        if index < 0:
            self.console.warn("There is no unfinished round to continue.")
            return

        last = messages[index]
        role = last.role
        if role == "assistant":
            if last.tool_calls:
                self.console.warn(
                    "The last assistant message has unresolved tool calls; "
                    "cannot continue safely."
                )
                return
            if last.text.strip():
                self.console.warn("The last round is already complete; nothing to continue.")
                return
            # An assistant turn with neither text nor tool calls left the task
            # mid-flight (reasoning-only round); resuming from it is exactly
            # what /continue is for.
        elif role == "tool":
            # All calls from the preceding assistant message must have results;
            # sending a partial tool batch is invalid for provider APIs.
            result_ids = set()
            while index >= 0 and messages[index].is_tool:
                result_ids.add(messages[index].tool_call_id)
                index -= 1
            calls = messages[index].tool_calls if index >= 0 else []
            call_ids = {call.id for call in calls}
            if not call_ids or result_ids != call_ids:
                self.console.warn(
                    "The last assistant message has unresolved tool calls; "
                    "cannot continue safely."
                )
                return
        elif role != "user":
            self.console.warn("The current conversation state cannot be continued.")
            return

        self.console.rule()
        with self._round_timer():
            with self._operation("agent response"):
                self.get_response()
        try:
            self.save_session(self._session_id, reason="round")
        except Exception as e:
            self.console.warn(f"Could not save continued round: {e}")

    def stop_managed_process(
        self, process_id: str, label: str | None = None, *, expected_turn: int | None = None,
    ) -> dict:
        """Stop an exact target; a cancellation request alone does not confirm exit."""
        has_subagent = getattr(self.tool_executor, "has_subagent", None)
        if expected_turn is not None:
            # A deferred stop of turn N must not cancel turn N+1 of the same
            # subagent. Claim it under the same locks as completion and resume;
            # stop_requested prevents a resume while the slow stop runs unlocked.
            manager = self.tool_executor.subagents
            with manager._lock:
                record = manager._records.get(process_id)
            if record is None:
                return {"ok": False, "error": "The selected subagent no longer exists."}
            with record.notify_lock, manager._lock:
                if (manager._records.get(process_id) is not record
                        or not record.running or record.turns != expected_turn):
                    return {"ok": False, "error": "The selected subagent turn is no longer running."}
                record.stop_requested = True
            result = manager.stop(process_id)
            noun = "subagent"
        elif callable(has_subagent) and has_subagent(process_id):
            result = self.tool_executor.stop_subagent(process_id)
            noun = "subagent"
        else:
            result = self.tool_executor.execute("stop_process", {"process_id": process_id}, user_command=True)
            noun = "process"
        suffix = f" ({label})" if label else ""
        if not result["success"]:
            error = result["error"]
        elif result.get("status") != "exited":
            error = f"Stop requested for {noun} {process_id}{suffix}; exit is not confirmed."
        else:
            self.console.system(f"Stopped {noun} {process_id}{suffix}.")
            return {"ok": True}
        self.console.warn(error)
        return {"ok": False, "error": error}

    def _cmd_ps(self, raw: str) -> None:
        """List, inspect, or stop a managed process by ID or label."""
        parts = raw.split(maxsplit=1)
        activity = self.tool_executor.process_activity()

        def exact_matches(value: str):
            return [
                item for item in activity
                if item["process_id"] == value or item.get("label") == value
            ]

        def resolve_matches(value: str):
            matches = exact_matches(value)
            labels = [item for item in activity if item.get("label")]
            if not matches:
                matches = [
                    item for item in labels
                    if item["label"].lower().startswith(value.lower())
                ]
            if not matches:
                matches = [
                    item for item in labels if value.lower() in item["label"].lower()
                ]
            return matches

        def one_match(value: str):
            matches = resolve_matches(value)
            if not matches:
                self.console.warn(f"No process matches: {value}")
                return None
            if len(matches) > 1:
                names = ", ".join(
                    item.get("label") or item["process_id"] for item in matches
                )
                self.console.warn(f"Ambiguous process '{value}': {names}")
                return None
            return matches[0]

        if len(parts) == 1:
            if not activity:
                self.console.system("No managed background processes.")
                return
            lines = []
            for item in activity:
                display = item.get("label") or " ".join(item["command"].split())
                display = display[:97] + "..." if len(display) > 100 else display
                status = item["status"]
                if status == "exited":
                    status += f" ({item['exit_code']})"
                lines.append(
                    f"  [cyan]{escape(item['process_id'])}[/cyan] "
                    f"[bold]{status}[/bold] "
                    f"{_format_elapsed(item['elapsed_seconds'])}  {escape(display)}"
                )
                if item["last_line"]:
                    lines.append(f"    └ {escape(item['last_line'])}")
            self.console.print(
                "[bold blue]Background processes:[/bold blue]\n" + "\n".join(lines)
            )
            return

        argument = " ".join(parts[1].split())
        stop_parts = argument.split(maxsplit=1)
        if stop_parts[0].lower() == "stop":
            if len(stop_parts) == 1:
                self.console.warn("Usage: /ps stop <label|process-id>")
                return
            process = one_match(stop_parts[1])
            if process is None:
                return
            self.stop_managed_process(process["process_id"], process.get("label"))
            return

        target = argument
        tail_chars = 8000
        matches = exact_matches(target)
        if not matches:
            possible_target, separator, possible_tail = target.rpartition(" ")
            if separator:
                try:
                    requested_tail = int(possible_tail)
                except ValueError:
                    pass
                else:
                    if requested_tail < 0:
                        self.console.warn("Usage: /ps [label|process-id] [tail-chars]")
                        return
                    target = possible_target
                    tail_chars = min(requested_tail, MAX_PROCESS_LOG_TAIL_CHARS)
                    matches = exact_matches(target)
        if not matches:
            matches = resolve_matches(target)
        process_match = one_match(target) if len(matches) != 1 else matches[0]
        if process_match is None:
            return

        result = self.tool_executor.inspect_processes(
            process_id=process_match["process_id"], log_tail_chars=tail_chars
        )
        if not result["success"]:
            self.console.warn(result["error"])
            return
        process = result["processes"][0]
        details = []
        if process.get("label"):
            details.append(f"  label: {escape(process['label'])}")
        details.extend((
            f"  command: {escape(process['command'])}",
            f"  cwd: {escape(process['cwd'])}",
            f"  log: {escape(process['log_path'])}",
        ))
        self.console.print("[bold blue]Background process:[/bold blue]\n" + "\n".join(details))
        tail = process.get("log_tail", "")
        if tail:
            prefix = "... (tail truncated)\n" if process.get("log_tail_truncated") else ""
            self.console.print(
                f"[bold blue]Recent output:[/bold blue]\n{escape(prefix + tail)}"
            )
        else:
            self.console.print("[dim]No output captured yet.[/dim]")

    def _cmd_agents(self) -> None:
        """List ene agents sharing this workspace, this session included."""
        peers = self.presence.refresh()
        now = time.time()

        def describe(model: str, persona: str, session: str) -> str:
            parts = [item for item in (model, persona, session) if item]
            return " · ".join(escape(part) for part in parts) or "—"

        def display_id(runtime_id: str, presence_id: str) -> str:
            return f"#{escape(runtime_id)}" if runtime_id else f"presence:{escape(presence_id[:8])}"

        presence = self.presence
        lines = [
            f"  [cyan]{display_id(presence.runtime_id, presence.agent_id)}[/cyan] "
            f"[bold]this session[/bold] "
            f"{_format_elapsed(now - presence.started_at)}  "
            f"{describe(presence.model, presence.persona, presence.session)}"
        ]
        for peer in peers:
            lines.append(
                f"  [cyan]{display_id(peer.runtime_id, peer.agent_id)}[/cyan] "
                f"[bold]pid {peer.pid}[/bold] "
                f"{_format_elapsed(now - peer.started_at)}  "
                f"{describe(peer.model, peer.persona, peer.session)}"
            )
        self.console.print(
            f"[bold blue]Agents in {escape(self.work_dir)}:[/bold blue]\n"
            + "\n".join(lines)
        )
        if not peers:
            self.console.print(
                "[dim]No other ene agent is working in this workspace.[/dim]"
            )

    def _cmd_usage(self):
        ctx_tokens = self._context_tokens()
        ctx_pct = ctx_tokens / self.context_length * 100 if self.context_length else 0
        basis = "measured" if self.token_estimator.anchored else "estimated"

        output_tokens = self.token_totals["completion"]
        thinking_tokens = min(self.token_totals["reasoning"], output_tokens)
        response_tokens = max(0, output_tokens - thinking_tokens)
        self.console.print(
            f"[bold blue]Session usage (round {self.round_id}):[/bold blue]\n"
            f"  Total tokens   : {self.token_totals['total']}\n"
            f"  Prompt tokens  : {self.token_totals['prompt']}  (cached: {self.token_totals['cached_prompt']})\n"
            f"  Output tokens  : {output_tokens}  (thinking: {thinking_tokens}, response: {response_tokens})\n"
            f"  Context window : ~{ctx_tokens} / {self.context_length} tokens [{ctx_pct:.0f}%, {basis}]\n"
            f"  Messages       : {len(self.context.messages)}\n"
            f"  Tool compaction: {self._tool_compaction_summary()}\n"
            f"  Compactions    : {self._compaction_summary()}"
        )
        round_lines = getattr(self, "_round_usage_lines", None)
        if round_lines is not None:
            lines = round_lines()
            if lines:
                self.console.print("\n".join(lines), markup=False)

        skill_loads = self.tool_executor._skill_loads
        if skill_loads:
            summary = ", ".join(
                f"{n} ({c}\u00d7)"
                for n, c in sorted(skill_loads.items(), key=lambda kv: (-kv[1], kv[0]))
            )
            self.console.print(f"  Skills loaded  : {summary}")

    def _cmd_tools(self, raw: str = "/tools") -> None:
        """List registered tools or inspect a single tool's full schema.

        Usage: ``/tools`` (list) | ``/tools <name>`` (inspect).
        """
        parts = raw.split()
        if len(parts) > 2:
            self.console.warn("Usage: /tools [name]")
            return

        entries = self.tool_executor.registry.inspect(
            persona_tools=self.persona.tools,
            supports_image=self.profile.supports_image_input,
            interactive=not self.exec_mode,
            delegation=self.allow_delegation,
            peers=self.tool_executor.peer_runtime_id is not None,
        )

        if len(parts) == 2:
            target = parts[1]
            match = next(
                (entry for entry in entries if entry[0].name == target),
                None,
            )
            if match is None:
                self.console.warn(
                    f"Tool '{target}' is not registered. Use /tools to list available tools."
                )
                return
            spec, advertised, reasons = match
            source = "built-in" if spec.source == BUILTIN_SOURCE else f"skill:{spec.source}"
            status = (
                "[green]advertised[/green]"
                if advertised
                else f"[yellow]hidden[/yellow] ({escape(', '.join(reasons))})"
            )
            concurrency = "read-only / parallel" if spec.concurrency_safe else "serial"
            fn = spec.schema.get("function", {})
            description = fn.get("description", "")
            params_json = json.dumps(fn.get("parameters", {}), indent=2, ensure_ascii=False)
            lines = [
                f"[bold blue]Tool:[/bold blue] [cyan]{escape(spec.name)}[/cyan]",
                f"  Source      : {escape(source)}",
                f"  Status      : {status}",
                f"  Execution   : {concurrency}",
            ]
            if spec.gate:
                lines.append(f"  Gate        : {escape(spec.gate)}")
            if description:
                lines.append("")
                lines.append(escape(description))
            lines.append("")
            lines.append("[bold blue]Parameters:[/bold blue]")
            lines.append(escape(params_json))
            self.console.print("\n".join(lines))
            return

        def _first_sentence(text: str) -> str:
            collapsed = " ".join(text.split())
            if not collapsed:
                return ""
            dot = collapsed.find(". ")
            if dot != -1:
                collapsed = collapsed[: dot + 1]
            return collapsed

        advertised_entries = [e for e in entries if e[1]]
        hidden_entries = [e for e in entries if not e[1]]
        builtin_active = [e for e in advertised_entries if e[0].source == BUILTIN_SOURCE]
        skill_active = [e for e in advertised_entries if e[0].source != BUILTIN_SOURCE]
        name_width = max((len(spec.name) for spec, _, _ in entries), default=0)
        width = min(
            getattr(self.console, "width", None) or _CONTEXT_LIST_WIDTH,
            _CONTEXT_LIST_WIDTH,
        )

        def _format_row(spec, suffix: str = "") -> str:
            desc = _first_sentence(spec.schema.get("function", {}).get("description", ""))
            padded = spec.name.ljust(name_width)
            segments: list[tuple[str, str]] = [
                ("", "  "),
                ("cyan", padded),
            ]
            if suffix:
                segments.append(("", "  "))
                segments.append(("dim", suffix))
            if desc:
                segments.append(("", "  " + desc))
            return _fit_segments(segments, width)

        lines = [
            f"[bold blue]Registered tools "
            f"({len(advertised_entries)}/{len(entries)} advertised · "
            f"persona: {escape(self.persona.name)}):[/bold blue]"
        ]

        if builtin_active:
            lines.append("")
            lines.append(f"[bold]Built-in ({len(builtin_active)}):[/bold]")
            for spec, _, _ in sorted(builtin_active, key=lambda e: e[0].name):
                lines.append(_format_row(spec))

        if skill_active:
            lines.append("")
            lines.append(f"[bold]Skill tools ({len(skill_active)}):[/bold]")
            for spec, _, _ in sorted(skill_active, key=lambda e: (e[0].source, e[0].name)):
                lines.append(_format_row(spec, f"[{spec.source}]"))

        if hidden_entries:
            lines.append("")
            lines.append(f"[bold]Not advertised ({len(hidden_entries)}):[/bold]")
            for spec, _, reasons in sorted(hidden_entries, key=lambda e: e[0].name):
                origin = "" if spec.source == BUILTIN_SOURCE else f"skill:{spec.source} · "
                reason_text = f"[dim]({escape(origin + ', '.join(reasons))})[/dim]"
                padded = spec.name.ljust(name_width)
                lines.append(f"  [dim]{escape(padded)}[/dim]  {reason_text}")

        lines.append("")
        lines.append("[dim]/tools <name> to inspect a tool's full description and parameter schema[/dim]")
        self.console.print("\n".join(lines))

    def _cmd_persona(self, raw: str = "/persona"):
        """List personas, or switch to one (switching restarts the conversation).

        Usage: ``/persona`` (list) | ``/persona reload`` | ``/persona <name-or-prefix>``.
        """
        parts = raw.split(maxsplit=1)
        if len(parts) < 2 or not parts[1].strip():
            self.console.print(f"[bold blue]Installed personas ({len(self.personas)}):[/bold blue]\n")
            for name, info in self.personas.items():
                current = " [green](current)[/green]" if name == self.persona.name else ""
                default = " [dim](default)[/dim]" if name == DEFAULT_PERSONA else ""
                tools = "all tools" if info.tools is None else (
                    f"tools: {', '.join(sorted(info.tools))}" if info.tools else "no tools"
                )
                bundled = "all bundled" if info.bundled_skills is None else (
                    f"bundled: {', '.join(sorted(info.bundled_skills))}"
                    if info.bundled_skills else "no bundled skills"
                )
                local = "local skills" if info.local_skills else "no local skills"
                self.console.print(f"  [cyan]{name}[/cyan]{default}{current}")
                if info.description:
                    self.console.print(f"    {info.description}")
                self.console.print(
                    f"    [dim]{tools} · {bundled} · {local} · {info.source} · {info.path}[/dim]"
                )
            self.console.print(
                "\n[dim]/persona <name-or-prefix> to switch · /persona reload to re-scan[/dim]"
            )
            return

        target = parts[1].strip()
        if target.lower() == "reload":
            self._reload_personas()
            return
        try:
            persona = get_persona(target, personas=self.personas)
        except ValueError as e:
            self.console.error(str(e))
            return
        if persona.name == self.persona.name:
            self.console.system(f"Already using persona '{persona.name}'.")
            return

        self._switch_persona(persona)

    def _report_persona_issues(self, issues: dict):
        for error in issues.get("errors", []):
            self.console.warn(
                f"persona '{error['name']}' ignored ({error['reason']}): {error['path']}"
            )
        shadowed = issues.get("shadowed", [])
        if shadowed:
            names = ", ".join(sorted({item["name"] for item in shadowed}))
            self.console.warn(f"lower-precedence duplicate persona(s) ignored: {names}")

    def _reload_personas(self):
        issues: dict = {}
        personas = discover_personas(self.work_dir, issues=issues)
        self._report_persona_issues(issues)
        if self.persona.name not in personas:
            self.console.error(
                f"Active persona '{self.persona.name}' is no longer available; reload aborted."
            )
            return

        previous = self.persona
        self.personas = personas
        current = personas[previous.name]
        if current.digest != previous.digest:
            if self._switch_persona(current):
                self.console.system(f"Reloaded personas; active persona '{current.name}' changed.")
        else:
            self.persona = current
            self.console.system(f"Reloaded personas ({len(personas)} available).")

    def _switch_persona(self, persona: PersonaInfo) -> bool:
        """Apply a new persona (prompt + tool surface) and restart the conversation.

        A persona switch is a full restart: the new prompt and tool whitelist
        would otherwise conflict with the existing history (old tool calls the
        new persona no longer offers, context sections it no longer shows).
        """
        if not self._restart_session(persona):
            return False
        self.console.system(f"Switched to persona: {persona.name}")
        return True


    def _cmd_system_prompt(self):
        self.console.print(
            f"[bold blue]System prompt:[/bold blue]\n\n{self.context.system_prompt.text}"
        )

    def _cmd_context(self, raw: str = "/context"):
        msgs = self.context.messages
        parts = raw.split()
        usage = "Usage: /context [user|inbox|assistant|id] (id may be negative)"
        if len(parts) > 2:
            self.console.warn(usage)
            return

        role_filter = None
        if len(parts) == 2:
            argument = parts[1].lower()
            if argument in ("user", "inbox", "assistant"):
                role_filter = argument
            else:
                message_id = argument.removeprefix("#")
                if not message_id.removeprefix("-").isdigit():
                    self.console.warn(usage)
                    return
                idx = int(message_id)
                # Negative indices count back from the newest message.
                resolved = idx + len(msgs) if idx < 0 else idx
                if not 0 <= resolved < len(msgs):
                    self.console.warn(f"Context message #{idx} does not exist.")
                    return
                self._print_context_message(resolved, msgs[resolved])
                return

        indexed_msgs = [
            (idx, message) for idx, message in enumerate(msgs)
            if role_filter is None or _context_role(message) == role_filter
        ]
        if not indexed_msgs:
            if role_filter is not None:
                self.console.system(f"Context has no {role_filter} messages.")
            else:
                self.console.system("Context is empty (no messages).")
            return

        total_chars = 0
        message_label = "message" if len(indexed_msgs) == 1 else "messages"
        count_label = (
            f"{len(indexed_msgs)} {role_filter} {message_label}"
            if role_filter is not None else
            f"{len(indexed_msgs)} {message_label}"
        )
        lines = [f"[bold blue]Context log ({count_label}):[/bold blue]"]
        wide_lines = list(lines)

        tc_id_to_name = build_tool_name_index(msgs)
        id_width = max(len(str(idx)) for idx, _ in indexed_msgs)
        # Rows must fit both the attached terminal and the fixed-width event
        # rendering, otherwise a row wraps onto a second line.
        width = min(
            getattr(self.console, "width", None) or _CONTEXT_LIST_WIDTH,
            _CONTEXT_LIST_WIDTH,
        )

        for idx, m in indexed_msgs:
            role = _context_role(m)
            text = m.display if m.is_user and role != "catalog" else m.text
            chars = m.chars
            total_chars += chars

            # Collapse every whitespace run so a multi-line message (notably
            # tool output) still occupies exactly one row.
            preview = " ".join(text.split())

            role_style = {
                "user": "bold yellow",
                "inbox": "bold magenta",
                "assistant": "bold color(246)",
                "tool": "bright_black",
            }.get(role, "dim")
            head = f"  #{idx:<{id_width}} {role:>9} {chars:>6} ch  "
            head_markup = (
                f"  [dim]#{idx:<{id_width}}[/dim] "
                f"[{role_style}]{escape(role):>9}[/{role_style}] "
                f"[dim]{chars:>6} ch[/dim]  "
            )

            tcs = m.tool_calls if m.is_assistant else []
            if tcs:
                n_tc = len(tcs)
                tc_names = ", ".join(tc.name for tc in tcs)
                segments = [
                    ("yellow", f"{n_tc} call{'s' if n_tc > 1 else ''}"),
                    ("", f" ({tc_names})"),
                ]
                if preview:
                    segments.append(("color(246)", f"  {preview}"))
            elif role == "tool":
                tid = m.tool_call_id
                tool_name = tc_id_to_name.get(tid, "?") if tid else "?"
                segments = [("bright_black", f"({tool_name})  {preview}")]
            else:
                preview_style = (
                    "yellow" if role == "user" else
                    "magenta" if role == "inbox" else
                    "color(246)" if role == "assistant" else ""
                )
                segments = [(preview_style, preview)]

            budget = max(width - cell_len(head), _CONTEXT_PREVIEW_MIN)
            lines.append(head_markup + _fit_segments(segments, budget))
            wide_lines.append(
                head_markup + _fit_segments(segments, _CONTEXT_WIDE_WIDTH - cell_len(head))
            )

        est_tokens = self.token_estimator.chars_to_tokens(total_chars)
        ctx_pct = est_tokens / self.context_length * 100 if self.context_length else 0
        footer = [
            f"\n  [bold]Total:[/bold] ~{est_tokens:,} tokens / {self.context_length:,} [{ctx_pct:.0f}%]",
            "  [dim]Filter: /context user|inbox|assistant · "
            "Full message: /context <id> (-1 is the newest)[/dim]",
        ]
        lines.extend(footer)
        wide_lines.extend(footer)
        self._print_chunked("\n".join(lines), wide="\n".join(wide_lines))

    def _print_chunked(self, text: str, *, wide: str | None = None, **kwargs) -> None:
        """Print *text* in chunks that survive the event hub's per-field clip.

        A single oversized print is truncated at its tail, which would hide the
        newest context messages; chunking keeps the whole listing visible.
        *wide*, line-aligned with *text*, is the form for wrapping clients.
        """
        text_lines = text.split("\n")
        # Only consoles that publish events take the wide form.
        if not getattr(self.console, "supports_wide_output", False):
            wide = None
        wide_lines = wide.split("\n") if wide is not None else None
        if wide_lines is not None and len(wide_lines) != len(text_lines):
            wide_lines = None
        chunk: list[str] = []
        wide_chunk: list[str] = []
        chunk_chars = 0

        def emit() -> None:
            extra = {"wide": "\n".join(wide_chunk)} if wide_lines is not None else {}
            self.console.print("\n".join(chunk), **extra, **kwargs)

        for index, line in enumerate(text_lines):
            size = len(wide_lines[index]) if wide_lines is not None else len(line)
            if chunk and chunk_chars + size > _CONTEXT_CHUNK_CHARS:
                emit()
                chunk, wide_chunk, chunk_chars = [], [], 0
            chunk.append(line)
            if wide_lines is not None:
                wide_chunk.append(wide_lines[index])
            chunk_chars += size + 1
        if chunk:
            emit()

    def _print_context_message(self, idx: int, message: Message) -> None:
        """Print one context message in full, rendering assistant text as Markdown."""
        role = _context_role(message)
        chars = message.chars
        self.console.print(
            f"[bold blue]Context message #{idx}[/bold blue] "
            f"([cyan]{escape(role)}[/cyan], {chars:,} ch)"
        )

        shown = False
        content = message.text
        display_content = message.display
        if display_content != content:
            self.console.print("[bold]Display content:[/bold]")
            self._print_chunked(display_content, markup=False)
            shown = True
        if content or message.content is not None:
            self.console.print("[bold]Content:[/bold]")
            if message.is_assistant and content:
                self.console.response(content)
            else:
                self._print_chunked(content, markup=False)
            shown = True

        reasoning = message.reasoning_content
        if isinstance(reasoning, str):
            self.console.print("[bold]Reasoning:[/bold]")
            self._print_chunked(reasoning, markup=False)
            shown = True

        for call_idx, tool_call in enumerate(message.tool_calls or []):
            name = tool_call.name or "?"
            call_id = tool_call.id
            id_suffix = f" · {escape(str(call_id))}" if call_id else ""
            self.console.print(
                f"[bold]Tool call {call_idx}:[/bold] {escape(str(name))}{id_suffix}"
            )
            self._print_chunked(tool_call.arguments, markup=False)
            shown = True

        tool_call_id = message.tool_call_id
        if tool_call_id:
            self.console.print(f"[bold]Tool call ID:[/bold] {escape(str(tool_call_id))}")
            shown = True

        if not shown:
            self.console.print("[dim](empty message)[/dim]")

    def _cmd_effort(self, raw: str):
        parts = raw.split(maxsplit=1)
        efforts = _available_reasoning_efforts(self)
        valid = efforts or REASONING_EFFORTS
        choices = ", ".join(valid)
        if len(parts) == 1:
            if efforts:
                description = (
                    f"Reasoning: {_effort_source_label(self)}, effort: {self.reasoning_effort}."
                )
            else:
                status = "detected" if getattr(self, "_reasoning_observed", False) else "auto"
                description = f"Reasoning: {status} (server default); effort control is not configured."
            self.console.system(f"{description} Available: {choices}")
            return
        effort = parts[1].strip().lower()
        if effort not in valid:
            self.console.error(f"Invalid reasoning effort '{effort}'. Choose: {choices}")
            return
        self.reasoning_effort = effort
        self._publish_context_status()
        self.console.system(f"Reasoning effort set to {effort}.")

    def _cmd_model(self, raw: str):
        from ene.config import conf

        parts = raw.split(maxsplit=1)
        openai_conf = conf.get("openai", {})

        if len(parts) < 2 or not parts[1].strip():
            lines = [
                f"[bold blue]Current model:[/bold blue] [cyan]{self.provider_name}/{self.model}[/cyan]"
                + (f" (alias: {self.model_alias})" if self.model_alias else ""),
                "[bold blue]Available models:[/bold blue]",
            ]
            for name, mc in openai_conf.items():
                marker = " [green]◀[/green]" if name == self.model_alias else ""
                provider = mc.get("provider", "openai")
                lines.append(
                    f"  [cyan]{name}[/cyan] → {provider}/{mc.get('model', name)}{marker}"
                )
            lines.append("\n  Usage: [cyan]/model <name>[/cyan]")
            self.console.print("\n".join(lines))
            return

        try:
            target = resolve_model_alias(parts[1].strip(), openai_conf)
        except ValueError as e:
            self.console.error(str(e))
            return

        if target == self.model_alias:
            self.console.system(f"Already using model '{target}'.")
            return

        model_conf = openai_conf[target]
        model = model_conf.get("model", target)
        provider_name = model_conf.get("provider", "openai")
        profile_name = model_conf.get("model_profile")
        try:
            if profile_name is not None and not isinstance(profile_name, str):
                raise ValueError("model_profile must be a string")
            profile = resolve_model_profile(model, profile_name)
            configured_efforts = parse_configured_reasoning_efforts(
                model_conf.get("reasoning_efforts")
            )
            settings = ProviderSettings(
                api_key=model_conf.get("api_key", ""),
                base_url=model_conf.get("base_url", ""),
                api=model_conf.get("api", "chat_completions"),
                reasoning_style=profile.reasoning,
                reasoning_efforts=(
                    configured_efforts
                    if configured_efforts is not None
                    else profile.reasoning_efforts or None
                ),
            )
            compaction_ratio = resolve_compaction_ratio(model_conf.get("compaction_ratio"))
            provider = create_provider(provider_name, settings)
        except ValueError as e:
            self.console.error(str(e))
            return

        old_provider = self.provider
        self.model = model
        self.model_alias = target
        self.profile = profile
        self.model_profile = profile_name
        self._configured_reasoning_efforts = configured_efforts
        self.provider_name = provider_name
        self._provider_settings = settings
        self.provider = provider
        old_provider.close()
        # self.tools reflects the new model's image support via the live property.
        self.tool_executor.supports_image_input = self.profile.supports_image_input
        self._configure_model_limits(
            model_conf.get("context_length"), model_conf.get("max_output_tokens"),
        )
        self.compaction_ratio = compaction_ratio
        self.reasoning_effort = model_conf.get("reasoning_effort", self.reasoning_effort)
        self.show_thinking = True
        self._reasoning_observed = False
        # In an active session, query serving capabilities immediately so the
        # Web UI effort picker and limits reflect the switched model right away.
        if getattr(self, "_session_id", None) is not None and hasattr(self, "_discover_model_limits"):
            self._discover_model_limits()
        efforts = _available_reasoning_efforts(self)
        if efforts:
            self.reasoning_effort = coerce_reasoning_effort(
                self.reasoning_effort,
                efforts,
                default=getattr(self, "_discovered_default_effort", None),
            )
        self.presence.update(model=self.model_alias or self.model)
        callback = getattr(self, "_model_changed", None)
        if callback is not None:
            callback(self.model_alias or self.model)
        self._publish_context_status()

        reasoning = (
            f"{_effort_source_label(self)}/{self.reasoning_effort}"
            if efforts else "auto (server default)"
        )
        self.console.system(
            f"Switched to model: {self.model} via {self.provider_name} "
            f"(context: {self.context_length:,} tokens, reasoning: {reasoning})"
        )

    def _auth_provider(self, raw: str):
        """Resolve an auth command target to the active or a temporary provider."""
        from ene.config import conf

        parts = raw.split(maxsplit=1)
        target = parts[1].strip() if len(parts) > 1 else self.provider_name
        if target == self.provider_name or target == self.model_alias:
            return self.provider, self.provider_name, False

        model_conf = conf.get("openai", {}).get(target)
        if model_conf is not None:
            provider_name = model_conf.get("provider", "openai")
            model = model_conf.get("model", target)
            profile = resolve_model_profile(model)
            settings = ProviderSettings(
                api_key=model_conf.get("api_key", ""),
                base_url=model_conf.get("base_url", ""),
                api=model_conf.get("api", "chat_completions"),
                reasoning_style=profile.reasoning,
            )
        else:
            provider_name = target
            settings = ProviderSettings()
        return create_provider(provider_name, settings), provider_name, True

    def _auth_interaction(self) -> AuthInteraction:
        def notify(message: str) -> None:
            # The provider owns the callback and may invoke it off-thread.
            command_output = getattr(self.console, "command_output", None)
            with command_output(name="/login") if command_output is not None else nullcontext():
                self.console.print(message, markup=False)

        return AuthInteraction(
            select=lambda message, choices: self.console.select(message, choices),
            prompt=lambda message: self.console.ask_text(message),
            notify=notify,
            cancelled=lambda: bool(
                self.cancellation is not None and self.cancellation.cancelled
            ),
        )

    def _cmd_login(self, raw: str) -> None:
        provider = None
        temporary = False
        try:
            provider, provider_name, temporary = self._auth_provider(raw)
            with self._operation("authentication"):
                # Operation/indicator state is shared separately from replies;
                # keep provider/account details in the tagged command notices.
                with self.console.thinking(label="Authenticating", progress=True):
                    provider.login(self._auth_interaction())
            self.console.system(
                f"Logged in to {provider_name}: {provider.auth_status()}"
            )
        except KeyboardInterrupt:
            self.console.system("Login cancelled.")
        except Exception as e:
            if getattr(e, "code", None) == "cancelled":
                self.console.system("Login cancelled.")
            else:
                self.console.error(f"Login failed: {e}")
        finally:
            if temporary and provider is not None:
                provider.close()

    def _cmd_logout(self, raw: str) -> None:
        provider = None
        temporary = False
        try:
            provider, provider_name, temporary = self._auth_provider(raw)
            provider.logout()
            self.console.system(f"Logged out of {provider_name}.")
        except Exception as e:
            self.console.error(f"Logout failed: {e}")
        finally:
            if temporary and provider is not None:
                provider.close()

    def _cmd_auth(self, raw: str) -> None:
        provider = None
        temporary = False
        try:
            provider, provider_name, temporary = self._auth_provider(raw)
            self.console.system(f"{provider_name}: {provider.auth_status()}")
        except Exception as e:
            self.console.error(f"Could not read authentication status: {e}")
        finally:
            if temporary and provider is not None:
                provider.close()

    def _cmd_star(self, raw: str) -> None:
        import os
        from ene.starred import StarredError, is_starred, star_session, unstar_session

        conversation_id = getattr(self, "_session_id", "")
        if not conversation_id:
            self.console.warn("Session has not been initialized yet.")
            return
        work_dir = getattr(self, "work_dir", None) or os.getcwd()
        parts = raw.split(maxsplit=1)
        arg = parts[1].strip().lower() if len(parts) > 1 else ""
        if arg not in {"", "on", "off"}:
            self.console.warn("Usage: /star [on|off]")
            return
        currently = is_starred(work_dir, conversation_id)
        want_star = (not currently) if not arg else (arg == "on")
        try:
            if not want_star:
                if unstar_session(work_dir, conversation_id):
                    self.console.system("Unstarred this session.")
                else:
                    self.console.system("This session is not starred.")
                return
            persona_obj = getattr(self, "persona", None)
            persona_name = getattr(persona_obj, "name", "") if persona_obj is not None else ""
            _, created = star_session(
                workspace=work_dir,
                conversation_id=conversation_id,
                name=getattr(self, "session_name", ""),
                model=getattr(self, "model_alias", ""),
                persona=persona_name,
                reasoning_effort=getattr(self, "reasoning_effort", "") or "",
            )
            if created:
                self.console.system(
                    "Starred this session. Resume from anywhere with 'ene r --starred'."
                )
            else:
                self.console.system("This session is already starred.")
        except StarredError as exc:
            self.console.error(str(exc))
