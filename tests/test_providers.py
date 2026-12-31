"""Tests for provider-neutral completion adapters."""

from types import SimpleNamespace as NS

import pytest

from ene.messages import Message
from ene.models import reasoning_kwargs, resolve_model_profile
from ene.providers import (
    CompletionRequest,
    OpenAICompatibleProvider,
    ProviderSettings,
    create_provider,
    provider_names,
)


def _message(content="done"):
    return NS(role="assistant", content=content, tool_calls=None, model_extra={})


def _usage():
    return NS(
        prompt_tokens=10,
        completion_tokens=4,
        total_tokens=14,
        prompt_tokens_details=NS(cached_tokens=3),
        completion_tokens_details=NS(reasoning_tokens=2),
    )


class _Client:
    def __init__(self, response):
        self.response = response
        self.kwargs = None
        self.close_calls = 0
        self.chat = NS(completions=NS(create=self.create))

    def create(self, **kwargs):
        self.kwargs = kwargs
        return self.response

    def close(self):
        self.close_calls += 1


def test_reasoning_effort_maps_provider_specific_max_levels():
    gpt5 = resolve_model_profile("gpt-5")
    claude = resolve_model_profile("claude")
    assert reasoning_kwargs(gpt5.reasoning, "max", supported_efforts=gpt5.reasoning_efforts) == {"reasoning_effort": "xhigh"}
    assert reasoning_kwargs(claude.reasoning, "max", supported_efforts=claude.reasoning_efforts) == {
        "extra_body": {"thinking": {"type": "adaptive"}, "output_config": {"effort": "max"}},
    }
    assert reasoning_kwargs(claude.reasoning, "xhigh", supported_efforts=claude.reasoning_efforts) == {
        "extra_body": {"thinking": {"type": "adaptive"}, "output_config": {"effort": "max"}},
    }


def test_reasoning_effort_gemini_uses_standard_effort_with_thoughts():
    profile = resolve_model_profile("gemini-3")
    thoughts = {"google": {"thinking_config": {"include_thoughts": True}}}
    for effort, mapped in {
        "none": "minimal",
        "minimal": "minimal",
        "medium": "medium",
        "high": "high",
        "xhigh": "high",
        "max": "high",
    }.items():
        assert reasoning_kwargs(profile.reasoning, effort, supported_efforts=profile.reasoning_efforts) == {
            "reasoning_effort": mapped,
            "extra_body": thoughts,
        }


def test_reasoning_effort_preserves_openai_and_deepseek_mappings():
    # Legacy DeepSeek/GLM models honor only high and max; non-none never drops to none.
    gpt5 = resolve_model_profile("gpt-5")
    ds = resolve_model_profile("deepseek-chat")
    glm = resolve_model_profile("glm-4.6")
    assert reasoning_kwargs(gpt5.reasoning, "none", supported_efforts=gpt5.reasoning_efforts) == {"reasoning_effort": "none"}
    assert reasoning_kwargs(gpt5.reasoning, "high", supported_efforts=gpt5.reasoning_efforts) == {"reasoning_effort": "high"}
    assert reasoning_kwargs(gpt5.reasoning, "max", supported_efforts=gpt5.reasoning_efforts) == {"reasoning_effort": "xhigh"}
    assert reasoning_kwargs(ds.reasoning, "none", supported_efforts=ds.reasoning_efforts) == {
        "extra_body": {"thinking": {"type": "disabled"}},
    }
    for effort in ("minimal", "low", "medium", "high"):
        assert reasoning_kwargs(ds.reasoning, effort, supported_efforts=ds.reasoning_efforts) == {
            "reasoning_effort": "high",
            "extra_body": {"thinking": {"type": "enabled"}},
        }
    assert reasoning_kwargs(ds.reasoning, "max", supported_efforts=ds.reasoning_efforts) == {
        "reasoning_effort": "max",
        "extra_body": {"thinking": {"type": "enabled"}},
    }
    assert reasoning_kwargs(glm.reasoning, "low", supported_efforts=glm.reasoning_efforts) == {
        "reasoning_effort": "high",
        "extra_body": {"thinking": {"type": "enabled"}},
    }


