"""OpenAI-compatible Responses API provider using API-key authentication."""

from __future__ import annotations

from typing import Any

from ene.utils.io import sanitize_unicode

from .openai_compatible import OpenAICompatibleProvider
from .responses import ResponsesCompletionStream, build_responses_body, response_result
from .types import CompletionRequest, CompletionResult, CompletionStream


def _rebuild_model(obj: Any) -> None:
    """Force-rebuild lazy Pydantic v2 serializers on *obj* and nested models."""
    rebuild = getattr(type(obj), "model_rebuild", None)
    if callable(rebuild):
        rebuild(force=True)
    for value in getattr(obj, "__dict__", {}).values():
        if callable(getattr(type(value), "model_rebuild", None)):
            _rebuild_model(value)
        elif isinstance(value, list):
            for item in value:
                if callable(getattr(type(item), "model_rebuild", None)):
                    _rebuild_model(item)


def _dump_sdk_model(model: Any) -> dict[str, Any]:
    """Serialize an OpenAI SDK Pydantic model, rebuilding lazy schemas if needed."""
    try:
        return model.model_dump(by_alias=True, exclude_unset=True, warnings=False)
    except TypeError:
        _rebuild_model(model)
        return model.model_dump(by_alias=True, exclude_unset=True, warnings=False)


class OpenAIResponsesProvider(OpenAICompatibleProvider):
    """Reuse API-key client lifecycle while speaking the Responses protocol."""

    id = "openai"
    _state_key = "openai-responses"

    def _kwargs(self, request: CompletionRequest) -> dict[str, Any]:
        kwargs = build_responses_body(
            request,
            state_key=self._state_key,
            reasoning_style=self._reasoning_style,
            reasoning_efforts=self._reasoning_efforts,
        )
        # Older SDKs support Responses but predate this optional wire field.
        cache_key = kwargs.pop("prompt_cache_key", None)
        if cache_key is not None:
            kwargs["extra_body"] = {"prompt_cache_key": cache_key}
        if request.timeout is not None:
            kwargs["timeout"] = request.timeout
        return sanitize_unicode(kwargs)

    def complete(self, request: CompletionRequest) -> CompletionResult:
        if request.stream:
            raise ValueError("complete() requires stream=False")
        client = self._acquire()
        try:
            response = client.responses.create(**self._kwargs(request))
            # Replay API field names without introducing SDK-only defaults.
            return response_result(
                _dump_sdk_model(response),
                request.model, self._state_key,
            )
        finally:
            self._release(client)

    def open_stream(self, request: CompletionRequest) -> CompletionStream:
        if not request.stream:
            raise ValueError("open_stream() requires stream=True")
        client = self._acquire()
        try:
            raw_stream = client.responses.create(**self._kwargs(request))
        except BaseException:
            self._release(client)
            raise
        return ResponsesCompletionStream(
            (_dump_sdk_model(event) for event in raw_stream),
            request.model, raw_stream.close, lambda: self._release(client),
            state_key=self._state_key,
        )
