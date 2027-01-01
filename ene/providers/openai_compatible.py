"""OpenAI-compatible Chat Completions provider."""

from __future__ import annotations

import re
import threading
from typing import Any, Callable

from ene.models import reasoning_kwargs
from ene.utils.io import sanitize_unicode
from ene.utils.streaming import consume_stream, message_from_sdk

from .registry import ProviderSettings
from .types import (
    CompletionRequest,
    CompletionResult,
    CompletionStream,
    LLMProvider,
    ModelCapabilities,
    ProviderUsage,
    entry_model_id,
    extract_model_capabilities,
)


_MAX_TOKENS_KEYS = ("max_tokens", "max_completion_tokens")
_MODERN_OPENAI_MODEL_RE = re.compile(
    r"^(?:o[134](?:$|[-.])|gpt-(?:[5-9]|[1-9]\d+)(?:$|[-.]))"
)
_UNSUPPORTED_PARAM_MARKERS = (
    "unsupported",
    "not supported",
    "unrecognized",
    "unknown",
    "not permitted",
    "not allowed",
    "extra_forbidden",
    "unexpected",
)


def _preferred_max_tokens_key(model: str) -> str:
    """Pick the Chat Completions output-limit field for *model*.

    OpenAI's o-series and GPT-5+ models reject the legacy ``max_tokens``
    field, while many compatible gateways still expect it.
    """
    name = re.split(r"[:/]", model)[-1].lower()
    if _MODERN_OPENAI_MODEL_RE.match(name):
        return "max_completion_tokens"
    return "max_tokens"


def _has_token_name(text: str, name: str) -> bool:
    return re.search(rf"(?<![a-z0-9_]){re.escape(name)}(?![a-z0-9_])", text) is not None


def _alternate_max_tokens_key(exc: Exception, current: str) -> str | None:
    """Return the other output-limit field when *exc* rejects *current*."""
    if current not in _MAX_TOKENS_KEYS:
        return None
    status = getattr(exc, "status_code", None)
    if status is not None and status not in (400, 422):
        return None
    alternate = (
        "max_completion_tokens"
        if current == "max_tokens"
        else "max_tokens"
    )
    parts = [str(exc)]
    for attr in ("param", "code", "body"):
        value = getattr(exc, attr, None)
        if value:
            parts.append(str(value))
    text = " ".join(parts).lower()
    if not _has_token_name(text, current):
        return None
    if (
        _has_token_name(text, alternate)
        or any(marker in text for marker in _UNSUPPORTED_PARAM_MARKERS)
    ):
        return alternate
    return None


def _detail_tokens(details: Any, name: str) -> int:
    if details is None:
        return 0
    return int(getattr(details, name, 0) or 0)


def normalize_usage(usage: Any) -> ProviderUsage | None:
    """Normalize an OpenAI SDK usage object."""
    if usage is None:
        return None
    prompt = int(usage.prompt_tokens or 0)
    completion = int(usage.completion_tokens or 0)
    return ProviderUsage(
        prompt_tokens=prompt,
        completion_tokens=completion,
        total_tokens=int(usage.total_tokens or prompt + completion),
        cached_prompt_tokens=_detail_tokens(
            getattr(usage, "prompt_tokens_details", None), "cached_tokens"
        ),
        reasoning_tokens=_detail_tokens(
            getattr(usage, "completion_tokens_details", None), "reasoning_tokens"
        ),
    )


class _OpenAICompletionStream(CompletionStream):
    def __init__(self, raw_stream: Any, release: Callable[[], None]):
        self._raw_stream = raw_stream
        self._release = release
        self._closed = False

    def consume(
        self, *, on_content=None, on_thinking=None, should_stop=None, on_first_token=None,
        on_output=None,
    ) -> CompletionResult:
        message, usage, finish_reason = consume_stream(
            self._raw_stream,
            on_content=on_content,
            on_thinking=on_thinking,
            should_stop=should_stop,
            on_first_token=on_first_token,
            on_output=on_output,
        )
        return CompletionResult(message, normalize_usage(usage), finish_reason)

    def close(self) -> None:
        if self._closed:
            return
        self._closed = True
        try:
            self._raw_stream.close()
        finally:
            self._release()