def test_reasoning_effort_three_tier_thinking_models():
    # deepseek-v4 and glm-5.3 share the three-tier (none/low/high/max) profile.
    for model in ("deepseek-v4-flash", "glm-5.3"):
        profile = resolve_model_profile(model)
        assert reasoning_kwargs(profile.reasoning, "none", supported_efforts=profile.reasoning_efforts) == {
            "extra_body": {"thinking": {"type": "disabled"}},
        }
        for effort, mapped in {
            "minimal": "low",
            "low": "low",
            "medium": "high",
            "high": "high",
            "xhigh": "max",
            "max": "max",
        }.items():
            assert reasoning_kwargs(profile.reasoning, effort, supported_efforts=profile.reasoning_efforts) == {
                "reasoning_effort": mapped,
                "extra_body": {"thinking": {"type": "enabled"}},
            }


def test_catalog_resolves_versioned_reasoning_styles():
    assert resolve_model_profile("deepseek-v4-flash").reasoning_efforts == ("none", "low", "high", "max")
    assert resolve_model_profile("deepseek-v4-pro").reasoning_efforts == ("none", "low", "high", "max")
    assert resolve_model_profile("deepseek-v4-flash-vision-exp").reasoning == "thinking"
    assert resolve_model_profile("deepseek-v4-flash-vision-exp").supports_image_input is True
    assert resolve_model_profile("deepseek-chat").reasoning_efforts == ("none", "high", "max")
    assert resolve_model_profile("glm-5.3").reasoning_efforts == ("none", "low", "high", "max")
    assert resolve_model_profile("glm-5.2").reasoning_efforts == ("none", "high", "max")
    assert resolve_model_profile("glm-4.6").reasoning == "thinking"


def test_reasoning_effort_qwen38_uses_chat_template_kwargs():
    profile = resolve_model_profile("qwen3.8")
    assert reasoning_kwargs(profile.reasoning, "none", supported_efforts=profile.reasoning_efforts) == {
        "extra_body": {"chat_template_kwargs": {"enable_thinking": False}},
    }
    for effort, mapped in {
        "minimal": "low",
        "low": "low",
        "medium": "medium",
        "high": "xhigh",
        "xhigh": "xhigh",
        "max": "xhigh",
    }.items():
        assert reasoning_kwargs(profile.reasoning, effort, supported_efforts=profile.reasoning_efforts) == {
            "extra_body": {"chat_template_kwargs": {"reasoning_effort": mapped}},
        }


def test_catalog_resolves_qwen38():
    profile = resolve_model_profile("Qwen/Qwen3.8-27B-FP8")
    assert profile.reasoning == "qwen"
    assert profile.reasoning_efforts == ("none", "low", "medium", "xhigh")
    assert profile.context_length == 262_144
    assert profile.supports_image_input is True
    assert resolve_model_profile("qwen3.8-2.4t-a95b").reasoning == "qwen"
    assert resolve_model_profile("qwen3.8-2.4t-a95b").supports_image_input is False


@pytest.mark.parametrize("size", ["2B", "4B", "8B", "30B-A3B", "32B", "235B-A22B"])
@pytest.mark.parametrize("edition", ["Instruct", "Thinking"])
def test_catalog_resolves_qwen3_vl(size, edition):
    profile = resolve_model_profile(f"Qwen/Qwen3-VL-{size}-{edition}-FP8")
    assert profile.context_length == 262_144
    assert profile.max_output_tokens == 32_000
    assert profile.supports_image_input is True
    assert profile.reasoning is None


