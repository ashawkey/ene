import asyncio
import os
import queue
import re
import threading
import time
from contextlib import nullcontext
from concurrent.futures import (
    FIRST_COMPLETED,
    Future,
    ThreadPoolExecutor,
    wait as wait_futures,
)
from dataclasses import replace
from pathlib import Path
from typing import Any

from prompt_toolkit.patch_stdout import patch_stdout

from ene.backend.batch import BatchCompletionMixin
from ene.backend.commands import AgentCommandsMixin
from ene.backend.rounds import OutputRateMeter, RoundStatsMixin
from ene.backend.inbox import (
    format_inbox_message,
    format_inbox_payload,
    idle_timeout_notice,
)
from ene.backend.subagents import MAX_DELEGATION_DEPTH, SubagentManager
from ene.personas import (
    DEFAULT_PERSONA,
    PersonaContext,
    PersonaInfo,
    discover_personas,
    get_persona,
)
from ene.backend.sessions import SessionMixin
from ene.backend.skill_commands import SkillCommandsMixin
from ene.terminal import PromptDriver, TerminalInput
from ene.ui import AgentConsole, ContextStatus
from ene.utils import get_ene_dir
from ene.skills import discover_skills
from ene.tools import (
    ToolCallDescription,
    ToolExecutor,
    build_tool_call_description,
    describe_tool_output,
    format_tool_result,
    format_tool_summary,
)
from ene.tools.process_manager import format_process_status, process_status_snapshot
from ene.tools.registry import GATE_INTERACTIVE
from ene.tools.results import (
    discard_tool_result_artifact,
    persist_compaction_transcript,
    persist_tool_result_artifact,
    prune_tool_result_artifacts,
    read_tool_result_text,
)
from ene.providers import (
    CompletionRequest,
    ModelCapabilities,
    ProviderSettings,
    ProviderUsage,
    create_provider,
)
from ene.context import (
    COMPACTION_INPUT_MAX_CHARS,
    COMPACTION_MIN_YIELD_RATIO,
    COMPACTION_RETRY_GROWTH_RATIO,
    DEFAULT_CHARS_PER_TOKEN,
    ContextManager,
    TokenEstimator,
    CompactionState,
    ToolResultEnvelope,
    compact_context,
    compact_tool_result_envelope,
    estimate_context_chars,
    needs_compaction,
    request_output_tokens,
    resolve_compaction_ratio,
    tool_result_char_budget,
)
from ene.messages import ImagePart, Message, TextPart
from ene.utils.presence import PEER_NOTICE, WorkspacePresence
from ene.utils.rewind import ChangeTracker
from ene.models import (
    DEFAULT_CODEX_EFFORTS,
    REASONING_EFFORTS,
    ReasoningEffort,
    coerce_reasoning_effort,
    resolve_model_profile,
)
from ene.utils.interrupt import (
    CancelWatcher,
    run_interruptible,
    RequestInterrupted,
    TurnOutcome,
)
from ene.utils.io import (
    CancellationToken,
    EventHub,
    InputBroker,
    PromptBroker,
    UserSubmission,
    is_local_query,
    is_slash_command,
)

# A one-shot run that hears nothing for this long stops its background work
# and asks for the final answer, so a forgotten process cannot hold it open.
DEFAULT_NOTIFY_TIMEOUT = 3600.0

# HTTP status codes that represent transient failures worth retrying even
# though they are 4xx. Everything else in the 4xx range is a permanent client
# error (bad key, bad request, unknown model, …) and must not be retried.
_RETRYABLE_STATUS_CODES = frozenset({408, 409, 425, 429})


# Providers report an oversized prompt as a plain 400, which is otherwise
# fatal. Matched on message text because no provider gives it a distinct code.
_CONTEXT_OVERFLOW_MARKERS = (
    "context_length_exceeded",
    "context length exceeded",
    "maximum context length",
    "prompt is too long",
    "reduce the length of the messages",
    "exceeds the context window",
)


# Error codes (or OpenAI error ``type``s) that are permanent even without an
# HTTP status, as when a Responses stream fails mid-flight or an SSE ``error``
# event surfaces from the OpenAI SDK after the 200 response has started.
_PERMANENT_ERROR_CODES = frozenset({
    "context_length_exceeded",
    "content_length_limit",
    "insufficient_quota",
    "invalid_prompt",
    "invalid_request_error",
    "invalid_api_key",
    "model_not_found",
    "unsupported_parameter",
    "unsupported_value",
    "invalid_value",
})


def _error_codes(exc: Exception) -> set[str]:
    return {
        value for value in (getattr(exc, "code", None), getattr(exc, "type", None))
        if isinstance(value, str)
    }


def _is_context_overflow_error(exc: Exception) -> bool:
    """Whether *exc* says the request exceeded the model's context window."""
    if "context_length_exceeded" in _error_codes(exc):
        return True
    text = str(exc).lower()
    return any(marker in text for marker in _CONTEXT_OVERFLOW_MARKERS)


def _is_payload_overflow_error(exc: Exception) -> bool:
    """HTTP body-size limits are independent of the model's token window."""
    if getattr(exc, "status_code", None) == 413:
        return True
    text = str(exc).lower()
    return getattr(exc, "code", None) == "content_length_limit" or any(
        marker in text for marker in (
            "content_length_limit",
            "request content length exceeded",
            "request body too large",
            "request entity too large",
            "payload too large",
        )
    )


def _is_fatal_api_error(exc: Exception) -> bool:
    """Whether *exc* is a permanent client error that retrying cannot fix.

    Provider errors may declare retryability explicitly. Otherwise HTTP 4xx
    responses other than a few transient ones (rate limit, timeout, conflict)
    are fatal; connection errors, timeouts, and 5xx responses keep retrying.
    Status-less errors with a known permanent ``code`` (or ``type``) are fatal.

    Programming errors (TypeError, ValueError, …) are always fatal so the
    agent does not spin forever retrying a request that can never succeed.
    """
    retryable = getattr(exc, "retryable", None)
    if retryable is not None:
        return not retryable
    status = getattr(exc, "status_code", None)
    if status is None:
        # No HTTP status and no explicit retryability — the error came from
        # the local process, not the remote API.  Programming mistakes are
        # fatal; network / I/O errors remain retryable.
        if isinstance(exc, (TypeError, ValueError, KeyError, AttributeError, AssertionError)):
            return True
        # In-stream provider errors carry a code instead of a status.
        return bool(_error_codes(exc) & _PERMANENT_ERROR_CODES)
    return 400 <= status < 500 and status not in _RETRYABLE_STATUS_CODES


_AT_PATH_RE = re.compile(r"(?<!\S)@([#\w./\\~+-]+)")


def _strip_at_marks(query: str) -> str:
    """Strip the ``@`` prefix from file-path references in *query*.

    Only matches ``@`` at a word boundary (preceded by whitespace or
    start-of-string) so email addresses like ``user@host.com`` are left
    untouched.
    """
    # A root file named #<uuid> must remain a path, not become a peer mention.
    return _AT_PATH_RE.sub(lambda m: "./" + m[1] if m[1].startswith("#") else m[1], query)


def _note_call_timing(agent: Any, started: float, result: Any) -> None:
    """Record one model request's timing (and TTFT when streamed) for round stats."""
    note = getattr(agent, "_note_model_call", None)
    if note is None:
        return
    elapsed = time.monotonic() - started
    if result is None:
        note(elapsed)
        return
    first = getattr(agent, "_first_token_at", None)
    usage = getattr(result, "usage", None)
    note(
        elapsed,
        ttft=first - started if first is not None else None,
        output_tokens=int(getattr(usage, "completion_tokens", 0) or 0),
    )


def _repair_tool_call_arguments(message: Message) -> Message:
    """Return a copy of *message* with any unparseable tool-call arguments fixed.

    Local models can truncate a tool call's JSON mid-string or supply a value
    that is not an object. A provider rejects the whole conversation when an
    assistant message carries such a malformed call, so the
    history must never store one. Replacing each offending ``arguments`` with the
    valid placeholder ``"{}"`` keeps the assistant/tool pairing valid on the wire
    without executing anything; the paired tool result already carries the parse
    error, so the model still sees why its call was refused and can retry.
    """
    if not message.is_assistant or not message.tool_calls:
        return message
    repaired_calls = None
    for index, call in enumerate(message.tool_calls):
        try:
            call.parse_arguments()
        except (TypeError, ValueError):
            if repaired_calls is None:
                repaired_calls = list(message.tool_calls)
            repaired_calls[index] = replace(call, arguments="{}")
    if repaired_calls is None:
        return message
    return replace(message, tool_calls=repaired_calls)


def sanitize_unparseable_tool_calls(context) -> None:
    """Repair every malformed assistant tool call already in the history.

    Run on the history before building each provider request so a broken call
    from an earlier round, or one this round has already refused, can never be
    re-sent and poison the rest of the session with a provider 400. Tolerates a
    bare ``messages``-list context (as used by focused tests) in addition to the
    real :class:`~ene.context.ContextManager`.
    """
    messages = getattr(context, "messages", None)
    if not isinstance(messages, list):
        return
    repaired_messages = messages
    changed = False
    for index, message in enumerate(messages):
        repaired = _repair_tool_call_arguments(message)
        if repaired is not message:
            if repaired_messages is messages:
                repaired_messages = list(messages)
            repaired_messages[index] = repaired
            changed = True
    if not changed:
        return
    replace_messages = getattr(context, "replace_messages", None)
    if replace_messages is not None:
        replace_messages(repaired_messages)
    else:
        context.messages = repaired_messages


def _clip_status_item(text: str, limit: int = 28) -> str:
    compact = " ".join(text.split())
    return compact if len(compact) <= limit else compact[: limit - 1] + "…"


def _parallel_call_label(description: ToolCallDescription) -> str:
    """Compact identifier printed beside a parallel tool result in terminals."""
    raw = (
        f"{description.name} {description.primary}"
        if description.primary
        else description.text
    )
    return _clip_status_item(raw, 48)


def _format_parallel_batch_status(
    descriptions: list[ToolCallDescription], done_indices: set[int]
) -> str:
    """Build a concise single-line status suffix for a parallel tool batch."""
    total = len(descriptions)
    pending = [
        descriptions[idx]
        for idx in range(total)
        if idx not in done_indices
    ]
    completed = len(done_indices)
    if not pending:
        return f"{total}/{total} done"

    if len(pending) == 1:
        only = pending[0]
        item = f"{only.name} {only.primary}" if only.primary else only.name
        item = _clip_status_item(item, 44)
        return f"{completed}/{total} done · {item}" if completed else item

    names = {desc.name for desc in pending}
    if len(names) == 1:
        tool_name = next(iter(names))
        head = f"{len(pending)}× {tool_name}"
        if completed:
            head = f"{completed}/{total} done · {head}"
        previews = [
            _clip_status_item(desc.primary, 24)
            for desc in pending[:2]
            if desc.primary
        ]
        if previews:
            extra = len(pending) - 2
            tail = ", ".join(previews) + (f", +{extra}" if extra > 0 else "")
            return f"{head} · {tail}"
        return head

    head = (
        f"{completed}/{total} done · {len(pending)} tools"
        if completed
        else f"{len(pending)} tools"
    )
    previews = [
        _clip_status_item(
            f"{desc.name} {desc.primary}" if desc.primary else desc.name,
            24,
        )
        for desc in pending[:2]
    ]
    extra = len(pending) - 2
    tail = ", ".join(previews) + (f", +{extra}" if extra > 0 else "")
    return f"{head} · {tail}"