class OpenAICompatibleProvider(LLMProvider):
    """Adapter for servers implementing OpenAI Chat Completions."""

    id = "openai"

    def __init__(self, settings: ProviderSettings):
        self._api_key = settings.api_key
        self._base_url = settings.base_url
        self._reasoning_style = settings.reasoning_style
        self._reasoning_efforts = settings.reasoning_efforts
        self._active_client: Any = None
        # One long-lived client per provider keeps its HTTP connection pool, so
        # each round skips a new TCP and TLS handshake. Only cancel() closes it.
        self._client: Any = None
        self._client_lock = threading.Lock()
        # Learned per-model wire field after an endpoint rejects the default.
        self._max_tokens_keys: dict[str, str] = {}

    def _new_client(self):
        from openai import OpenAI

        return OpenAI(
            # OpenAI SDK v3 rejects an empty api_key even for local
            # unauthenticated OpenAI-compatible servers.
            api_key=self._api_key or "EMPTY",
            base_url=self._base_url or None,
            max_retries=0,
        )

    def _acquire(self) -> Any:
        with self._client_lock:
            if self._active_client is not None:
                raise RuntimeError("Provider already has an active request")
            if self._client is None:
                self._client = self._new_client()
            self._active_client = self._client
            return self._client

    def _release(self, client: Any) -> None:
        # The client stays open for reuse. cancel() already closed and
        # discarded it if the request was interrupted.
        with self._client_lock:
            if self._active_client is client:
                self._active_client = None

    def _discover_capabilities(self, model: str) -> ModelCapabilities | None:
        from openai import OpenAIError

        client = self._acquire()
        try:
            # /models is optional on compatible gateways. A failed or
            # non-standard discovery response must not prevent an otherwise
            # supported completion request.
            try:
                models = getattr(client.models.list(timeout=5), "data", None)
            except (OpenAIError, ValueError, AttributeError, TypeError):
                return None
            if not isinstance(models, list):
                return None
            for entry in models:
                if entry_model_id(entry) == model:
                    return extract_model_capabilities(entry)
            return None
        finally:
            self._release(client)

    def context_length(self, model: str) -> int | None:
        caps = self._discover_capabilities(model)
        return caps.context_length if caps is not None else None

    def model_capabilities(self, model: str) -> ModelCapabilities | None:
        if type(self).context_length is not _BASE_CONTEXT_LENGTH:
            limit = self.context_length(model)
            return ModelCapabilities(context_length=limit) if limit is not None else None
        return self._discover_capabilities(model)

    def _max_tokens_key(self, model: str) -> str:
        return self._max_tokens_keys.get(model) or _preferred_max_tokens_key(model)

    def _kwargs(self, request: CompletionRequest) -> dict[str, Any]:
        # Serialize at the wire boundary: Messages become OpenAI wire dicts,
        # minus the keys this API does not accept.
        messages = [
            {
                key: value
                for key, value in message.to_wire().items()
                if key not in {"provider_state", "display_content", "origin", "created_at", "model"}
            }
            for message in request.messages
        ]
        kwargs: dict[str, Any] = {
            "model": request.model,
            "messages": sanitize_unicode(messages),
            "stream": request.stream,
        }
        if request.max_output_tokens is not None:
            kwargs[self._max_tokens_key(request.model)] = request.max_output_tokens
        if request.stream:
            kwargs["stream_options"] = {"include_usage": True}
        if request.tools:
            kwargs["tools"] = request.tools
        if request.response_schema is not None:
            kwargs["response_format"] = {
                "type": "json_schema",
                "json_schema": {
                    "name": "batch_item",
                    "strict": True,
                    "schema": request.response_schema,
                },
            }
        if request.reasoning_effort is not None:
            supported = (
                request.supported_reasoning_efforts
                if request.supported_reasoning_efforts is not None
                else self._reasoning_efforts
            )
            kwargs.update(
                reasoning_kwargs(
                    self._reasoning_style,
                    request.reasoning_effort,
                    supported_efforts=supported,
                )
            )
        if request.timeout is not None:
            kwargs["timeout"] = request.timeout
        return kwargs

    def _create_chat(self, client: Any, request: CompletionRequest) -> Any:
        kwargs = self._kwargs(request)
        try:
            return client.chat.completions.create(**kwargs)
        except Exception as exc:
            current = self._max_tokens_key(request.model)
            alternate = (
                _alternate_max_tokens_key(exc, current)
                if current in kwargs else None
            )
            if alternate is None:
                raise
            self._max_tokens_keys[request.model] = alternate
            retry_kwargs = dict(kwargs)
            retry_kwargs[alternate] = retry_kwargs.pop(current)
            return client.chat.completions.create(**retry_kwargs)

    def complete(self, request: CompletionRequest) -> CompletionResult:
        if request.stream:
            raise ValueError("complete() requires stream=False")
        client = self._acquire()
        try:
            response = self._create_chat(client, request)
            choice = response.choices[0]
            return CompletionResult(
                message=message_from_sdk(choice.message),
                usage=normalize_usage(response.usage),
                finish_reason=choice.finish_reason,
            )
        finally:
            self._release(client)

    def open_stream(self, request: CompletionRequest) -> CompletionStream:
        if not request.stream:
            raise ValueError("open_stream() requires stream=True")
        client = self._acquire()
        try:
            raw_stream = self._create_chat(client, request)
        except BaseException:
            self._release(client)
            raise
        return _OpenAICompletionStream(raw_stream, lambda: self._release(client))

    def cancel(self) -> None:
        # Closing the client is what interrupts a blocked request; the next
        # request then builds a fresh one.
        with self._client_lock:
            client = self._active_client
            self._active_client = None
            if client is not None and client is self._client:
                self._client = None
        if client is not None:
            client.close()

    def close(self) -> None:
        with self._client_lock:
            active = self._active_client
            pooled = self._client
            self._active_client = None
            self._client = None
        if active is not None:
            active.close()
        if pooled is not None and pooled is not active:
            pooled.close()

    def auth_status(self) -> str:
        return "API key configured" if self._api_key else "API key missing"


_BASE_CONTEXT_LENGTH = OpenAICompatibleProvider.context_length