@pytest.mark.parametrize("profile_name", ["qwen3-vl", "qwen3-vl-30b-a3b"])
def test_qwen3_vl_explicit_profile(profile_name):
    profile = resolve_model_profile("custom-vl", profile_name)
    assert profile == resolve_model_profile("qwen3-vl-30b-a3b")
    assert profile.supports_image_input is True


@pytest.mark.parametrize("effort", ["none", "minimal", "low", "medium", "high", "xhigh", "max"])
def test_qwen3_vl_request_does_not_send_reasoning_controls(effort):
    profile = resolve_model_profile("Qwen/Qwen3-VL-30B-A3B-Thinking")
    provider = OpenAICompatibleProvider(ProviderSettings(reasoning_style=profile.reasoning))
    wire = provider._kwargs(CompletionRequest(
        model="Qwen/Qwen3-VL-30B-A3B-Thinking",
        messages=[Message.user("hello")],
        reasoning_effort=effort,
        max_output_tokens=profile.max_output_tokens,
    ))
    assert wire["max_tokens"] == 32_000
    assert "reasoning_effort" not in wire
    assert "extra_body" not in wire


def test_openai_provider_uses_only_native_effort_for_anthropic(monkeypatch):
    response = NS(
        choices=[NS(message=_message(), finish_reason="stop")],
        usage=_usage(),
    )
    client = _Client(response)
    provider = OpenAICompatibleProvider(
        ProviderSettings(api_key="key", base_url="url", reasoning_style="anthropic")
    )
    monkeypatch.setattr(provider, "_new_client", lambda: client)

    provider.complete(CompletionRequest(
        model="claude-test",
        messages=[Message.user("hello")],
        stream=False,
        reasoning_effort="high",
    ))

    assert "reasoning_effort" not in client.kwargs
    assert client.kwargs["extra_body"] == {
        "thinking": {"type": "adaptive"},
        "output_config": {"effort": "high"},
    }


def test_registry_defaults_to_openai_adapter():
    assert set(provider_names()) >= {"openai", "openai-codex"}
    provider = create_provider("openai", ProviderSettings(api_key="key", base_url="url"))
    assert isinstance(provider, OpenAICompatibleProvider)


def test_registry_rejects_unknown_provider():
    with pytest.raises(ValueError, match="Unknown provider 'missing'"):
        create_provider("missing", ProviderSettings())


def test_openai_provider_builds_chat_request_and_normalizes_usage(monkeypatch):
    response = NS(
        choices=[NS(message=_message(), finish_reason="stop")],
        usage=_usage(),
    )
    client = _Client(response)
    provider = OpenAICompatibleProvider(
        ProviderSettings(api_key="key", base_url="url", reasoning_style="openai")
    )
    monkeypatch.setattr(provider, "_new_client", lambda: client)

    request = CompletionRequest(
        model="gpt-test",
        messages=[Message.from_wire({
            "role": "user",
            "content": "hello",
            "provider_state": {"openai-codex": {"output": []}},
        })],
        tools=[{"type": "function", "function": {"name": "read_file"}}],
        stream=False,
        max_output_tokens=1234,
        reasoning_effort="high",
        timeout=60,
    )
    result = provider.complete(request)

    assert client.kwargs == {
        "model": "gpt-test",
        "messages": [{"role": "user", "content": "hello"}],
        "stream": False,
        "max_tokens": 1234,
        "tools": request.tools,
        "reasoning_effort": "high",
        "timeout": 60,
    }
    assert result.message == Message.from_wire({"role": "assistant", "content": "done"})
    assert result.usage.prompt_tokens == 10
    assert result.usage.cached_prompt_tokens == 3
    assert result.usage.reasoning_tokens == 2
    assert result.finish_reason == "stop"
    # Kept open for connection reuse; only cancel() closes the client.
    assert client.close_calls == 0
    assert provider._active_client is None