class LLMAgent(
    BatchCompletionMixin, AgentCommandsMixin, SkillCommandsMixin, SessionMixin,
    RoundStatsMixin,
):
    INITIAL_BACKOFF = 1.0   # seconds
    MAX_BACKOFF = 64.0      # seconds
    MAX_AUTO_CONTINUES = 3
    compaction_ratio: float | None = None

    def __init__(
        self, 
        model: str,
        api_key: str,
        base_url: str,
        provider_name: str = "openai",
        model_alias: str = "",
        verbose: bool = True,
        stream: bool = True,
        reasoning_effort: ReasoningEffort = "high",
        context_length: int | None = None,
        persona: str | None = None,
        exec_mode: bool = False,
        delegation_depth: int = 0,
        work_dir: str | None = None,
        console: AgentConsole | None = None,
        events: EventHub | None = None,
        input_broker: InputBroker | None = None,
        prompt_broker: PromptBroker | None = None,
        cancellation: CancellationToken | None = None,
        max_output_tokens: int | None = None,
        terminal_prompts: bool = True,
        session_name: str = "",
        api: str = "chat_completions",
        model_profile: str | None = None,
        compaction_ratio: float | None = None,
        reasoning_efforts: tuple[str, ...] | None = None,
    ):
        self.compaction_ratio = resolve_compaction_ratio(compaction_ratio)
        self.model = model
        self.model_alias = model_alias
        self.profile = resolve_model_profile(model, model_profile)
        # Explicit profile override, inherited by subagents on the same model.
        self.model_profile = model_profile
        self._configured_reasoning_efforts = (
            tuple(reasoning_efforts) if reasoning_efforts is not None else None
        )
        self._discovered_reasoning_efforts: tuple[str, ...] | None = None
        self._discovered_default_effort: str | None = None
        self.provider_name = provider_name
        self._provider_settings = ProviderSettings(
            api_key=api_key,
            base_url=base_url,
            reasoning_style=self.profile.reasoning,
            reasoning_efforts=(
                self._configured_reasoning_efforts
                if self._configured_reasoning_efforts is not None
                else self.profile.reasoning_efforts or None
            ),
            api=api,
        )
        self.provider = create_provider(provider_name, self._provider_settings)
        self._active_compaction_provider = None
        self._batch_provider_lock = threading.Lock()
        self._batch_providers = set()
        self._usage_lock = threading.Lock()
        self.verbose = verbose
        self.stream = stream
        # Display returned thinking independently of effort-control support.
        self.show_thinking = True
        self._reasoning_observed = False
        supported = self.supported_reasoning_efforts
        self.reasoning_effort = (
            coerce_reasoning_effort(reasoning_effort, supported)
            if supported
            else reasoning_effort
        )
        self._model_limits_lock = threading.Lock()
        self._configure_model_limits(context_length, max_output_tokens)
        self.token_estimator = TokenEstimator()

        self.events = events
        if input_broker is None:
            events = events or EventHub()
            self.events = events
            input_broker = InputBroker(events)
        self.input_broker = input_broker
        if prompt_broker is None:
            prompt_broker = PromptBroker(events)
        self.prompt_broker = prompt_broker
        if cancellation is None:
            cancellation = CancellationToken(events, prompt_broker)
        self.cancellation = cancellation
        if self.cancellation is not None and self.prompt_broker is not None:
            self.cancellation.prompts = self.prompt_broker
            self.prompt_broker.cancellation = self.cancellation
        self.console = console or AgentConsole(events=events)
        self.session_name = session_name
        self._identity_lock = threading.Lock()
        self._session_changed = None
        self._session_name_changed = None
        self._model_changed = None
        # Set by a live worker: starts a forked conversation as its own live
        # session and returns how to attach it. Without one, /fork switches
        # this agent to the fork instead.
        self._fork_launcher = None

        self.console.prompt_broker = self.prompt_broker
        if terminal_prompts and self.prompt_broker is not None:
            async def terminal_ask_async(prompt):
                if prompt.kind == "choice":
                    return await self.console.ask_choice_terminal_async(prompt)
                terminal_message = prompt.message.splitlines()[0]
                if prompt.kind == "select":
                    return await self.console.select_terminal_async(
                        terminal_message,
                        choices=prompt.choices,
                        default=prompt.default or None,
                    )
                return await self.console.ask_text_terminal_async(
                    terminal_message, default=prompt.default
                )

            self.prompt_broker.set_terminal_adapter(terminal_ask_async)

        self.exec_mode = exec_mode
        self.delegation_depth = max(0, int(delegation_depth))
        self.allow_delegation = self.delegation_depth < MAX_DELEGATION_DEPTH
        self.work_dir = str(Path(work_dir).absolute()) if work_dir else str(Path.cwd())

        skill_issues: dict = {}
        self.skills = discover_skills(self.work_dir, issues=skill_issues)
        persona_issues: dict = {}
        self.personas = discover_personas(self.work_dir, issues=persona_issues)
        self._report_skill_issues(skill_issues)
        self._report_persona_issues(persona_issues)

        self.persona: PersonaInfo = get_persona(
            persona or DEFAULT_PERSONA, personas=self.personas
        )
        self.system_prompt = self._build_system_prompt()

        self.presence = WorkspacePresence(
            self.work_dir,
            model=self.model_alias or self.model,
            persona=self.persona.name,
            session=self.session_name,
        )
        # Whether the one-time concurrent-agent notice is already in context.
        self._peers_announced = False

        self.changes: ChangeTracker | None = None
        self.tool_executor = ToolExecutor(
            console=self.console,
            work_dir=self.work_dir,
            skills=self.skills,
            cancellation=cancellation,
            batch_completion=self.run_batch_completion,
            cancel_batch_completions=self.cancel_batch_completions,
            supports_image_input=self.profile.supports_image_input,
            get_persona_tools=lambda: self.persona.tools,
            model_alias=self.model_alias or None,
            reasoning_effort=self.reasoning_effort,
        )
        self._process_status_sink = None
        self.tool_executor.interactive = not exec_mode
        self.tool_executor.allow_delegation = self.allow_delegation
        self.tool_executor.set_process_status_callback(self._process_status_changed)
        self.tool_executor.inbox_sink = self.input_broker.post_event
        self.subagents: SubagentManager | None = (
            SubagentManager(
                self,
                on_status_change=lambda force=False: self.tool_executor._notify_process_status(force=force),
                on_activity=self.tool_executor._schedule_activity_flush,
            )
            if self.allow_delegation
            else None
        )
        self.tool_executor.subagents = self.subagents
        self._background_lock = threading.Lock()
        self._background_counts = (0, 0)
        self.tool_executor.background_callback = self._background_changed
        # Set while execute() runs: its last inbox delivery asks for the result.
        self._one_shot = False
        self.context = ContextManager(self.system_prompt)

        self.round_id = 0
        self._session_id: str | None = None  # set by chat_loop
        self._session_store = None
        self._session_revision_id: str | None = None

        self._last_interrupted: bool = False   # set by get_response when a round is cancelled
        self._last_turn_outcome: TurnOutcome = TurnOutcome.COMPLETED
        self._last_error: str | None = None
        self._closed = False
        self._interrupt_reverts_prompt: bool = False
        # Time this tool batch spent waiting on ask_user answers.
        self._user_wait_seconds = 0.0
        self._failure_reverts_prompt: bool = False
        self._rewind_draft: str | None = None  # prompt restored after /rewind or cancellation

        self.token_totals = {
            "total": 0,
            "prompt": 0,
            "cached_prompt": 0,
            "completion": 0,
            "reasoning": 0,
        }
        self.tool_compaction_totals = {
            "calls": 0,
            "original_chars": 0,
            "retained_chars": 0,
        }
        self.compaction_totals = {
            "count": 0,
            "tokens_before": 0,
            "tokens_after": 0,
        }
        # Usage below which another compaction is not worth attempting; set
        # after every pass, so the next one waits for real growth rather than
        # firing again on the tool result that follows it.
        self._compaction_floor_tokens: int | None = None

        # self.console.system(f"System prompt: {self.system_prompt[:100]}...")


    @property
    def tools(self) -> list[dict[str, Any]]:
        """Tool schemas advertised to the API for the current turn.

        Computed live from the registry so it always reflects the persona, the
        currently-loaded skills, and image support — no manual rebuild needed.
        """
        return self.tool_executor.registry.advertised(
            persona_tools=self.persona.tools,
            supports_image=self.profile.supports_image_input,
            interactive=not self.exec_mode,
            delegation=self.allow_delegation,
            peers=self.tool_executor.peer_runtime_id is not None,
        )

    def _build_system_prompt(self) -> str:
        """Build the system prompt via the active persona."""
        ctx = PersonaContext(
            exec_mode=self.exec_mode,
            work_dir=self.work_dir,
            skills=self.skills,
            allow_delegation=self.allow_delegation,
        )
        self._prompt_skills = self._advertised_catalog()
        return self.persona.build(ctx)

    def _maybe_announce_peers(self) -> None:
        """Announce concurrent workspace agents once, as a normal message.

        Kept out of the system prompt on purpose: rewriting the prompt prefix
        would invalidate the provider's cache for the whole conversation, while
        a single trailing message costs a few tokens once. Announced only on the
        transition to "not alone" — repeating it every round would fill the
        history with identical notices.
        """
        if self._peers_announced:
            # The notice belongs to the conversation; presence belongs to this
            # process and may be missing after a restore or workspace cleanup.
            self.presence.publish()
            return
        if not self.presence.refresh():
            return
        self.context.add(Message.user(PEER_NOTICE))
        self._peers_announced = True

    def _accumulate_usage(self, usage: ProviderUsage) -> None:
        """Add provider-neutral token counts to session totals."""
        lock = getattr(self, "_usage_lock", None)
        with lock or nullcontext():
            self.token_totals["total"] += usage.total_tokens
            self.token_totals["prompt"] += usage.prompt_tokens
            self.token_totals["completion"] += usage.completion_tokens
            self.token_totals["cached_prompt"] += usage.cached_prompt_tokens
            self.token_totals["reasoning"] += usage.reasoning_tokens

    @property
    def supported_reasoning_efforts(self) -> tuple[str, ...]:
        """Native reasoning effort levels available for the active model."""
        configured = getattr(self, "_configured_reasoning_efforts", None)
        if configured is not None:
            return configured
        discovered = getattr(self, "_discovered_reasoning_efforts", None)
        if discovered is not None:
            return discovered
        profile_efforts = getattr(self.profile, "reasoning_efforts", ())
        if profile_efforts:
            return profile_efforts
        if getattr(self, "provider_name", None) == "openai-codex":
            return DEFAULT_CODEX_EFFORTS
        return ()

    def _reasoning_source_label(self) -> str:
        if self.profile.reasoning is not None:
            return self.profile.reasoning
        if getattr(self, "_configured_reasoning_efforts", None) is not None:
            return "configured"
        if getattr(self, "_discovered_reasoning_efforts", None) is not None:
            return "api"
        return "codex"

    def _configure_model_limits(
        self, context_length: int | None, max_output_tokens: int | None,
    ) -> None:
        self._context_length_override = context_length
        self._max_output_tokens_override = max_output_tokens
        self._discovered_reasoning_efforts = None
        self._discovered_default_effort = None
        configured_efforts = getattr(self, "_configured_reasoning_efforts", None)
        model_profile = getattr(self, "model_profile", None)
        # Skip discovery only when limits and reasoning capabilities are both
        # explicitly pinned (explicit profile or configured reasoning_efforts).
        self._model_limits_checked = (
            context_length is not None
            and (configured_efforts is not None or model_profile is not None)
        )
        self.context_length = context_length if context_length is not None else self.profile.context_length
        self.max_output_tokens = max_output_tokens if max_output_tokens is not None else self.profile.max_output_tokens
        if context_length is not None and context_length > 0 and max_output_tokens is None:
            self.max_output_tokens = min(self.max_output_tokens, max(1, context_length // 4))

    def _apply_context_limit(self, limit: int) -> None:
        self.context_length = limit
        if self._max_output_tokens_override is None:
            self.max_output_tokens = min(self.profile.max_output_tokens, max(1, limit // 4))
        self._compaction_floor_tokens = None
        self._publish_context_status()

    def _apply_model_capabilities(self, caps: ModelCapabilities) -> None:
        changed = False
        if caps.context_length is not None and self._context_length_override is None:
            self.context_length = caps.context_length
            if self._max_output_tokens_override is None:
                self.max_output_tokens = min(
                    self.profile.max_output_tokens, max(1, caps.context_length // 4)
                )
            self._compaction_floor_tokens = None
            changed = True
        if caps.default_reasoning_effort is not None:
            self._discovered_default_effort = caps.default_reasoning_effort
        if caps.reasoning_efforts is not None:
            self._discovered_reasoning_efforts = caps.reasoning_efforts
            if self._configured_reasoning_efforts is None and caps.reasoning_efforts:
                self.reasoning_effort = coerce_reasoning_effort(
                    self.reasoning_effort,
                    caps.reasoning_efforts,
                    default=caps.default_reasoning_effort,
                )
            changed = True
        if changed:
            self._publish_context_status()

    def _discover_model_limits(self) -> None:
        with self._model_limits_lock:
            if self._model_limits_checked:
                return

            def query() -> ModelCapabilities | None:
                discover = getattr(self.provider, "model_capabilities", None)
                if discover is not None:
                    return discover(self.model)
                limit_fn = getattr(self.provider, "context_length", None)
                if limit_fn is not None:
                    limit = limit_fn(self.model)
                    return ModelCapabilities(context_length=limit) if limit is not None else None
                return None

            caps = run_interruptible(
                query,
                self.cancellation,
                on_cancel=self.provider.cancel,
            )
            self._model_limits_checked = True
            if caps is not None:
                self._apply_model_capabilities(caps)

    def _context_tokens(self) -> int:
        """Live prompt-token estimate for the next request.

        Anchored on the last count the API actually reported, so it includes
        the system prompt, tool schemas, and provider framing that character
        counting alone cannot see.
        """
        image_count = self.context.image_count
        if image_count:
            messages = self.context.get(include_images=self.profile.supports_image_input)
            return self.token_estimator.prompt_tokens(
                estimate_context_chars(messages),
                sum(message.image_count for message in messages),
            )
        return self.token_estimator.prompt_tokens(
            self.context.total_chars, image_count,
        )

    def _process_status_changed(self, running: int, finished: int) -> None:
        """Publish process counts plus live activity, if any."""
        activity = self.tool_executor.process_activity()
        status = format_process_status(running, finished, activity)
        snapshot = process_status_snapshot(running, finished, activity)
        if self._process_status_sink is not None:
            self._process_status_sink(status)
        if self.events is not None:
            self.events.publish("process_status", text=status, **snapshot)

    def _background_changed(self) -> None:
        """Publish watcher and background-process counts when they change."""
        if self.events is None:
            return
        # Counted and published under one lock, so a stale count from a
        # concurrent caller can never follow a newer one.
        with self._background_lock:
            counts = self.tool_executor.background_counts()
            if counts == self._background_counts:
                return
            self._background_counts = counts
            self.events.publish(
                "background_status", watchers=counts[0], background=counts[1]
            )

    def _status_suffix(self) -> ContextStatus:
        """Context-window progress shown in the status bar."""
        efforts = self.supported_reasoning_efforts
        effective_effort = (
            coerce_reasoning_effort(
                self.reasoning_effort,
                efforts,
                default=self._discovered_default_effort,
            )
            if efforts
            else ""
        )
        return ContextStatus(
            tokens=self._context_tokens(),
            limit=self.context_length,
            input_tokens=self.token_totals["prompt"],
            output_tokens=self.token_totals["completion"],
            cached_tokens=self.token_totals["cached_prompt"],
            reasoning_tokens=self.token_totals["reasoning"],
            model=self.model,
            reasoning_effort=effective_effort,
            reasoning_efforts=efforts,
        )

    def _publish_context_status(self) -> None:
        status = self._status_suffix()
        if self.console.context_status_sink is not None:
            self.console.context_status_sink(status)
        if self.events is not None:
            self.events.publish("context_status", **status.event_data())

    def _interruptible_sleep(self, seconds: float):
        stop = threading.Event()
        run_interruptible(
            lambda: stop.wait(seconds), self.cancellation, on_cancel=stop.set
        )

    def _operation(self, label: str):
        if self.cancellation is None:
            return nullcontext()
        return self.cancellation.operation(label)

    def _create_change_tracker(
        self, session_id: str, work_dir: str, store, code_revision_id: str | None = None
    ):
        return ChangeTracker(session_id, work_dir, self.console, store, code_revision_id)

    def _ene_dir(self) -> Path:
        return get_ene_dir()

    def _session_timestamp(self) -> str:
        return time.strftime("%Y%m%d_%H%M%S")

    def _reserve_session_id(self) -> str:
        """Atomically reserve a unique timestamp-based session ID."""
        base_id = self._session_timestamp()
        session_id = base_id
        suffix = 2
        sessions_dir = self._sessions_dir()
        while True:
            if session_id == self._session_id:
                session_id = f"{base_id}_{suffix}"
                suffix += 1
                continue
            try:
                (sessions_dir / session_id).mkdir()
            except FileExistsError:
                session_id = f"{base_id}_{suffix}"
                suffix += 1
            else:
                return session_id

    def call_api(self):
        """Call the API using current context, with automatic retry on transient errors.

        Transient errors (connection failures, timeouts, 5xx, rate limits) are
        retried indefinitely with capped exponential backoff. Permanent client
        errors (auth, malformed request, unknown model, …) are re-raised as
        ``RuntimeError`` so ``get_response`` can end the turn gracefully.

        Atomic with respect to the conversation: the assistant message is
        appended as the last step, so every failure path leaves the history
        exactly as it was found — apart from compaction, which is window
        maintenance rather than turn state and is meant to persist.
        Responses cut off by the output limit or without a terminal finish
        reason are appended too; ``get_response`` then continues them.
        """

        self._discover_model_limits()

        # Context management: history stays append-only (so the provider's
        # cached prefix keeps matching) until it is handed off in one pass.
        if self.context_length > 0:
            cpt = self.token_estimator.chars_per_token
            used_tokens = self._context_tokens()
            if needs_compaction(
                self.context.messages, self.context_length, cpt,
                used_tokens=used_tokens,
                max_output_tokens=self.max_output_tokens,
                ratio=self.compaction_ratio,
            ):
                floor = self._compaction_floor_tokens
                if floor is not None and used_tokens < floor:
                    if self.verbose:
                        self.console.debug(
                            f"Skipping compaction: waiting for growth since the "
                            f"last pass (~{used_tokens:,} tok, floor ~{floor:,})"
                        )
                else:
                    self._run_compaction("Context window pressure")

        if self.verbose:
            ctx_tokens = self._context_tokens()
            ctx_pct = ctx_tokens / self.context_length * 100 if self.context_length else 0
            self.console.debug(
                f"Calling API (round: {self.round_id}, "
                f"context: ~{ctx_tokens}tok / {self.context_length}tok [{ctx_pct:.0f}%])"
            )

        def output_cap() -> int:
            # The configured cap, shrunk when prompt + cap would overrun the window.
            if self.context_length <= 0:
                return self.max_output_tokens
            return request_output_tokens(
                self.context_length, self.max_output_tokens, self._context_tokens()
            )

        def build_request() -> tuple[list[Message], CompletionRequest]:
            # Repair any malformed tool-call arguments in the history so a
            # broken call can never be re-sent and rejected by the provider.
            sanitize_unparseable_tool_calls(self.context)
            messages = self.context.get(include_images=self.profile.supports_image_input)
            return messages, CompletionRequest(
                model=self.model,
                messages=messages,
                tools=self.tools,
                stream=self.stream,
                max_output_tokens=output_cap(),
                reasoning_effort=self.reasoning_effort,
                supported_reasoning_efforts=LLMAgent.supported_reasoning_efforts.fget(self),
                session_id=self._session_id,
            )

        messages, request = build_request()

        # ---- retry loop with exponential backoff ----
        t_api = time.monotonic()
        retry_count = 0
        overflow_recovered = False
        wait_time = self.INITIAL_BACKOFF
        while True:
            try:
                self._first_token_at = None
                t_call = time.monotonic()
                result = None
                try:
                    result = (
                        self._stream_completion(request)
                        if self.stream
                        else self._blocking_completion(request)
                    )
                finally:
                    _note_call_timing(self, t_call, result)
                break
            except RequestInterrupted:
                raise  # user cancelled — never retry, let get_response roll back
            except Exception as e:
                if _is_fatal_api_error(e):
                    # Size errors are repairable only after changing the payload.
                    # Keep recovery bounded, and never classify a retryable rate
                    # limit by incidental mentions of tokens or payload size.
                    payload_overflow = _is_payload_overflow_error(e)
                    if not overflow_recovered and (
                        payload_overflow or _is_context_overflow_error(e)
                    ):
                        overflow_recovered = True
                        learned_limit = False
                        if not payload_overflow and self._context_length_override is None:
                            match = re.search(
                                r"maximum context length (?:is|of) ([0-9]+(?:,[0-9]{3})*) tokens",
                                str(e), re.IGNORECASE,
                            )
                            if match:
                                limit = int(match[1].replace(",", ""))
                                if 0 < limit < self.context_length:
                                    self._apply_context_limit(limit)
                                    self.console.system(
                                        f"API context limit: {limit:,} tokens "
                                        f"(output budget: {self.max_output_tokens:,})"
                                    )
                                    learned_limit = True
                        shrank_images = (
                            payload_overflow
                            and any(message.image_count for message in messages)
                            and self.context.shrink_image_payload()
                        )
                        if shrank_images:
                            self.console.system(
                                "Request byte limit reported by the API — "
                                "omitting older images from requests (saved history retained)"
                            )
                        reason = (
                            "Request byte limit reported by the API"
                            if payload_overflow else "Context overflow reported by the API"
                        )
                        # Under the learned limit's own trigger, the retry
                        # fits with room to answer; otherwise compact first.
                        fits = learned_limit and not needs_compaction(
                            self.context.messages, self.context_length,
                            self.token_estimator.chars_per_token,
                            used_tokens=self._context_tokens(),
                            max_output_tokens=self.max_output_tokens,
                        )
                        if fits or shrank_images or self._run_compaction(reason) or learned_limit:
                            messages, request = build_request()
                            continue
                    # Permanent client error — retrying cannot help. Surface it
                    # as RuntimeError so get_response ends the turn gracefully.
                    status = getattr(e, "status_code", "?")
                    hint = (
                        " Reduce image sizes or use /clear to start a new session; "
                        "the HTTP body-size limit is separate from the token window."
                        if payload_overflow else ""
                    )
                    raise RuntimeError(f"API request rejected (HTTP {status}): {e}{hint}") from e
                retry_count += 1
                self.console.system(
                    f"[Retry {retry_count}] {e} — retrying in {wait_time:.1f}s…"
                )
                with self.console.thinking(
                    label="Waiting to retry",
                    progress=True,
                    status_suffix=f"{wait_time:.1f}s",
                ):
                    self._interruptible_sleep(wait_time)
                wait_time = min(wait_time * 2, self.MAX_BACKOFF)
        api_elapsed = time.monotonic() - t_api

        if self.cancellation is not None and self.cancellation.cancelled:
            raise RequestInterrupted()

        message = result.message
        if message.created_at is None:
            message.created_at = time.time()
        if message.model is None:
            message.model = self.model
        usage = result.usage or self._estimate_usage(message)
        if message.reasoning_content or usage.reasoning_tokens:
            self._reasoning_observed = True
        finish_reason = result.finish_reason
        self._accumulate_usage(usage)
        # Anchor on real usage, including images, but keep their costs out of
        # the text-only ratio calibration.
        if result.usage is not None:
            self.token_estimator.observe(
                estimate_context_chars(messages), usage.prompt_tokens,
                sum(sent.image_count for sent in messages),
            )

        if self.verbose:
            self.console.debug(
                f"API response in {api_elapsed:.1f}s — finish_reason: {finish_reason or 'N/A'}, "
                f"total_tokens: {usage.total_tokens} = "
                f"output: {usage.completion_tokens} "
                f"(reasoning: {usage.reasoning_tokens or 'N/A'}) "
                f"input: {usage.prompt_tokens} "
                f"(cached: {usage.cached_prompt_tokens or 'N/A'})"
            )
            tool_calls = message.tool_calls
            if tool_calls:
                self.console.debug(f"Requested tool calls: {len(tool_calls)}")

        self._last_finish_reason = finish_reason
        self.context.add(message)
        return message

    def _snapshot_before_compaction(self) -> None:
        """Save a revision so /rewind can undo a compaction that lost too much."""
        if not self._session_id or self._session_store is None:
            return
        try:
            self.save_session(self._session_id, reason="pre-compaction")
        except Exception as e:
            # A missing rewind point is not worth failing the turn over.
            self.console.warn(f"Could not snapshot before compaction: {e}")

    def _run_compaction(self, reason: str) -> bool:
        """LLM-compact the history now. Returns whether the context shrank.

        Used both when usage crosses the threshold and when the API rejects a
        request as too long, so the caller can decide whether a retry is worth
        attempting.
        """
        if len(self.context.messages) <= 2:
            return False

        before_tokens = self._context_tokens()
        before_msgs = len(self.context.messages)
        self.console.system(f"{reason} — compacting via LLM summarization")
        self._snapshot_before_compaction()
        t_compact = time.monotonic()
        with self.console.thinking(
            label="Compacting",
            progress=True,
            status_suffix=f"{before_msgs} messages, ~{before_tokens:,} tokens",
        ):
            compacted, state = run_interruptible(
                lambda: compact_context(
                    self.context.messages, self._summarize,
                    console=self.console,
                    context_length=self.context_length,
                    chars_per_token=self.token_estimator.chars_per_token,
                    state=self.context.compaction_state,
                    save_transcript=self._save_compaction_transcript,
                ),
                self.cancellation,
                on_cancel=lambda: self._cancel_compaction_provider(),
            )
        if self.cancellation is not None and self.cancellation.cancelled:
            raise RequestInterrupted()

        if compacted is self.context.messages:
            # Identity means no pass happened: nothing precedes the in-flight
            # round, the pass could not free enough to pay for the round-trip,
            # or the summarization failed (which warns on its own). Either way
            # the context is untouched.
            self.console.system("Nothing worth compacting — context unchanged.")
            if self.context_length > 0:
                self._compaction_floor_tokens = (
                    before_tokens + int(self.context_length * COMPACTION_RETRY_GROWTH_RATIO)
                )
            return False

        self.context.replace_messages(compacted)
        self._sync_skill_catalog()
        self.context.compaction_state = state
        after_tokens = self._context_tokens()
        after_msgs = len(self.context.messages)
        saved_pct = (1 - after_tokens / before_tokens) * 100 if before_tokens else 0
        self.console.system(
            f"Compaction complete ({time.monotonic() - t_compact:.1f}s): "
            f"{before_msgs} messages → {after_msgs} messages, "
            f"~{before_tokens:,} tokens → ~{after_tokens:,} tokens "
            f"(saved {saved_pct:.0f}%)"
        )
        if state.summary:
            # Show the handoff the model wrote, rendered like a model response.
            self.console.response(state.summary)

        self.compaction_totals["count"] += 1
        self.compaction_totals["tokens_before"] += before_tokens
        self.compaction_totals["tokens_after"] += after_tokens

        # Never compact again until the context has grown by at least the yield a
        # pass has to produce to be worth its round-trip. Set unconditionally: a
        # pass that clears the bar by a hair used to reset the floor to None,
        # leaving the marginal pass right behind it unguarded.
        if self.context_length > 0:
            self._compaction_floor_tokens = (
                after_tokens + int(self.context_length * COMPACTION_RETRY_GROWTH_RATIO)
            )
        return before_tokens > after_tokens

    def _save_compaction_transcript(self, text: str) -> str | None:
        """Store the history a compaction replaces, so the handoff can point at it."""
        if not self._session_id:
            return None
        return persist_compaction_transcript(
            text, self.work_dir, self._session_id, self.round_id
        )

    def _summary_provider(self):
        """Return the configured compaction provider, model, and ownership flag."""
        from ene.config import conf

        alias = conf.get("summary_model")
        if alias is None:
            return self.provider, self.model, False
        if not isinstance(alias, str) or not alias.strip():
            raise ValueError("'summary_model' must be a non-empty model alias")
        alias = alias.strip()
        model_conf = conf.get("openai", {}).get(alias)
        if not isinstance(model_conf, dict):
            raise ValueError(
                f"Summary model '{alias}' not found under 'openai' in the configuration"
            )
        model = model_conf.get("model", alias)
        profile = resolve_model_profile(model, model_conf.get("model_profile"))
        provider = create_provider(
            model_conf.get("provider", "openai"),
            ProviderSettings(
                api_key=model_conf.get("api_key", ""),
                base_url=model_conf.get("base_url", ""),
                api=model_conf.get("api", "chat_completions"),
                reasoning_style=profile.reasoning,
                reasoning_efforts=profile.reasoning_efforts or None,
            ),
        )
        return provider, model, True

    def _cancel_compaction_provider(self) -> None:
        """Cancel the provider currently handling the summary request, if any."""
        provider = self._active_compaction_provider
        if provider is not None:
            provider.cancel()

    # Follow-up turn sent when a summary stops at the output limit; the partial
    # summary is replayed as the assistant's own turn so the model picks it up.
    _SUMMARY_CONTINUE_PROMPT = (
        "Your summary was cut off by the output limit. Continue it exactly where "
        "it stopped. Do not repeat anything already written, restart it, or add "
        "any preamble."
    )

    def _summary_output_cap(self, model: str, owned: bool, prompt_chars: int) -> int:
        """Output cap for one summary request: the model's own limit, fit to its window.

        The summary is not capped below what the model can produce; a short cap
        only gets the handoff cut off (reasoning tokens share the same budget).
        """
        if owned:
            profile = resolve_model_profile(model)
            cap, window = profile.max_output_tokens, profile.context_length
        else:
            cap = getattr(self, "max_output_tokens", None)
            window = getattr(self, "context_length", 0)
            if not cap:
                profile = resolve_model_profile(model)
                cap, window = profile.max_output_tokens, window or profile.context_length
        estimator = getattr(self, "token_estimator", None)
        cpt = estimator.chars_per_token if estimator is not None else DEFAULT_CHARS_PER_TOKEN
        return request_output_tokens(window or 0, cap, int(prompt_chars / cpt))

    def _summarize(self, prompt: str) -> str:
        """Run a provider-neutral non-streaming compaction request.

        Deliberately not run at the session's reasoning effort: rewriting a
        conversation into a fixed section structure is a transcription task, and
        at the default "high" it costs far more latency than the summary is
        worth. The request uses the model's full output limit, and a summary cut
        short by it is continued up to MAX_AUTO_CONTINUES times, so compaction
        works with any model whatever its output cap. Transient failures use the
        conversation's capped exponential backoff; cancellation and permanent
        errors are never retried.
        """
        provider = None
        owned = False
        parts: list[str] = []
        try:
            provider, model, owned = self._summary_provider()
            self._active_compaction_provider = provider
            messages = [Message.user(prompt)]
            prompt_chars = len(prompt)
            continues = 0
            while True:
                request = CompletionRequest(
                    model=model,
                    messages=messages,
                    stream=False,
                    # No short client timeout: this is a non-streaming round-trip
                    # that must prefill the whole summary input and then generate
                    # the handoff. On a local model that can take minutes (a 60 s
                    # cap timed out on a 27B/vLLM serving ~18K prompt tokens), and
                    # it competes for GPU time with other active sessions. The
                    # provider default (600 s) matches the main conversation calls;
                    # ESC still cancels the in-flight request.
                    max_output_tokens=self._summary_output_cap(model, owned, prompt_chars),
                    reasoning_effort="low",
                )
                # Retry only this request, not already completed summary parts.
                retry_count = 0
                wait_time = self.INITIAL_BACKOFF
                while True:
                    if self.cancellation is not None and self.cancellation.cancelled:
                        raise RequestInterrupted()
                    try:
                        result = provider.complete(request)
                        break
                    except RequestInterrupted:
                        raise
                    except Exception as exc:
                        if self.cancellation is not None and self.cancellation.cancelled:
                            raise RequestInterrupted() from None
                        if _is_fatal_api_error(exc):
                            raise
                        retry_count += 1
                        self.console.system(
                            f"[Compaction retry {retry_count}] {exc} — "
                            f"retrying in {wait_time:.1f}s…"
                        )
                        self._interruptible_sleep(wait_time)
                        wait_time = min(wait_time * 2, self.MAX_BACKOFF)
                if result.usage is not None:
                    self._accumulate_usage(result.usage)
                text = result.message.text
                parts.append(text)
                if result.finish_reason != "length":
                    break
                if not text.strip():
                    # Reasoning alone used the whole budget: there is no partial
                    # summary to continue from.
                    raise RuntimeError(
                        "Compaction summary was truncated by the output token "
                        "limit before any summary text was written"
                    )
                if continues >= self.MAX_AUTO_CONTINUES:
                    # A summary that still has not finished is pathological
                    # (likely a repetition loop); keep the history instead.
                    raise RuntimeError(
                        "Compaction summary is still unfinished after "
                        f"{continues} automatic continuations"
                    )
                continues += 1
                messages += [result.message, Message.user(self._SUMMARY_CONTINUE_PROMPT)]
                prompt_chars += len(text) + len(self._SUMMARY_CONTINUE_PROMPT)
        except Exception:
            # Escape calls provider.cancel(), which tears down the in-flight
            # request and surfaces here as a transport error on the summarization
            # worker thread. Translate it, so compaction unwinds quietly instead
            # of reporting a failure the user caused on purpose.
            if self.cancellation is not None and self.cancellation.cancelled:
                raise RequestInterrupted() from None
            raise
        finally:
            try:
                if owned and provider is not None:
                    provider.close()
            finally:
                self._active_compaction_provider = None
        summary = "".join(parts)
        if not summary.strip():
            raise RuntimeError("Compaction provider returned no summary text")
        return summary

    def _mark_first_token(self) -> None:
        if getattr(self, "_first_token_at", None) is None:
            self._first_token_at = time.monotonic()

    def _blocking_completion(self, request: CompletionRequest):
        """Execute a non-streaming provider request with cancellation."""
        with self.console.thinking(status_suffix=self._status_suffix()):
            return run_interruptible(
                lambda: self.provider.complete(request),
                self.cancellation,
                on_cancel=self.provider.cancel,
            )

    def _stream_completion(self, request: CompletionRequest):
        """Stream a provider request to the terminal and web sinks."""
        model = getattr(self, "model", None)
        with self.console.stream_response(
            show_thinking=self.show_thinking, model=model
        ) as sink:
            meter: OutputRateMeter | None = None
            indicator = None
            first_token_at: list[float] = []

            def on_first_token() -> None:
                if not first_token_at:
                    first_token_at.append(time.time())
                mark = getattr(self, "_mark_first_token", None)
                if mark is not None:
                    mark()
                set_first_token = getattr(indicator, "set_first_token", None)
                if set_first_token is not None:
                    set_first_token()

            def consume():
                stream = None
                try:
                    stream = self.provider.open_stream(request)
                    return stream.consume(
                        on_content=sink.on_content,
                        on_thinking=sink.on_thinking,
                        on_first_token=on_first_token,
                        on_output=meter.add if meter is not None else None,
                        should_stop=lambda: (
                            self.cancellation is not None
                            and self.cancellation.cancelled
                        ),
                    )
                finally:
                    if stream is not None:
                        stream.close()

            with self.console.thinking(status_suffix=self._status_suffix()) as indicator:
                publish = getattr(indicator, "set_output_rate", None)
                if publish is not None:
                    meter = OutputRateMeter(self.token_estimator.chars_to_tokens, publish)
                result = run_interruptible(
                    consume, self.cancellation, on_cancel=self.provider.cancel
                )
            # Stamp the reply with the moment its header was shown, so a
            # replayed session shows the same time as the live one.
            message = getattr(result, "message", None)
            if isinstance(message, Message):
                if message.created_at is None:
                    message.created_at = (
                        getattr(sink, "created_at", None)
                        or (first_token_at[0] if first_token_at else None)
                        or time.time()
                    )
                if message.model is None:
                    message.model = model
            return result

    def _estimate_usage(self, message) -> ProviderUsage:
        """Build rough provider-neutral usage when an API omits it."""
        prompt_tokens = self._context_tokens()
        response_chars = len(message.text)
        for tool_call in message.tool_calls or []:
            response_chars += len(tool_call.arguments)
        reasoning_tokens = (
            self.token_estimator.chars_to_tokens(len(message.reasoning_content))
            if message.reasoning_content
            else 0
        )
        completion_tokens = (
            self.token_estimator.chars_to_tokens(response_chars) + reasoning_tokens
        )
        return ProviderUsage(
            prompt_tokens=prompt_tokens,
            completion_tokens=completion_tokens,
            total_tokens=prompt_tokens + completion_tokens,
            reasoning_tokens=reasoning_tokens,
        )



    def execute_tool_calls(self, tool_calls: list) -> TurnOutcome:
        """Execute one assistant tool-call batch via the built-in ToolExecutor.

        Contiguous runs of concurrency-safe (read-only) calls run in parallel
        in worker threads. Their calls are logged up front and each result is
        shown as it finishes, tagged with its call id; artifact persistence and
        context writes remain serialized on the main thread in call order.

        Returns ``USER_INTERRUPTED`` if the round was cancelled (ESC / Ctrl+C /
        web cancel) partway through, in which case any remaining tool calls are
        answered with a synthetic "skipped" result so the assistant/tool message
        pairing stays valid, and the caller should return to the prompt.
        """

        t_all = time.monotonic()
        interrupted = False
        image_content: list[TextPart | ImagePart] = []
        registry = getattr(self.tool_executor, "registry", None)
        can_parallelize = (
            isinstance(self.tool_executor, ToolExecutor)
            and type(self.tool_executor).execute is ToolExecutor.execute
            and "execute" not in self.tool_executor.__dict__
        )

        def emit_result(
            function_name: str,
            function_args: dict[str, Any],
            result: dict[str, Any],
            *,
            call_id: str | None = None,
            label: str | None = None,
        ) -> tuple[str, list[TextPart | ImagePart]]:
            image_url = result.pop("image_url", None)
            image_preview = None
            image_parts: list[TextPart | ImagePart] = []
            if image_url and result.get("success"):
                if result.get("path"):
                    image_preview = {
                        "path": str(result["path"]),
                        "mime": str(result.get("mime_type") or ""),
                    }
                image_parts.extend((
                    TextPart(f"Image returned by read_image: {function_args['file']}"),
                    ImagePart({"url": image_url}),
                ))

            success = result.get("success", False)
            spec = registry.get(function_name) if registry is not None else None
            output_description = describe_tool_output(
                function_name,
                result,
                spec.describe_output if spec is not None else None,
            )
            edits = (
                1 if function_name in ("edit_file", "write_file") and "diff" in result
                else len(result.get("diffs") or []) if function_name == "multi_edit"
                else 0
            )
            note_tool_result = getattr(self, "_note_tool_result", None)
            if note_tool_result is not None:
                note_tool_result(bool(success), edits if success else 0)

            result_kwargs: dict[str, Any] = {"success": success}
            if call_id:
                result_kwargs["call_id"] = call_id
            if label:
                result_kwargs["label"] = label

            if result.get("streamed"):
                self.console.tool_result(output_description, **result_kwargs)
            elif function_name in ("edit_file", "write_file") and "diff" in result:
                self.console.diff_edit(**result["diff"], success=success)
            elif function_name == "multi_edit":
                if result.get("diffs"):
                    for d in result["diffs"]:
                        self.console.diff_edit(**d, success=success)
                else:
                    self.console.tool_result(output_description, **result_kwargs)
            elif image_preview is not None:
                self.console.tool_result(
                    output_description, image=image_preview, **result_kwargs
                )
            else:
                self.console.tool_result(output_description, **result_kwargs)
            return output_description, image_parts

        def commit_result(
            tool_call: Any,
            function_name: str,
            function_args: dict[str, Any],
            result: dict[str, Any],
            output_description: str,
            image_parts: list[TextPart | ImagePart],
        ) -> bool:
            if image_parts:
                image_content.extend(image_parts)
            result_text = format_tool_result(result)

            envelope = ToolResultEnvelope(function_name, function_args, result, result_text)
            budget = tool_result_char_budget(
                self.context_length,
                self.token_estimator.chars_per_token,
                function_name,
            )
            if envelope.original_chars > budget:
                try:
                    compaction_text = read_tool_result_text(
                        result, result_text, max_chars=COMPACTION_INPUT_MAX_CHARS
                    )
                except OSError as e:
                    compaction_text = result_text
                    self.console.warn(f"Could not read captured tool output: {e}")
                if function_name == "exec_command" and compaction_text != result_text:
                    status = result_text.rsplit("\n", 1)[-1]
                    separator = "" if compaction_text.endswith("\n") else "\n"
                    compaction_text = f"{compaction_text}{separator}{status}"

                try:
                    artifact_path = persist_tool_result_artifact(
                        function_name,
                        compaction_text,
                        result,
                        tool_call.id,
                        self.work_dir,
                        self._session_id,
                        self.round_id,
                    )
                except (OSError, ValueError) as e:
                    artifact_path = None
                    self.console.warn(f"Could not save compacted tool output: {e}")

                compacted = compact_tool_result_envelope(
                    ToolResultEnvelope(function_name, function_args, result, compaction_text),
                    self.context_length,
                    self.token_estimator.chars_per_token,
                    artifact_path=artifact_path,
                )
                result_text = compacted.text
                self.tool_compaction_totals["calls"] += 1
                self.tool_compaction_totals["original_chars"] += compacted.original_chars
                self.tool_compaction_totals["retained_chars"] += compacted.retained_chars
                notice = f"; full captured output: {artifact_path}" if artifact_path else ""
                # Routine context budgeting, not an event: a dim note that stays
                # with the surrounding tool activity.
                self.console.debug(
                    f"Compacted {function_name} result "
                    f"({compacted.original_chars:,}→{compacted.retained_chars:,} chars){notice}"
                )
            else:
                cleanup_error = discard_tool_result_artifact(result)
                if cleanup_error:
                    self.console.warn(f"Could not remove temporary tool output: {cleanup_error}")

            tool_message = Message.tool(
                tool_call.id,
                result_text,
                display_content=(
                    output_description
                    if output_description != format_tool_summary(result_text)
                    else None
                ),
            )
            self.context.add(tool_message)

            # Detect a user interrupt: either the tool self-reported it
            # (e.g. exec_command killed by ESC) or the shared cancellation
            # token was tripped (web cancel). Abort the remaining calls.
            return bool(
                result.get("interrupted")
                or (self.cancellation is not None and self.cancellation.cancelled)
            )

        def record_result(
            tool_call: Any,
            function_name: str,
            function_args: dict[str, Any],
            result: dict[str, Any],
        ) -> bool:
            output_description, image_parts = emit_result(
                function_name, function_args, result
            )
            return commit_result(
                tool_call,
                function_name,
                function_args,
                result,
                output_description,
                image_parts,
            )

        i = 0
        total_calls = len(tool_calls)
        while i < total_calls:
            tool_call = tool_calls[i]
            function_name = tool_call.name

            # A user cancel aborts the whole round; fill remaining calls with
            # skipped results to keep assistant/tool pairing valid.
            if self.cancellation is not None and self.cancellation.cancelled:
                interrupted = True
            if interrupted:
                self.context.add(Message.tool(
                    tool_call.id,
                    "Tool call skipped: the user interrupted the turn.",
                ))
                i += 1
                continue

            # Collect a contiguous run of parseable concurrency-safe calls.
            batch: list[tuple[int, Any, dict[str, Any]]] = []
            if can_parallelize and self.tool_executor.is_concurrency_safe(function_name):
                j = i
                while j < total_calls:
                    candidate = tool_calls[j]
                    if not self.tool_executor.is_concurrency_safe(candidate.name):
                        break
                    try:
                        parsed = candidate.parse_arguments()
                    except (TypeError, ValueError):
                        break
                    if not isinstance(parsed, dict):
                        break
                    batch.append((j, candidate, parsed))
                    j += 1

            if len(batch) >= 2:
                if self.verbose:
                    for idx, tc, args in batch:
                        self.console.debug(
                            f"Tool call {idx+1}/{total_calls}: {tc.name}({args})"
                        )
                descriptions: list[ToolCallDescription] = []
                for _, tc, args in batch:
                    spec = registry.get(tc.name) if registry is not None else None
                    desc = build_tool_call_description(
                        tc.name, args, spec.describe if spec is not None else None
                    )
                    descriptions.append(desc)
                    call_kwargs: dict[str, Any] = {
                        "name": desc.name,
                        "primary": desc.primary,
                        "qualifiers": list(desc.qualifiers),
                    }
                    if tc.id:
                        call_kwargs["call_id"] = tc.id
                    self.console.tool(desc.text, **call_kwargs)
                labels = [_parallel_call_label(desc) for desc in descriptions]

                pool = ThreadPoolExecutor(max_workers=min(len(batch), 8))
                futures: list[Future | None] = [None] * len(batch)
                results: list[dict[str, Any] | None] = [None] * len(batch)
                emitted_meta: list[tuple[str, list[TextPart | ImagePart]] | None] = [None] * len(batch)
                emitted: set[int] = set()

                def _future_result(future: Future | None) -> dict[str, Any]:
                    if future is None or not future.done() or future.cancelled():
                        return {
                            "error": "Tool call interrupted by user.",
                            "success": False,
                            "interrupted": True,
                        }
                    if future.exception() is not None:
                        return {
                            "error": f"Tool execution failed: {future.exception()}",
                            "success": False,
                        }
                    return future.result()

                try:
                    with self.console.thinking(
                        label="Executing",
                        status_suffix=_format_parallel_batch_status(descriptions, emitted),
                    ) as indicator:
                        pending_map: dict[Future, int] = {}
                        for index, (_, tc, args) in enumerate(batch):
                            future = pool.submit(
                                self.tool_executor.execute, tc.name, args, log_call=False
                            )
                            futures[index] = future
                            pending_map[future] = index

                        while pending_map:
                            done_futures, _ = wait_futures(
                                pending_map.keys(),
                                timeout=0.1,
                                return_when=FIRST_COMPLETED,
                            )
                            if not done_futures:
                                continue
                            completed_items = sorted(
                                (pending_map.pop(future), future)
                                for future in done_futures
                            )
                            for index, future in completed_items:
                                _, tc, args = batch[index]
                                result = _future_result(future)
                                results[index] = result
                                emitted_meta[index] = emit_result(
                                    tc.name,
                                    args,
                                    result,
                                    call_id=tc.id or None,
                                    label=labels[index],
                                )
                                emitted.add(index)
                                if result.get("interrupted"):
                                    interrupted = True
                            if (
                                pending_map
                                and indicator is not None
                                and hasattr(indicator, "set_status_suffix")
                            ):
                                indicator.set_status_suffix(
                                    _format_parallel_batch_status(descriptions, emitted)
                                )
                except KeyboardInterrupt:
                    # SIGINT reaches only the main thread, so the workers'
                    # own Ctrl+C handling never runs. Cancel them through the
                    # shared token and answer unfinished calls as interrupted.
                    interrupted = True
                    if self.cancellation is not None:
                        self.cancellation.cancel()
                finally:
                    pool.shutdown(wait=not interrupted, cancel_futures=interrupted)

                # Emit any unfinished/interrupted calls so every tool_start gets
                # a matching tool_result, then commit context messages strictly
                # in original call order.
                for index, (_, tc, args) in enumerate(batch):
                    # A Ctrl+C can land between storing a result and emitting
                    # it, so key the retry on the emission itself.
                    if emitted_meta[index] is None:
                        result = results[index] or _future_result(futures[index])
                        results[index] = result
                        emitted_meta[index] = emit_result(
                            tc.name,
                            args,
                            result,
                            call_id=tc.id or None,
                            label=labels[index],
                        )
                    result = results[index]
                    meta = emitted_meta[index]
                    assert result is not None and meta is not None
                    output_description, image_parts = meta
                    if commit_result(
                        tc, tc.name, args, result, output_description, image_parts
                    ):
                        interrupted = True
                i += len(batch)
                continue

            parse_error = None
            try:
                function_args = tool_call.parse_arguments()
            except (TypeError, ValueError) as exc:
                function_args = {}
                parse_error = str(exc)

            if parse_error is not None:
                self.console.error(f"Failed to parse tool args: {parse_error}")
                # Rewrite the malformed call in the stored assistant message so
                # the next request does not re-send invalid JSON and get rejected
                # by the provider, which would poison the whole session.
                sanitize_unparseable_tool_calls(self.context)

            if self.verbose:
                self.console.debug(f"Tool call {i+1}/{total_calls}: {function_name}({function_args})")

            if self.cancellation is not None and self.cancellation.cancelled:
                interrupted = True
                self.context.add(Message.tool(
                    tool_call.id,
                    "Tool call skipped: the user interrupted the turn.",
                ))
                i += 1
                continue

            if parse_error is not None:
                result = {"error": f"Invalid tool arguments: {parse_error}", "success": False}
            elif self.cancellation is not None and self.cancellation.cancelled:
                result = {
                    "error": "Tool call skipped: the user interrupted the turn.",
                    "success": False,
                    "interrupted": True,
                }
            else:
                spec = registry.get(function_name) if registry is not None else None
                if spec is not None and spec.gate == GATE_INTERACTIVE:
                    # Waiting on the user: an "Executing" timer would imply
                    # the agent is busy while the question sheet is open, and
                    # the wait is not tool time in the round statistics.
                    t_wait = time.monotonic()
                    result = self.tool_executor.execute(function_name, function_args)
                    self._user_wait_seconds = (
                        getattr(self, "_user_wait_seconds", 0.0) + time.monotonic() - t_wait
                    )
                else:
                    with self.console.thinking(label="Executing", status_suffix=function_name):
                        result = self.tool_executor.execute(function_name, function_args)

            if record_result(tool_call, function_name, function_args, result):
                interrupted = True
            i += 1

        # Keep all tool replies adjacent to their assistant call before adding
        # the images. Persist them so follow-ups, retries, and saved sessions
        # retain the same visual evidence as the first request.
        if image_content:
            self.context.add(Message.user(image_content, display_content=""))

        total_elapsed = time.monotonic() - t_all
        if self.verbose and len(tool_calls) > 1:
            self.console.debug(f"All {len(tool_calls)} tool calls completed in {total_elapsed:.1f}s")

        return TurnOutcome.USER_INTERRUPTED if interrupted else TurnOutcome.COMPLETED

    def _resolve_unexecuted_tool_calls(self, message: dict[str, Any]) -> None:
        """Keep history valid when a turn ends on tool calls that never ran.

        Providers reject an assistant message whose tool calls have no matching
        results, so leaving the pair unresolved would fail every later request
        in the session rather than just this round. Each call is answered with a
        synthetic result, exactly as an interrupted round does. A call that
        arrived without an id cannot be answered at all — the truncation cut it
        that early — so the whole message is withdrawn instead.
        """
        tool_calls = message.tool_calls or []
        if all(tool_call.id for tool_call in tool_calls):
            for tool_call in tool_calls:
                self.context.add(Message.tool(
                    tool_call.id,
                    (
                        "Tool call skipped: the response was cut off before the "
                        "call was complete, so it was never executed."
                    ),
                ))
            # The truncated message stays in history (paired with the synthetic
            # results), so rewrite any tool call whose JSON was cut off mid-string
            # before the session saves it — otherwise the next request is rejected.
            sanitize_unparseable_tool_calls(self.context)
        else:
            self.context.drop_last(message)

    def _inject_pending_steer(self) -> bool:
        """Add pending input and notifications before the next agentic iteration."""
        if self.input_broker is None:
            return False
        injected = self._inject_inbox()
        submission = self.input_broker.submission
        if submission is None or not submission.steer:
            return injected
        query = _strip_at_marks(submission.text.strip())
        if not query or is_local_query(query):
            return injected
        try:
            submission = self.input_broker.get_nowait(submission.id)
        except queue.Empty:
            return injected

        created_at = time.time()
        # Framed by rules like any other message, even mid-round.
        self.console.rule()
        self.console.user_input(
            query,
            source=submission.source,
            submission_id=submission.id,
            steer=True,
            with_rule=False,
            created_at=created_at,
        )
        self.console.rule()
        self.context.add(Message.user(query, created_at=created_at))
        return True

    def _inject_inbox(self, *, steer: bool = True) -> bool:
        """Deliver queued notifications as one inbox message.

        In a one-shot run, the delivery that leaves nothing queued and nothing
        able to notify is marked final, because its reply is the result. This
        holds mid-round too: a process may exit while the model is working.
        """
        if self.input_broker is None:
            return False
        events, dropped = self.input_broker.drain_events()
        if not events and not dropped:
            return False
        # Decided after draining: a large backlog is delivered in several batches.
        final = (
            self._one_shot
            and self.input_broker.inbox_size == 0
            and not self.tool_executor.has_pending_notifications()
        )
        text, display = format_inbox_message(events, dropped, final=final)
        inbox_payload = format_inbox_payload(events, dropped)
        # Framed by rules like a user message, whether it starts a round or
        # arrives mid-round.
        self.console.rule()
        if not steer:
            # Announced before the notifications so they stay last.
            self._maybe_announce_peers()
        created_at = time.time()
        self.console.user_input(
            display,
            source="inbox",
            steer=steer,
            with_rule=False,
            created_at=created_at,
            inbox=inbox_payload,
        )
        self.console.rule()
        self.context.add(Message.inbox(text, display_content=display, created_at=created_at))
        return True

    def get_response(self):
        """Process the context and update the current response.

        Fatal API errors (auth, quota, bad request, …) are caught, displayed
        to the user, and cause the turn to end gracefully rather than crash.
        """

        iteration = 0
        t_turn_start = time.monotonic()
        self._last_interrupted = False
        self._last_turn_outcome = TurnOutcome.COMPLETED
        self._last_error = None
        self._interrupt_reverts_prompt = False
        self._failure_reverts_prompt = False
        turn_has_response = False
        auto_continues = 0

        while True:
            iteration += 1
            events = getattr(self, "events", None)
            if events is not None:
                events.publish(
                    "iteration_start", iteration=iteration, round_id=self.round_id
                )
            t_iter = time.monotonic()
            if self.verbose and iteration > 1:
                self.console.debug(f"--- Agentic loop iteration {iteration} ---")

            # call_api appends the assistant message only on success, so a failed
            # attempt leaves no partial assistant turn behind. Context maintenance
            # performed before the request remains in place for non-interactive
            # callers; the interactive round wrapper restores its pre-submit
            # snapshot when returning the failed prompt to the editor.
            try:
                # A test double or alternate caller that replaces call_api is
                # a normal completed response unless it explicitly overrides
                # this value.
                self._last_finish_reason = "stop"
                message = self.call_api()
            except RequestInterrupted:
                self._last_turn_outcome = TurnOutcome.USER_INTERRUPTED
                self.console.system("Request cancelled.")
                self._last_interrupted = True
                self._interrupt_reverts_prompt = not turn_has_response
                return None
            except RuntimeError as e:
                self._last_turn_outcome = TurnOutcome.FAILED
                self._last_error = str(e)
                self._failure_reverts_prompt = not turn_has_response
                self.console.error(f"API call failed: {e}")
                return None

            # call_api appends the completed assistant message. From this point
            # cancellation must preserve the turn (including tool results from
            # completed iterations) rather than withdrawing the user's prompt.
            turn_has_response = True
            publish_progress = getattr(self, "_publish_round_progress", None)
            if publish_progress is not None:
                publish_progress()
            content = message.text
            if content:
                # The stream sink renders buffered Markdown and emits the final
                # event on close, so avoid printing it twice here.
                if not self.stream:
                    self.console.response(
                        content, created_at=message.created_at, model=message.model
                    )

            finish_reason = self._last_finish_reason
            if finish_reason == "content_filter":
                self._last_turn_outcome = TurnOutcome.FAILED
                self._last_error = "Response was stopped by the provider's content filter."
                self.console.warn(self._last_error)
                if message.tool_calls:
                    self._resolve_unexecuted_tool_calls(message)
                elif not content.strip() and not message.provider_state:
                    self.context.drop_last(message)
                return content or None

            # An assistant turn with neither text nor tool calls is unfinished
            # whatever the provider reported: the model spent the round on
            # reasoning alone (or the visible part was dropped) and the task is
            # left mid-flight, so it needs the same continuation as a truncated
            # response rather than ending the turn silently.
            empty_response = not message.text.strip() and not message.tool_calls
            if finish_reason in (None, "length") or empty_response:
                if message.tool_calls:
                    self._last_turn_outcome = TurnOutcome.FAILED
                    self._last_error = (
                        "Response was truncated during a tool call; cannot "
                        "automatically continue safely."
                    )
                    self.console.warn(self._last_error)
                    self._resolve_unexecuted_tool_calls(message)
                    return content or None
                if empty_response and not message.provider_state:
                    # Nothing in this message reaches the next request: no text,
                    # no tool call, no provider state to replay. Left in history
                    # it is re-sent every round for the rest of the session (and
                    # some providers reject a contentless assistant turn), so the
                    # continuation restarts from the exact pre-call context.
                    self.context.drop_last(message)
                if auto_continues >= self.MAX_AUTO_CONTINUES:
                    self._last_turn_outcome = TurnOutcome.FAILED
                    self._last_error = (
                        "Response is still unfinished after "
                        f"{auto_continues} automatic continuations; stopping."
                    )
                    self.console.warn(self._last_error)
                    return content or None
                auto_continues += 1
                if finish_reason == "length":
                    reason = "the output-token limit was reached"
                elif finish_reason is None:
                    reason = "the response ended without a terminal finish reason"
                else:
                    reason = "the response carried no text or tool call"
                self.console.warn(
                    f"Unfinished response ({reason}); automatically continuing "
                    f"({auto_continues}/{self.MAX_AUTO_CONTINUES})."
                )
                continue

            if not message.tool_calls:
                if self.verbose:
                    turn_elapsed = time.monotonic() - t_turn_start
                    self.console.debug(f"Turn complete: {iteration} iteration(s) in {turn_elapsed:.1f}s")
                return content or None

            t_tools = time.monotonic()
            self._user_wait_seconds = 0.0
            try:
                outcome = self.execute_tool_calls(message.tool_calls)
            finally:
                note_tool_time = getattr(self, "_note_tool_time", None)
                if note_tool_time is not None:
                    note_tool_time(
                        time.monotonic() - t_tools - self._user_wait_seconds
                    )
                publish_progress = getattr(self, "_publish_round_progress", None)
                if publish_progress is not None:
                    publish_progress()
            # A skill loaded this round may contribute tools; `self.tools` is a
            # live registry view, so the next loop iteration advertises them
            # automatically with no manual rebuild.

            if outcome is True or outcome == TurnOutcome.USER_INTERRUPTED:
                # The user cancelled a tool mid-round. Stop the agentic loop
                # and return to the prompt instead of feeding the (partial)
                # tool results back to the model for another iteration.
                self.console.system("Turn interrupted.")
                self._last_interrupted = True
                self._last_turn_outcome = outcome
                return None

            self._inject_pending_steer()

            if self.verbose:
                iter_elapsed = time.monotonic() - t_iter
                self.console.debug(f"Iteration {iteration} total: {iter_elapsed:.1f}s")

    # ----- bash command (!) ------------------------------------------------

    def _run_bash_command(self, command: str) -> None:
        """Execute a shell command starting with '!' directly, without sending to the model.

        Output is streamed in real-time and the command can be interrupted via Ctrl+C.
        """
        # The executor logs the call itself (as exec_command); announcing it
        # here too would leave a second, unanswered call in the Web UI.
        arguments = {"command": command}
        # A shell command is not an agent round: no model, no statistics.
        with AgentCommandsMixin._round_timer(self, record=False):
            with self._operation("shell command"):
                with self.console.thinking(label="Executing", status_suffix="exec_command"):
                    result = self.tool_executor.execute("exec_command", arguments, user_command=True)
        success = result.get("success", False)
        registry = getattr(self.tool_executor, "registry", None)
        spec = registry.get("exec_command") if registry is not None else None
        self.console.tool_result(
            describe_tool_output(
                "exec_command",
                result,
                spec.describe_output if spec is not None else None,
            ),
            success=success,
        )
        cleanup_error = discard_tool_result_artifact(result)
        if cleanup_error:
            self.console.warn(f"Could not remove temporary tool output: {cleanup_error}")

    def _restart_session(self, persona: PersonaInfo | None = None) -> bool:
        """Save the current session and start a fresh one for a persona change."""
        with self._identity_change() as acquired:
            if not acquired:
                return False
            if self._session_id and self.context.messages:
                try:
                    self.save_session(self._session_id)
                    self.console.system(f"Session '{self._session_id}' saved.")
                except Exception as e:
                    self.console.warn(f"Could not save session before clear: {e}")

            # Reserve the directory so concurrent agents cannot choose the same ID.
            session_id = self._reserve_session_id()
            with self._session_switch_guard(session_id) as reserved:
                if not reserved:
                    return False
                self._start_fresh_session(session_id, persona)
                return True

    def _start_fresh_session(self, session_id: str, persona: PersonaInfo | None) -> None:
        store = self._session_store_for(session_id)
        # Claim the destination before stopping any outgoing work. A failed
        # claim or shutdown must not drop messages acknowledged for that session.
        if self._session_changed is not None:
            self._session_changed(session_id, self.session_name)
        try:
            self.tool_executor.shutdown_processes(clear=True)
            self.context.replace_messages([])
        except BaseException:
            self._restore_identity(self._session_id, self.session_name)
            raise
        self._session_id = session_id
        self._session_store = store
        self._session_revision_id = None
        if self.input_broker is not None:
            self.input_broker.clear_events()
        if persona is not None:
            self.persona = persona
            self.presence.update(persona=persona.name)
        # A fresh conversation must not inherit a resumed session's snapshot.
        self.system_prompt = self._build_system_prompt()
        self.context.system_prompt.content = self.system_prompt
        self._peers_announced = False
        self.tool_executor.clear_file_observations()
        self.context.compaction_state = CompactionState()
        self.round_id = 0
        self.token_totals = {key: 0 for key in self.token_totals}
        self.tool_compaction_totals = {key: 0 for key in self.tool_compaction_totals}
        self.compaction_totals = {key: 0 for key in self.compaction_totals}
        reset_rounds = getattr(self, "_reset_round_history", None)
        if reset_rounds is not None:
            reset_rounds()
        self._compaction_floor_tokens = None
        self.tool_executor.reset_skill_tools()
        self.tool_executor._loaded_skills.clear()
        self._sync_plan()
        self.tool_executor._skill_loads.clear()
        self._last_interrupted = False
        self._last_turn_outcome = TurnOutcome.COMPLETED
        # Create and persist the branch root before the first round.
        self._install_change_tracker()
        self.save_session(self._session_id, reason="initial")
        self.console.system(f"Started new session '{self._session_id}'.")

    # ----- main loops -------------------------------------------------------

    def _run_terminal_loop(self, terminal: TerminalInput) -> None:
        """Keep the editor active while agent rounds run on a worker thread."""
        assert self.input_broker is not None
        executor = ThreadPoolExecutor(max_workers=1, thread_name_prefix="ene-agent")
        active: Future | None = None
        exit_requested = False
        should_exit = False
        prompts: PromptDriver | None = None

        def cancel() -> None:
            if self.cancellation is not None:
                self.cancellation.cancel()

        def pending_text() -> str | None:
            item = self.input_broker.submission
            return item.text if item is not None else None

        def edit_pending() -> str | None:
            item = self.input_broker.withdraw()
            if item is not None:
                terminal.app.invalidate()
            return item.text if item is not None else None

        terminal.set_runtime_state(
            cancel=cancel,
            pending_text=pending_text,
            edit_pending=edit_pending,
            can_submit_while_pending=lambda text: (
                self.is_instant_command(text)
                or self.input_broker.accepts_while_pending(text)
            ),
        )
        if self.cancellation is not None:
            self.cancellation.watch_keyboard = False
        self.console.interactive_input = True
        self.console.status_sink = terminal.set_status
        self.console.context_status_sink = getattr(terminal, "set_context_status", None)
        set_plan = getattr(terminal, "set_plan", None)
        self.console.plan_sink = set_plan
        if set_plan is not None:
            set_plan(self.tool_executor.plan)
        publish_context_status = getattr(self, "_publish_context_status", None)
        if publish_context_status is not None:
            publish_context_status()

        set_process_status = getattr(terminal, "set_process_status", None)
        self._process_status_sink = set_process_status
        if set_process_status is not None:
            self._process_status_changed(*self.tool_executor.process_counts())

        async def loop() -> None:
            nonlocal active, exit_requested, should_exit, prompts
            ui_loop = asyncio.get_running_loop()
            input_ready = asyncio.Event()
            wait_indicator = None

            def stop_wait_indicator() -> None:
                nonlocal wait_indicator
                if wait_indicator is not None:
                    wait_indicator.__exit__(None, None, None)
                    wait_indicator = None

            def wake_input() -> None:
                def refresh() -> None:
                    input_ready.set()
                    terminal.app.invalidate()

                ui_loop.call_soon_threadsafe(refresh)

            self.input_broker.add_listener(wake_input)
            prompts = PromptDriver(terminal)
            prompts.start()

            def reset_timeline() -> None:
                future = asyncio.run_coroutine_threadsafe(
                    prompts.reset_timeline(), ui_loop
                )
                future.result()

            self.console.timeline_reset_sink = reset_timeline

            async def show_prompt(prompt):
                async with prompts.paused():
                    if prompt.kind == "choice":
                        return await self.console.ask_choice_terminal_async(prompt)
                    terminal_message = prompt.message.splitlines()[0]
                    if prompt.kind == "select":
                        return await self.console.select_terminal_async(
                            terminal_message,
                            choices=prompt.choices,
                            default=prompt.default or None,
                        )
                    return await self.console.ask_text_terminal_async(
                        terminal_message, default=prompt.default
                    )

            async def terminal_ask(prompt):
                future = asyncio.run_coroutine_threadsafe(
                    show_prompt(prompt), ui_loop
                )
                return await asyncio.wrap_future(future)

            if self.prompt_broker is not None:
                self.prompt_broker.set_terminal_adapter(terminal_ask)

            set_session_label = getattr(terminal, "set_session_label", None)
            try:
                while True:
                    if set_session_label is not None:
                        set_session_label(self.session_name or self._session_id)
                    item = self.input_broker.submission
                    should_show_wait = (
                        active is None
                        and item is not None
                        and item.ready_at is not None
                        and not item.ready
                    )
                    if should_show_wait and wait_indicator is None:
                        wait_indicator = self.console.thinking(
                            label="Waiting",
                            countdown=max(0, item.ready_at - time.monotonic()),
                        )
                        wait_indicator.__enter__()
                    elif not should_show_wait:
                        stop_wait_indicator()

                    input_task = asyncio.create_task(input_ready.wait())
                    prompt_task = prompts.task
                    wait = {input_task}
                    if prompt_task is not None:
                        wait.add(prompt_task)
                    if active is not None:
                        wait.add(asyncio.wrap_future(active))
                    done, _ = await asyncio.wait(
                        wait, return_when=asyncio.FIRST_COMPLETED
                    )
                    if input_task in done:
                        input_ready.clear()
                    else:
                        input_task.cancel()

                    if active is not None and active.done():
                        should_exit = active.result()
                        active = None
                        terminal.set_busy(False)
                        if exit_requested or should_exit:
                            return
                        draft = getattr(self, "_rewind_draft", None)
                        if draft is not None:
                            self._rewind_draft = None
                            await prompts.restart(draft)
                        if self.input_broker.has_work:
                            stop_wait_indicator()
                            active = executor.submit(self._run_round)
                            terminal.set_busy(True)

                    if active is None and self.input_broker.has_work:
                        stop_wait_indicator()
                        active = executor.submit(self._run_round)
                        terminal.set_busy(True)
                    elif self.input_broker.pending:
                        # The round owns the conversation, not this loop, so
                        # a command that stays clear of it answers now.
                        self._run_instant_command()

                    # Only act on the prompt this iteration waited on: a pause
                    # that started meanwhile owns the editor and will restart it.
                    if prompt_task is not None and prompt_task in done and prompts.task is prompt_task:
                        try:
                            text = prompt_task.result()
                        except asyncio.CancelledError:
                            if prompts.suspended:
                                await prompts.wait_resumed()
                            else:
                                # Cancelled with no pause owning it; reopen the
                                # editor so the loop cannot spin on a done task.
                                await prompts.restart()
                            continue
                        except (EOFError, KeyboardInterrupt):
                            if active is None:
                                return
                            exit_requested = True
                            cancel()
                            await prompts.restart()
                            continue

                        text = text.strip()
                        if not text:
                            await prompts.restart()
                            continue
                        if (
                            self.input_broker.pending
                            and self.is_instant_command(text)
                        ):
                            self.console.user_input(text, source="terminal")
                            self._run_command(text)
                        else:
                            try:
                                self.check_submission(text)
                                self.input_broker.submit(text, source="terminal")
                            except ValueError as exc:
                                await prompts.restart(text)
                                self.console.warn(str(exc))
                                continue
                        await prompts.restart()
                        terminal.app.invalidate()
                        if active is None and self.input_broker.has_work:
                            stop_wait_indicator()
                            active = executor.submit(self._run_round)
                            terminal.set_busy(True)
                    elif prompt_task is not None and prompt_task in done:
                        await prompts.wait_resumed()
            finally:
                stop_wait_indicator()
                self.input_broker.remove_listener(wake_input)
                await prompts.stop()
                self.console.timeline_reset_sink = None
                if active is not None:
                    await asyncio.wrap_future(active)

        try:
            with patch_stdout(raw=True):
                asyncio.run(loop())
        finally:
            executor.shutdown(wait=True)
            if self.cancellation is not None:
                self.cancellation.watch_keyboard = True
            self._process_status_sink = None
            if set_process_status is not None:
                set_process_status("")
            self.console.interactive_input = False
            self.console.status_sink = None
            self.console.context_status_sink = None
            self.console.plan_sink = None
            self.console.timeline_reset_sink = None
            close_title = getattr(terminal, "close_title", None)
            if close_title is not None:
                close_title()

    def _run_round(self) -> bool:
        """Run one queued submission, absorbing an unexpected failure.

        Rounds execute on a worker thread whose future the UI loop reads. An
        exception escaping here would tear the whole chat session down over a
        single bad turn, so it is reported and the session stays at the prompt —
        matching how get_response already handles API failures.
        """
        try:
            return self._process_next_submission()
        except Exception as e:
            self.console.warn(f"Round failed: {e}", exc_info=self.verbose)
            return False
        finally:
            publish_context_status = getattr(self, "_publish_context_status", None)
            if publish_context_status is not None:
                publish_context_status()

    def _process_next_submission(self) -> bool:
        assert self.input_broker is not None
        try:
            submission = self.input_broker.get_nowait()
        except queue.Empty:
            return self._process_inbox()
        return self._process_query(submission)

    def _process_inbox(self) -> bool:
        """Run one round that delivers queued notifications to the model."""
        if not self._inject_inbox(steer=False):
            return False
        self.round_id += 1
        with AgentCommandsMixin._round_timer(self):
            with self._operation("agent response"):
                self.get_response()
        try:
            self.save_session(self._session_id, reason="round")
        except Exception as e:
            self.console.warn(f"Could not save session round: {e}")
        return False

    def _run_command(self, query: str) -> bool:
        """Dispatch a built-in /command. Returns True when chat should stop."""
        cmd_word = query.split()[0][1:].lower()
        if cmd_word in self.COMMANDS:
            return self._handle_command(query)
        self.console.warn(
            f"Unknown command: /{cmd_word}. Type /help for available commands."
        )
        return False

    def _skill_invocation_prompt(self, name: str, arguments: str) -> str:
        """Build the model-facing request for an explicit /skill invocation."""
        if arguments:
            return arguments
        return (
            f"The user explicitly invoked the '{name}' skill without additional task "
            "context. If SKILL.md clearly defines a `Default invocation` workflow, "
            "perform it. Otherwise, do not infer or start a task; briefly acknowledge "
            "the loaded skill and ask what the user wants to do with it."
        )

    def _prepare_skill_invocation(self, query: str) -> str | None:
        """Load an explicitly invoked skill and return its user instruction."""
        parts = query.split(maxsplit=1)
        name = parts[0][1:].lower()
        arguments = parts[1] if len(parts) > 1 else ""
        if self._record_skill_load(name) is None:
            return None
        self.console.system(
            f"Loaded skill '{name}' into context. It will guide the next response."
        )
        return self._skill_invocation_prompt(name, arguments.strip())

    def _run_instant_command(self) -> bool:
        """Run the pending submission now when it is safe to run mid-round.

        Called on the UI thread while a round runs on the worker thread, from
        either terminal or web input. Commands the round cannot conflict with
        (see :attr:`INSTANT_COMMANDS`) answer straight away; everything else
        stays pending and runs once the round ends. Returns whether one ran.
        """
        assert self.input_broker is not None
        submission = self.input_broker.submission
        if submission is None:
            return False
        query = submission.text.strip()
        if (
            not submission.ready
            or not self.is_instant_command(query)
        ):
            return False
        try:
            submission = self.input_broker.get_nowait(submission.id)
        except queue.Empty:
            return False  # withdrawn for editing while we were reading it
        self.console.user_input(
            query, source=submission.source, submission_id=submission.id
        )
        self._run_command(query)
        return True

    def _process_query(self, submission: UserSubmission) -> bool:
        """Process one user submission. Return True when chat should exit."""
        query = _strip_at_marks(submission.text.strip())
        if not query:
            return False
        self.console.rule()
        submitted_at = time.time()
        self.console.user_input(
            query,
            source=submission.source,
            submission_id=submission.id,
            with_rule=False,
            created_at=submitted_at,
        )
        if query.lower() in ("exit", "quit"):
            return True
        is_command = is_slash_command(query)
        if is_command:
            cmd_word = query.split()[0][1:].lower()
        if query.startswith("!"):
            bash_cmd = query[1:].strip()
            if bash_cmd:
                self._run_bash_command(bash_cmd)
            else:
                self.console.warn("Usage: !<shell command>")
            return False
        messages_before_round = list(self.context.messages)
        compaction_state_before_round = self.context.compaction_state
        round_before_round = self.round_id
        revision_before_round = self._session_revision_id
        compaction_floor_before_round = self._compaction_floor_tokens
        peers_announced_before_round = self._peers_announced
        skill_state_before_round = None
        if is_command:
            if cmd_word in self.COMMANDS:
                return self._run_command(query)
            if cmd_word not in self.skills:
                return self._run_command(query)
            skill_state_before_round = self.tool_executor.skill_state()
            model_query = self._prepare_skill_invocation(query)
            if model_query is None:
                return False
        else:
            model_query = query

        # Announced before the prompt so the user's message stays last, and
        # after the snapshot so a withdrawn round takes the notice with it.
        self._maybe_announce_peers()
        self.context.add(Message.user(
            model_query,
            display_content=query if model_query != query else None,
            created_at=submitted_at,
        ))
        self.round_id += 1
        self.console.rule()
        with AgentCommandsMixin._round_timer(self):
            with self._operation("agent response"):
                self.get_response()

        restore_prompt = (
            self._last_interrupted and self._interrupt_reverts_prompt
        ) or (
            getattr(self, "_last_turn_outcome", None) == TurnOutcome.FAILED
            and getattr(self, "_failure_reverts_prompt", False)
        )
        if restore_prompt:
            # No assistant message was completed, so withdraw the untouched
            # prompt and restore the exact pre-submit state. External side
            # effects cannot exist yet because no tool call was received.
            self.context.replace_messages(messages_before_round)
            self.context.compaction_state = compaction_state_before_round
            self._session_revision_id = revision_before_round
            self._compaction_floor_tokens = compaction_floor_before_round
            self._peers_announced = peers_announced_before_round
            if skill_state_before_round is not None:
                self.tool_executor.restore_skill_state(skill_state_before_round)
            self.round_id = round_before_round
            self.console.reset_timeline()
            self._replay_context()
            self._set_rewind_draft(submission.text)
            if not self._last_interrupted and self._last_error:
                # The timeline reset removed the first rendering of this error.
                self.console.error(f"API call failed: {self._last_error}")
            action = "cancelled" if self._last_interrupted else "failed"
            self.console.system(
                f"Turn {action}. Message restored to the editor."
            )
        # If interruption happened after at least one assistant/tool step,
        # keep that useful history as-is; get_response already reported it.

        try:
            self.save_session(self._session_id, reason="round")
        except Exception as e:
            self.console.warn(f"Could not save session round: {e}")
        return False

    def _initialize_chat_session(self, resumed_session_id: str | None = None) -> None:
        """Discover serving limits and initialize session persistence."""
        self._discover_model_limits()
        self._session_id = resumed_session_id or self._reserve_session_id()
        if self._session_store is None or self._session_store.session_id != self._session_id:
            self._session_store = self._session_store_for(self._session_id)
            self._session_revision_id = self._session_store.head_id
        if self.changes is None or self.changes.session_id != self._session_id:
            self._install_change_tracker()
        if not self._session_store.exists:
            self.save_session(self._session_id, reason="initial")

        try:
            pruned = prune_tool_result_artifacts(self.work_dir, self._session_id)
        except OSError as e:
            # Stale captures cost disk, not correctness — never fail startup.
            self.console.warn(f"Could not prune old tool-result captures: {e}")
        else:
            if pruned and self.verbose:
                self.console.debug(
                    f"Pruned tool-result captures from {pruned} old session(s)"
                )

    def run_headless_loop(self, stop_event: threading.Event) -> None:
        """Consume broker input while a detached worker owns the agent."""
        assert self.input_broker is not None
        wake = threading.Event()
        wait_indicator = None
        executor = ThreadPoolExecutor(max_workers=1, thread_name_prefix="ene-agent")
        active: Future | None = None
        self.input_broker.add_listener(wake.set)
        try:
            while not stop_event.is_set():
                if active is not None and active.done():
                    if active.result():
                        stop_event.set()
                        break
                    active = None
                item = self.input_broker.submission
                should_wait = (
                    active is None
                    and item is not None
                    and item.ready_at is not None
                    and not item.ready
                )
                if should_wait and wait_indicator is None:
                    wait_indicator = self.console.thinking(
                        label="Waiting",
                        countdown=max(0, item.ready_at - time.monotonic()),
                    )
                    wait_indicator.__enter__()
                elif not should_wait and wait_indicator is not None:
                    wait_indicator.__exit__(None, None, None)
                    wait_indicator = None
                if active is None and self.input_broker.has_work:
                    active = executor.submit(self._run_round)
                elif active is not None and self.input_broker.pending:
                    self._run_instant_command()
                wake.wait(0.1 if active is not None else 0.5)
                wake.clear()
        finally:
            if wait_indicator is not None:
                wait_indicator.__exit__(None, None, None)
            self.input_broker.remove_listener(wake.set)
            executor.shutdown(wait=True)

    def _startup_details(self) -> dict[str, str]:
        efforts = self.supported_reasoning_efforts
        if efforts:
            reasoning = f"{self._reasoning_source_label()} · {self.reasoning_effort} effort"
        else:
            status = "detected" if self._reasoning_observed else "auto"
            reasoning = f"{status} (server default)"
        # Read-only: the live worker rebuilds these details on every status
        # probe, which is far more often than a round runs.
        peers = self.presence.peers()
        details = {
            "model": f"{self.provider_name}/{self.model}",
            "context": f"{self.context_length:,} context / {self.max_output_tokens:,} max output tokens",
            "reasoning": reasoning,
            "persona": self.persona.name,
            "skills": self._skills_summary(),
            "workspace": self.work_dir,
        }
        if peers:
            details["peers"] = (
                f"{len(peers)} other agent(s) in this workspace · /agents"
            )
        return details

    def chat_loop(self, resumed_session_id: str | None = None):

        self._initialize_chat_session(resumed_session_id)
        self.console.startup_panel(**self._startup_details())

        _wd = self.tool_executor._work_dir or os.getcwd()
        self._refresh_slash_commands()
        terminal = TerminalInput(
            history_path=str(self._ene_dir() / "history"),
            work_dir=_wd,
            commands=self._slash_commands,
            system_message=self.console.system,
            title_name=self.session_name or Path(_wd).name,
            session_label=self.session_name or self._session_id,
        )

        try:
            self._run_terminal_loop(terminal)
        finally:
            session_saved = False
            try:
                self.save_session(self._session_id)
                session_saved = True
            except Exception as e:
                self.console.warn(f"Could not save session before exit: {e}")
            self.close()
            self._print_token_summary(resume=self._session_id if session_saved else None)

    def close(self) -> None:
        """Release provider, process, skill, and change-tracking resources."""
        if self._closed:
            return
        self._closed = True
        try:
            if self.changes is not None:
                self.changes.close()
        finally:
            try:
                if hasattr(self, "_batch_provider_lock"):
                    self.cancel_batch_completions()
                self.provider.close()
            finally:
                try:
                    self.tool_executor.shutdown_processes()
                finally:
                    try:
                        self.tool_executor.shutdown_tool_resources(clear=True)
                    finally:
                        self.presence.close()

    def execute(
        self,
        query: str,
        *,
        manage_operation: bool = True,
        notify_timeout: float = DEFAULT_NOTIFY_TIMEOUT,
        allow_shell_shortcut: bool = True,
    ):
        self.console.system(f"Executing query: {query}")
        t0 = time.time()

        if self._session_id is None:
            self._session_id = time.strftime("%Y%m%d_%H%M%S")

        # Strip @ prefix from file-path references
        query = _strip_at_marks(query)

        # bash command shortcut: !<command>
        if allow_shell_shortcut and query.startswith("!"):
            bash_cmd = query[1:].strip()
            if bash_cmd:
                self._run_bash_command(bash_cmd)
            else:
                self.console.warn("Usage: !<shell command>")
            return None

        self._maybe_announce_peers()
        user_message = Message.user(query, created_at=time.time())
        self.context.add(user_message)

        self.console.rule()

        self._one_shot = True
        try:
            operation = self._operation("agent response") if manage_operation else nullcontext()
            with AgentCommandsMixin._round_timer(self):
                with operation:
                    response = self.get_response()
            # A one-shot run is not finished while its work can still notify:
            # deliver each notification as a further round, like an idle session.
            # The last delivery asks for the complete answer, because that reply
            # becomes the run's result; a round without a reply keeps the earlier one.
            while True:
                operation = (
                    self._operation("waiting for notifications")
                    if manage_operation else nullcontext()
                )
                with operation:
                    status = self._await_inbox(notify_timeout)
                if status == "done":
                    break
                if status == "cancelled":
                    self.console.system("Stopped waiting for notifications.")
                    self._last_interrupted = True
                    self._last_turn_outcome = TurnOutcome.USER_INTERRUPTED
                    break
                if status == "timeout":
                    # Nothing left can notify, so this delivery is the final one.
                    self.tool_executor.shutdown_processes()
                    self.input_broker.post_event(idle_timeout_notice(notify_timeout), "harness")
                operation = self._operation("agent response") if manage_operation else nullcontext()
                with AgentCommandsMixin._round_timer(self):
                    with operation:
                        self._inject_inbox(steer=False)
                        self.round_id += 1
                        round_response = self.get_response()
                if round_response is not None:
                    response = round_response
        finally:
            self._one_shot = False

        t1 = time.time()
        self.console.system(f"Execution time: {t1 - t0:.2f} seconds")
        self._print_token_summary()
        return response

    def _await_inbox(self, timeout: float) -> str:
        """Wait for a one-shot run's next notification.

        Returns ``"deliver"`` when one is queued, ``"done"`` when the last turn
        did not complete or nothing remains that could notify, ``"timeout"``
        after *timeout* seconds without a notification, and ``"cancelled"``
        when the user cancels the wait.
        """
        broker = self.input_broker
        if broker is None:
            return "done"
        wake = threading.Event()
        broker.add_listener(wake.set)
        deadline = time.monotonic() + timeout
        indicator = None
        try:
            with CancelWatcher(self.cancellation) as watcher:
                while True:
                    if self._last_turn_outcome != TurnOutcome.COMPLETED:
                        return "done"
                    if broker.inbox_ready:
                        return "deliver"
                    if not self.tool_executor.has_pending_notifications():
                        return "deliver" if broker.inbox_size else "done"
                    if watcher.is_cancelled:
                        return "cancelled"
                    remaining = deadline - time.monotonic()
                    if remaining <= 0:
                        # Batching delays delivery, not arrival. Do not stop
                        # live work when a notification is already queued.
                        return "deliver" if broker.inbox_size else "timeout"
                    if indicator is None:
                        indicator = self.console.thinking(
                            label="Waiting for notifications", countdown=timeout
                        )
                        indicator.__enter__()
                    # Short enough to notice a cancellation promptly.
                    wake.wait(min(0.1, remaining))
                    wake.clear()
        except KeyboardInterrupt:
            return "cancelled"
        finally:
            if indicator is not None:
                indicator.__exit__(None, None, None)
            broker.remove_listener(wake.set)

    def _tool_compaction_summary(self) -> str:
        totals = self.tool_compaction_totals
        original = totals["original_chars"]
        retained = totals["retained_chars"]
        if not totals["calls"] or not original:
            return "none"
        saved = max(0, round((1 - retained / original) * 100))
        original_tokens = self.token_estimator.chars_to_tokens(original)
        retained_tokens = self.token_estimator.chars_to_tokens(retained)
        return (
            f"{totals['calls']} result(s), ~{original_tokens:,}→{retained_tokens:,} "
            f"tokens (-{saved}%)"
        )

    def _compaction_summary(self) -> str:
        totals = self.compaction_totals
        if not totals["count"]:
            return "none"
        before = totals["tokens_before"]
        after = totals["tokens_after"]
        saved = max(0, round((1 - after / before) * 100)) if before else 0
        return (
            f"{totals['count']}×, ~{before:,}→{after:,} tokens (-{saved}%) cumulative"
        )

    def _print_token_summary(self, resume: str | None = None):
        if resume is None:
            self.console.system(
                f"Total tokens used: {self.token_totals['total']} "
                f"(input: {self.token_totals['prompt']}, cached input: {self.token_totals['cached_prompt']}, "
                f"output: {self.token_totals['completion']}, reasoning: {self.token_totals['reasoning']})"
            )
            return
        self.console.session_end_panel(
            total=self.token_totals["total"],
            prompt=self.token_totals["prompt"],
            cached_prompt=self.token_totals["cached_prompt"],
            completion=self.token_totals["completion"],
            reasoning=self.token_totals["reasoning"],
            resume=resume,
        )
