"""Provider-neutral completion contracts for the ene agent."""

from __future__ import annotations

from abc import ABC, abstractmethod
from dataclasses import dataclass, field
from typing import Any, Callable

from ene.messages import Message
from ene.models import ReasoningEffort, normalize_reasoning_efforts


class ProviderError(RuntimeError):
    """Provider failure with retry semantics understood by the agent loop."""

    def __init__(
        self,
        message: str,
        *,
        status_code: int | None = None,
        code: str | None = None,
        retryable: bool | None = None,
    ):
        super().__init__(message)
        self.status_code = status_code
        self.code = code
        self.retryable = retryable


@dataclass(frozen=True)
class AuthInteraction:
    """Provider-neutral callbacks used by interactive authentication flows."""

    select: Callable[[str, list[str]], str | None]
    prompt: Callable[[str], str | None]
    notify: Callable[[str], None]
    cancelled: Callable[[], bool] = lambda: False


@dataclass(frozen=True)
class CompletionRequest:
    """One model request in ene's canonical typed message format.

    Messages are :class:`~ene.messages.Message` objects; each provider
    serializes them to its wire format right before sending.
    """

    model: str
    messages: list[Message]
    tools: list[dict[str, Any]] = field(default_factory=list)
    stream: bool = True
    max_output_tokens: int | None = None
    reasoning_effort: ReasoningEffort | None = None
    # Explicit effort levels (from API discovery or user config); when present,
    # valid levels are sent verbatim rather than remapped through static rules.
    supported_reasoning_efforts: tuple[str, ...] | None = None
    session_id: str | None = None
    timeout: float | None = None
    # Optional JSON Schema for a provider-enforced structured response.
    response_schema: dict[str, Any] | None = None


@dataclass(frozen=True)
class ModelCapabilities:
    """Serving metadata optionally advertised by a provider's model catalog."""

    context_length: int | None = None
    # None when the API did not advertise effort metadata; () when it
    # explicitly advertised no reasoning effort levels.
    reasoning_efforts: tuple[str, ...] | None = None
    default_reasoning_effort: str | None = None


def _entry_field(entry: Any, name: str) -> Any:
    if isinstance(entry, dict):
        return entry.get(name)
    value = getattr(entry, name, None)
    if value is not None:
        return value
    extra = getattr(entry, "model_extra", None)
    if isinstance(extra, dict):
        return extra.get(name)
    return None


def entry_model_id(entry: Any) -> str | None:
    """Return the model identifier (``id`` or ``slug``) from a catalog entry."""
    for key in ("id", "slug"):
        value = _entry_field(entry, key)
        if isinstance(value, str) and value:
            return value
    return None


def extract_model_capabilities(entry: Any) -> ModelCapabilities | None:
    """Parse context window and reasoning-effort metadata from a catalog entry."""
    context_length: int | None = None
    for key in ("max_model_len", "context_window"):
        limit = _entry_field(entry, key)
        if type(limit) is int and limit > 0:
            context_length = limit
            break

    reasoning_efforts: tuple[str, ...] | None = None
    for key in (
        "supported_reasoning_levels",
        "supported_reasoning_efforts",
        "reasoning_efforts",
    ):
        raw = _entry_field(entry, key)
        if isinstance(raw, list):
            reasoning_efforts = normalize_reasoning_efforts(raw)
            break

    default_effort: str | None = None
    for key in ("default_reasoning_level", "default_reasoning_effort"):
        raw = _entry_field(entry, key)
        if isinstance(raw, str) and raw.strip():
            default_effort = raw.strip().lower()
            break

    if (
        context_length is None
        and reasoning_efforts is None
        and default_effort is None
    ):
        return None
    return ModelCapabilities(
        context_length=context_length,
        reasoning_efforts=reasoning_efforts,
        default_reasoning_effort=default_effort,
    )


@dataclass(frozen=True)
class ProviderUsage:
    """Token usage normalized across provider APIs."""

    prompt_tokens: int
    completion_tokens: int
    total_tokens: int
    cached_prompt_tokens: int = 0
    reasoning_tokens: int = 0


@dataclass(frozen=True)
class CompletionResult:
    """A completed assistant turn in ene's canonical typed message format."""

    message: Message
    usage: ProviderUsage | None
    finish_reason: str | None


class CompletionStream(ABC):
    """An opened provider stream that can be consumed exactly once."""

    @abstractmethod
    def consume(
        self,
        *,
        on_content: Callable[[str], None] | None = None,
        on_thinking: Callable[[str], None] | None = None,
        should_stop: Callable[[], bool] | None = None,
        on_first_token: Callable[[], None] | None = None,
        on_output: Callable[[int], None] | None = None,
    ) -> CompletionResult:
        """Fold the stream into a result. *on_first_token* fires once, when
        the first generated output (text, reasoning, or tool call) arrives.
        *on_output* receives the character count of each generated delta."""

    @abstractmethod
    def close(self) -> None:
        pass


class LLMProvider(ABC):
    """Transport adapter from ene requests to one provider API."""

    id: str

    @abstractmethod
    def complete(self, request: CompletionRequest) -> CompletionResult:
        """Execute a non-streaming request."""

    @abstractmethod
    def open_stream(self, request: CompletionRequest) -> CompletionStream:
        """Open a streaming request without consuming its response body."""

    @abstractmethod
    def cancel(self) -> None:
        """Cancel the provider's active request, if any."""

    def login(self, interaction: AuthInteraction) -> None:
        raise ProviderError(f"Provider '{self.id}' does not support interactive login")

    def logout(self) -> None:
        raise ProviderError(f"Provider '{self.id}' does not store login credentials")

    def context_length(self, model: str) -> int | None:
        """Return the serving context limit, when the API advertises one."""
        return None

    def model_capabilities(self, model: str) -> ModelCapabilities | None:
        """Return serving metadata when the provider API advertises it."""
        limit = self.context_length(model)
        return ModelCapabilities(context_length=limit) if limit is not None else None

    def auth_status(self) -> str:
        return "configured"

    def close(self) -> None:
        self.cancel()