@pytest.mark.parametrize("model", [
    "gpt-5", "gpt-5.4", "gpt-6-astra", "gpt-10", "openai/GPT-6.2-SOL",
    "openai:gpt-5-mini", "o1", "o3-mini", "azure/openai/o4-mini",
])
def test_modern_openai_models_send_max_completion_tokens(model):
    provider = OpenAICompatibleProvider(ProviderSettings(api_key="key", base_url="url"))
    wire = provider._kwargs(CompletionRequest(
        model=model,
        messages=[Message.user("hello")],
        stream=False,
        max_output_tokens=1234,
    ))
    assert wire["max_completion_tokens"] == 1234
    assert "max_tokens" not in wire


class _UnsupportedParamError(Exception):
    status_code = 400


def test_openai_provider_retries_rejected_max_tokens_and_remembers(monkeypatch):
    message = (
        "Error code: 400 - {'error': {'message': \"Unsupported parameter: "
        "'max_tokens' is not supported with this model. Use "
        "'max_completion_tokens' instead.\", 'param': 'max_tokens', "
        "'code': 'unsupported_parameter'}}"
    )
    response = NS(
        choices=[NS(message=_message(), finish_reason="stop")],
        usage=_usage(),
    )

    class Client:
        def __init__(self):
            self.calls = []
            self.chat = NS(completions=NS(create=self.create))

        def create(self, **kwargs):
            self.calls.append(kwargs)
            if "max_tokens" in kwargs:
                raise _UnsupportedParamError(message)
            return response

    client = Client()
    provider = OpenAICompatibleProvider(ProviderSettings(api_key="key", base_url="url"))
    monkeypatch.setattr(provider, "_new_client", lambda: client)
    request = CompletionRequest(
        model="deployment-name",
        messages=[Message.user("hello")],
        stream=False,
        max_output_tokens=1234,
    )

    assert provider.complete(request).message.text == "done"
    assert client.calls[0]["max_tokens"] == 1234
    assert "max_completion_tokens" not in client.calls[0]
    assert client.calls[1]["max_completion_tokens"] == 1234
    assert "max_tokens" not in client.calls[1]

    assert provider.complete(request).message.text == "done"
    assert len(client.calls) == 3
    assert client.calls[2]["max_completion_tokens"] == 1234
    assert "max_tokens" not in client.calls[2]


def test_openai_provider_open_stream_retries_bad_request_and_remembers(monkeypatch):
    import httpx
    import openai

    body = {
        "error": {
            "message": (
                "Unsupported parameter: 'max_tokens' is not supported with "
                "this model. Use 'max_completion_tokens' instead."
            ),
            "type": "invalid_request_error",
            "param": "max_tokens",
            "code": "unsupported_parameter",
        }
    }
    req = httpx.Request("POST", "https://api.openai.com/v1/chat/completions")
    resp = httpx.Response(400, request=req, json=body)
    err = openai.BadRequestError(
        message=f"Error code: 400 - {body}",
        response=resp,
        body=body,
    )

    class RawStream(list):
        def close(self):
            pass

    chunk = NS(
        choices=[NS(
            finish_reason="stop",
            delta=NS(
                role="assistant",
                content="ok",
                reasoning=None,
                reasoning_content=None,
                tool_calls=None,
                model_extra={},
            ),
        )],
        usage=_usage(),
    )

    class Client:
        def __init__(self):
            self.calls = []
            self.chat = NS(completions=NS(create=self.create))

        def create(self, **kwargs):
            self.calls.append(kwargs)
            if "max_tokens" in kwargs:
                raise err
            return RawStream([chunk])

    client = Client()
    provider = OpenAICompatibleProvider(ProviderSettings(api_key="key", base_url="url"))
    monkeypatch.setattr(provider, "_new_client", lambda: client)
    request = CompletionRequest(
        model="deployment-name",
        messages=[Message.user("hello")],
        stream=True,
        max_output_tokens=1234,
    )

    stream = provider.open_stream(request)
    try:
        assert stream.consume().message.text == "ok"
    finally:
        stream.close()

    assert provider._active_client is None
    assert client.calls[0]["max_tokens"] == 1234
    assert "max_completion_tokens" not in client.calls[0]
    assert client.calls[1]["max_completion_tokens"] == 1234
    assert "max_tokens" not in client.calls[1]

    stream2 = provider.open_stream(request)
    try:
        assert stream2.consume().message.text == "ok"
    finally:
        stream2.close()
    assert len(client.calls) == 3
    assert client.calls[2]["max_completion_tokens"] == 1234
    assert "max_tokens" not in client.calls[2]


def test_openai_provider_does_not_swap_max_tokens_on_range_or_server_errors(monkeypatch):
    class _ServerError(Exception):
        status_code = 500

    for error in (
        _UnsupportedParamError(
            "Error code: 400 - {'error': {'message': 'max_tokens is too large: "
            "128000. This model supports at most 16384 completion tokens.', "
            "'type': 'invalid_request_error', 'param': 'max_tokens'}}"
        ),
        _ServerError("HTTP 500: unsupported max_tokens internal proxy failure"),
    ):
        class Client:
            def __init__(self, exc):
                self.exc = exc
                self.calls = []
                self.chat = NS(completions=NS(create=self.create))

            def create(self, **kwargs):
                self.calls.append(kwargs)
                raise self.exc

        client = Client(error)
        provider = OpenAICompatibleProvider(ProviderSettings(api_key="key", base_url="url"))
        monkeypatch.setattr(provider, "_new_client", lambda: client)
        request = CompletionRequest(
            model="deployment-name",
            messages=[Message.user("hello")],
            stream=False,
            max_output_tokens=128000,
        )

        with pytest.raises(type(error)):
            provider.complete(request)
        assert len(client.calls) == 1
        assert provider._max_tokens_keys == {}


def test_openai_provider_falls_back_to_max_tokens_for_legacy_gateway(monkeypatch):
    response = NS(
        choices=[NS(message=_message(), finish_reason="stop")],
        usage=_usage(),
    )

    class Client:
        def __init__(self):
            self.calls = []
            self.chat = NS(completions=NS(create=self.create))

        def create(self, **kwargs):
            self.calls.append(kwargs)
            if "max_completion_tokens" in kwargs:
                raise _UnsupportedParamError(
                    "Unrecognized request argument supplied: max_completion_tokens"
                )
            return response

    client = Client()
    provider = OpenAICompatibleProvider(ProviderSettings(api_key="key", base_url="url"))
    monkeypatch.setattr(provider, "_new_client", lambda: client)
    request = CompletionRequest(
        model="gpt-6-astra",
        messages=[Message.user("hello")],
        stream=False,
        max_output_tokens=1234,
    )

    assert provider.complete(request).message.text == "done"
    assert client.calls[0]["max_completion_tokens"] == 1234
    assert client.calls[1]["max_tokens"] == 1234
    assert "max_completion_tokens" not in client.calls[1]

    assert provider.complete(request).message.text == "done"
    assert client.calls[2]["max_tokens"] == 1234
    assert "max_completion_tokens" not in client.calls[2]


def test_openai_provider_stream_is_closed_and_normalized(monkeypatch):
    chunks = [
        NS(
            choices=[NS(
                finish_reason=None,
                delta=NS(
                    role="assistant",
                    content="hello",
                    reasoning=None,
                    reasoning_content=None,
                    tool_calls=None,
                    model_extra={},
                ),
            )],
            usage=None,
        ),
        NS(choices=[], usage=_usage()),
    ]

    class RawStream(list):
        close_calls = 0

        def close(self):
            self.close_calls += 1

    raw_stream = RawStream(chunks)
    client = _Client(raw_stream)
    provider = OpenAICompatibleProvider(ProviderSettings(api_key="key", base_url="url"))
    monkeypatch.setattr(provider, "_new_client", lambda: client)
    parts = []

    stream = provider.open_stream(CompletionRequest(
        model="gpt-test",
        messages=[],
        stream=True,
    ))
    try:
        result = stream.consume(on_content=parts.append)
    finally:
        stream.close()

    assert client.kwargs["stream"] is True
    assert client.kwargs["stream_options"] == {"include_usage": True}
    assert result.message.text == "hello"
    assert result.usage.total_tokens == 14
    assert parts == ["hello"]
    assert raw_stream.close_calls == 1
    assert client.close_calls == 0
    assert provider._active_client is None
    provider._acquire()
    provider.cancel()
    assert client.close_calls == 1
    assert provider._client is None


@pytest.mark.parametrize("model", [
    "gpt-6-astra", "openai/GPT-6-ASTRA", "gpt-6.1-astra", "gpt-6.2-astra",
    "openai/GPT-6.2-ASTRA", "gpt-6.1-sol", "gpt-6.2-sol", "azure/openai/GPT-6.1-SOL",
])
def test_always_reasoning_openai_model_profile(model):
    profile = resolve_model_profile(model)
    assert profile.context_length == 1_050_000
    assert profile.max_output_tokens == 128_000
    assert profile.supports_image_input is True
    assert profile.reasoning == "openai"
    assert profile.reasoning_efforts == ("low", "medium", "high", "xhigh", "max")
    assert reasoning_kwargs(profile.reasoning, "max", supported_efforts=profile.reasoning_efforts) == {"reasoning_effort": "max"}
    for effort in ("none", "minimal"):
        assert reasoning_kwargs(profile.reasoning, effort, supported_efforts=profile.reasoning_efforts) == {"reasoning_effort": "low"}
    for effort in ("low", "medium", "high", "xhigh", "max"):
        assert reasoning_kwargs(profile.reasoning, effort, supported_efforts=profile.reasoning_efforts) == {"reasoning_effort": effort}


@pytest.mark.parametrize("model", [
    "gpt-6-sol", "azure/openai/GPT-6-SOL", "gpt-6-luna", "openai/GPT-6-LUNA",
    "gpt-6.2-luna", "gpt-6.2",
])
def test_gpt6_sol_and_luna_model_profiles(model):
    from ene.context import compaction_trigger_tokens

    profile = resolve_model_profile(model)
    assert profile.context_length == 1_050_000
    assert profile.max_output_tokens == 128_000
    assert profile.supports_image_input is True
    assert profile.reasoning == "openai"
    assert profile.reasoning_efforts == ("none", "low", "medium", "high", "xhigh", "max")
    for effort in ("none", "low", "medium", "high", "xhigh", "max"):
        assert reasoning_kwargs(profile.reasoning, effort, supported_efforts=profile.reasoning_efforts) == {"reasoning_effort": effort}
    assert reasoning_kwargs(profile.reasoning, "minimal", supported_efforts=profile.reasoning_efforts) == {"reasoning_effort": "low"}
    trigger = compaction_trigger_tokens(profile.context_length, profile.max_output_tokens)
    assert trigger == 630_000
    assert trigger < 922_000
    assert trigger + profile.max_output_tokens < profile.context_length


@pytest.mark.parametrize("model", ["claude-opus-5-5", "anthropic/CLAUDE-OPUS-5-5"])
def test_opus55_model_profile(model):
    profile = resolve_model_profile(model)
    assert profile == resolve_model_profile("deployment", "claude-opus-5-5")
    assert profile.context_length == 1_000_000
    assert profile.max_output_tokens == 128_000
    assert profile.supports_image_input is True
    assert profile.reasoning == "anthropic"
    assert profile.reasoning_efforts == ("low", "medium", "high", "max")
    for effort, expected in [
        ("none", "low"), ("minimal", "low"), ("low", "low"),
        ("medium", "medium"), ("high", "high"), ("xhigh", "max"), ("max", "max"),
    ]:
        assert reasoning_kwargs(profile.reasoning, effort, supported_efforts=profile.reasoning_efforts) == {
            "extra_body": {"thinking": {"type": "adaptive"}, "output_config": {"effort": expected}},
        }


def test_unknown_model_profile_defaults():
    profile = resolve_model_profile("custom-deployment")
    assert profile.context_length == 1_000_000
    assert profile.max_output_tokens == 32_000
    assert profile.reasoning is None
    assert profile.supports_image_input is False


def test_inbox_messages_reach_chat_providers_as_plain_user_messages():
    from ene.providers.openai_compatible import OpenAICompatibleProvider
    from ene.providers.registry import ProviderSettings
    from ene.providers.types import CompletionRequest

    message = Message.inbox("<event>done</event>", display_content="[process:1] done")
    assert message.is_inbox and not message.is_user_input
    assert Message.from_wire(message.to_wire()) == message

    request = CompletionRequest(model="m", messages=[message])
    wire = OpenAICompatibleProvider(ProviderSettings())._kwargs(request)["messages"]
    assert wire == [{"role": "user", "content": "<event>done</event>"}]


def test_message_timestamp_round_trips_on_disk_but_never_reaches_the_api():
    message = Message.user("hi", created_at=1_700_000_000.5)
    wire = message.to_wire()
    assert wire["created_at"] == 1_700_000_000.5
    restored = Message.from_wire(wire)
    assert restored.created_at == 1_700_000_000.5
    assert "created_at" not in restored.extra
    # Display metadata does not affect message identity.
    assert restored == Message.user("hi")
    # Sessions saved before timestamps existed load without one.
    assert Message.from_wire({"role": "user", "content": "hi"}).created_at is None

    provider = OpenAICompatibleProvider(ProviderSettings(api_key="key", base_url="url"))
    body = provider._kwargs(CompletionRequest(model="m", messages=[message], stream=False))
    assert body["messages"] == [{"role": "user", "content": "hi"}]


def test_supported_efforts_pass_native_and_custom_levels_verbatim():
    assert resolve_model_profile("gpt-6-astra").reasoning_efforts == ("low", "medium", "high", "xhigh", "max")
    assert resolve_model_profile("claude").reasoning_efforts == ("none", "low", "medium", "high", "max")
    assert resolve_model_profile("qwen3.8").reasoning_efforts == ("none", "low", "medium", "xhigh")
    assert resolve_model_profile("kimi-k3").reasoning_efforts == ("max",)
    assert resolve_model_profile("custom").reasoning_efforts == ()

    # API-discovered or user-configured efforts bypass static remapping.
    assert reasoning_kwargs(
        "openai", "ultra", supported_efforts=("low", "medium", "high", "max", "ultra")
    ) == {"reasoning_effort": "ultra"}
    assert reasoning_kwargs(
        None, "high", supported_efforts=("low", "high")
    ) == {"reasoning_effort": "high"}
    assert reasoning_kwargs(
        "openai", "none", supported_efforts=("low", "medium", "high")
    ) == {"reasoning_effort": "low"}
    assert reasoning_kwargs("openai", "high", supported_efforts=()) == {}


def test_openai_provider_allows_empty_api_key_and_base_url(monkeypatch):
    for var in ("OPENAI_API_KEY", "OPENAI_ADMIN_KEY", "OPENAI_BASE_URL"):
        monkeypatch.delenv(var, raising=False)

    provider = OpenAICompatibleProvider(
        ProviderSettings(api_key="", base_url="http://localhost:8000/v1")
    )
    assert provider.auth_status() == "API key missing"
    client = provider._new_client()
    try:
        assert client.api_key == "EMPTY"
        assert str(client.base_url).rstrip("/") == "http://localhost:8000/v1"
    finally:
        client.close()

    default_url_provider = OpenAICompatibleProvider(
        ProviderSettings(api_key="", base_url="")
    )
    default_client = default_url_provider._new_client()
    try:
        assert default_client.api_key == "EMPTY"
        assert str(default_client.base_url).startswith("https://")
    finally:
        default_client.close()
