"""Serving-limit discovery without a live model endpoint."""

from concurrent.futures import ThreadPoolExecutor
import httpx
import pytest
from openai import OpenAI
from openai.types.chat import ChatCompletionChunk

import ene.config as config
from ene.backend import LLMAgent
from ene.messages import Message
from ene.providers import CompletionResult, OpenAICompatibleProvider, ProviderSettings, ProviderUsage
from ene.providers.openai_compatible import _OpenAICompletionStream
from ene.utils.io import EventHub
from ene.ui import AgentConsole


@pytest.mark.parametrize("api", ["chat_completions", "responses"])
@pytest.mark.parametrize("limit", [32768, None, "32768", True, 0, -1, 1.5])
def test_models_metadata_requires_exact_id_and_positive_integer(monkeypatch, api, limit):
    from ene.providers import create_provider

    requests = []

    def handle(request):
        requests.append(request)
        return httpx.Response(200, json={"object": "list", "data": [
            {"id": "other", "object": "model", "created": 0,
             "owned_by": "vllm", "max_model_len": 999999},
            {"id": "b0-step11280", "object": "model", "created": 0,
             "owned_by": "vllm", "max_model_len": limit},
        ]})

    provider = create_provider("openai", ProviderSettings(api=api))
    client = OpenAI(api_key="test-key", base_url="http://server/v1",
                    max_retries=0, http_client=httpx.Client(transport=httpx.MockTransport(handle)))
    monkeypatch.setattr(provider, "_new_client", lambda: client)
    assert provider.context_length("b0-step11280") == (32768 if type(limit) is int and limit > 0 else None)
    assert len(requests) == 1
    assert requests[0].url.path == "/v1/models"
    assert requests[0].headers["authorization"] == "Bearer test-key"
    assert requests[0].extensions["timeout"]["read"] == 5
    # The client stays open so the first completion reuses its connection.
    assert not client.is_closed()
    assert provider._active_client is None
    assert provider._acquire() is client


@pytest.mark.parametrize("status", [401, 404, 500])
def test_unavailable_models_endpoint_does_not_block_completions(monkeypatch, status):
    provider = OpenAICompatibleProvider(ProviderSettings())
    client = OpenAI(api_key="test-key", base_url="http://server/v1", max_retries=0,
                    http_client=httpx.Client(transport=httpx.MockTransport(
                        lambda request: httpx.Response(status, json={"error": {"message": "unavailable"}})
                    )))
    monkeypatch.setattr(provider, "_new_client", lambda: client)
    assert provider.context_length("model") is None
    assert not client.is_closed()
    assert provider._active_client is None


@pytest.mark.parametrize("content,content_type", [
    (b"", "application/json"),
    (b"<html>ok</html>", "text/html"),
    (b"[]", "application/json"),
])
def test_nonstandard_models_response_does_not_block_startup(monkeypatch, content, content_type):
    provider = OpenAICompatibleProvider(ProviderSettings())
    client = OpenAI(api_key="test-key", base_url="http://server/v1", max_retries=0,
                    http_client=httpx.Client(transport=httpx.MockTransport(
                        lambda request: httpx.Response(
                            200, content=content, headers={"content-type": content_type}
                        )
                    )))
    monkeypatch.setattr(provider, "_new_client", lambda: client)
    assert provider.context_length("model") is None
    assert not client.is_closed()
    assert provider._active_client is None


@pytest.mark.parametrize("data", [[], None, [{"id": "other", "max_model_len": 32768}]])
def test_missing_model_metadata_is_not_inferred_from_other_entries(monkeypatch, data):
    provider = OpenAICompatibleProvider(ProviderSettings())
    client = OpenAI(api_key="test-key", base_url="http://server/v1", max_retries=0,
                    http_client=httpx.Client(transport=httpx.MockTransport(
                        lambda request: httpx.Response(200, json={"object": "list", "data": data})
                    )))
    monkeypatch.setattr(provider, "_new_client", lambda: client)
    assert provider.context_length("b0-step11280") is None
    assert not client.is_closed()
    assert provider._active_client is None


@pytest.mark.parametrize("error_type", [httpx.ReadTimeout, httpx.ConnectError])
def test_discovery_transport_failure_falls_back_without_retry(monkeypatch, error_type):
    requests = []

    def handle(request):
        requests.append(request)
        raise error_type("offline", request=request)

    provider = OpenAICompatibleProvider(ProviderSettings())
    client = OpenAI(api_key="test-key", base_url="http://server/v1", max_retries=0,
                    http_client=httpx.Client(transport=httpx.MockTransport(handle)))
    monkeypatch.setattr(provider, "_new_client", lambda: client)
    assert provider.context_length("model") is None
    assert len(requests) == 1
    assert not client.is_closed()
    assert provider._active_client is None


@pytest.fixture
def agent_factory(monkeypatch, tmp_path):
    monkeypatch.setattr(config, "conf", {})
    agents = []

    def make(limit=32768, **overrides):
        queries = []
        monkeypatch.setattr(OpenAICompatibleProvider, "context_length",
                            lambda provider, model: queries.append(model) or limit)
        agent = LLMAgent(
            model="b0-step11280", model_profile="qwen3-vl-30b-a3b",
            api_key="test-key", base_url="http://server/v1", stream=False,
            terminal_prompts=False, console=AgentConsole(render_terminal=False),
            work_dir=str(tmp_path), **overrides,
        )
        agent.context.add(Message.user("hello"))
        requests = []

        def complete(request):
            requests.append(request)
            return CompletionResult(Message.assistant("done"), None, "stop")

        agent._blocking_completion = complete
        agents.append(agent)
        return agent, queries, requests

    yield make
    for agent in agents:
        agent.close()


@pytest.mark.parametrize("limit, context, output", [(32768, 32768, 8192), (None, 262144, 32000)])
def test_session_start_discovers_limits_and_shows_budgets_in_model_row(
    agent_factory, monkeypatch, limit, context, output,
):
    agent, queries, requests = agent_factory(limit=limit)
    agent.context.replace_messages([])
    notices, panels = [], []
    monkeypatch.setattr(agent.console, "system", notices.append)
    monkeypatch.setattr(agent.console, "_agent_panel", panels.append)

    agent._initialize_chat_session()
    assert queries == ["b0-step11280"]
    assert agent.context.messages == []
    details = agent._startup_details()
    agent.console.startup_panel(**details)
    assert panels[0][0] == (
        "Model",
        f"openai/b0-step11280 ({context:,} context / {output:,} max output tokens) · auto (server default)",
    )
    agent._startup_details()  # Status probes must remain read-only.
    agent.context.add(Message.user("hello"))
    agent.call_api()
    assert queries == ["b0-step11280"]
    assert requests[0].max_output_tokens == output
    assert notices == []


def test_interactive_chat_initializes_limits_before_rendering_header(agent_factory, monkeypatch):
    agent, queries, requests = agent_factory()
    headers = []
    monkeypatch.setattr(agent.console, "startup_panel", lambda **details: headers.append(details))
    monkeypatch.setattr("ene.backend.TerminalInput", lambda **kwargs: object())
    monkeypatch.setattr(agent, "_run_terminal_loop", lambda terminal: None)

    agent.chat_loop()

    assert queries == ["b0-step11280"]
    assert headers[0]["context"] == "32,768 context / 8,192 max output tokens"
    assert requests == []


def test_detects_serving_limit_once_and_adjusts_output_budget(agent_factory):
    agent, queries, requests = agent_factory()
    assert queries == []  # No network work during construction.
    agent.call_api()
    agent.call_api()
    assert queries == ["b0-step11280"]
    assert agent.context_length == 32768
    assert agent.max_output_tokens == 8192
    assert [request.max_output_tokens for request in requests] == [8192, 8192]
    assert agent.profile.context_length == 262144


def test_missing_metadata_keeps_profile_defaults_and_is_not_requeried(agent_factory):
    agent, queries, requests = agent_factory(limit=None)
    agent.call_api()
    agent.call_api()
    assert len(queries) == 1
    assert agent.context_length == 262144
    assert requests[0].max_output_tokens == 32000


def test_context_override_skips_discovery_and_derives_output_budget(agent_factory):
    agent, queries, requests = agent_factory(context_length=16384)
    agent.call_api()
    assert queries == []
    assert agent.context_length == 16384
    assert requests[0].max_output_tokens == 4096


def test_output_override_is_preserved_with_detected_context(agent_factory):
    agent, queries, requests = agent_factory(max_output_tokens=12000)
    agent.call_api()
    assert len(queries) == 1
    assert agent.context_length == 32768
    assert requests[0].max_output_tokens == 12000


def test_discovery_is_shared_between_parallel_batch_items(agent_factory, monkeypatch):
    agent, queries, requests = agent_factory()
    class BatchProvider:
        def complete(self, request):
            requests.append(request)
            return CompletionResult(Message.assistant("done"), None, "stop")

        def close(self):
            pass

    monkeypatch.setattr("ene.backend.batch.create_provider", lambda *args: BatchProvider())
    with ThreadPoolExecutor(max_workers=3) as pool:
        results = list(pool.map(lambda item: agent.run_batch_completion("Do", item), ["a", "b", "c"]))
    assert len(results) == 3
    assert queries == ["b0-step11280"]
    assert all(request.max_output_tokens == 8192 for request in requests)


@pytest.mark.parametrize("field", ["reasoning", "reasoning_content"])
def test_qwen_stream_displays_and_detects_returned_reasoning(agent_factory, monkeypatch, field):
    agent, queries, requests = agent_factory()
    agent.stream = True
    events = EventHub()
    published = []
    events.add_listener(lambda event: published.append(event.type))
    agent.console.events = events
    chunks = [ChatCompletionChunk.model_validate({
        "id": "test", "created": 0, "model": agent.model, "object": "chat.completion.chunk",
        "choices": [{"index": 0, "delta": delta, "finish_reason": finish}],
    }) for delta, finish in [({field: "Thinking through the task.\n"}, None),
                             ({"content": "done"}, "stop")]]
    closed = []

    class RawStream:
        def __iter__(self):
            return iter(chunks)

        def close(self):
            closed.append(True)

    def open_stream(request):
        requests.append(request)
        wire = agent.provider._kwargs(request)
        assert "reasoning_effort" not in wire
        assert "extra_body" not in wire  # Never guess a server thinking toggle.
        return _OpenAICompletionStream(RawStream(), lambda: None)

    monkeypatch.setattr(agent.provider, "open_stream", open_stream)
    assert agent.profile.reasoning is None
    assert agent._startup_details()["reasoning"] == "auto (server default)"
    message = agent.call_api()
    assert message.reasoning_content == "Thinking through the task.\n"
    assert "thinking_delta" in published
    # The consolidated event supersedes its fragments in reconnect history.
    assert [event.type for event in events.snapshot()].count("thinking_delta") == 0
    assert any(event.type == "thinking" for event in events.snapshot())
    assert agent._startup_details()["reasoning"] == "detected (server default)"
    assert closed == [True]


@pytest.mark.parametrize("reasoning_tokens, expected", [(0, "auto"), (3, "detected")])
def test_reported_reasoning_tokens_detect_reasoning_without_text(agent_factory, reasoning_tokens, expected):
    agent, queries, requests = agent_factory()
    agent._blocking_completion = lambda request: CompletionResult(
        Message.assistant("done"), ProviderUsage(10, 5, 15, reasoning_tokens=reasoning_tokens), "stop",
    )
    agent.call_api()
    assert agent._startup_details()["reasoning"] == f"{expected} (server default)"


def test_qwen_effort_query_distinguishes_control_from_server_reasoning(agent_factory, monkeypatch):
    agent, queries, requests = agent_factory()
    notices = []
    monkeypatch.setattr(agent.console, "system", notices.append)
    agent._cmd_effort("/effort")
    assert "auto (server default); effort control is not configured" in notices[0]
    assert "unsupported" not in notices[0]
    agent._reasoning_observed = True
    agent._cmd_effort("/effort")
    assert "detected (server default)" in notices[1]


def test_auto_compaction_uses_the_ratio_for_the_active_alias(agent_factory, monkeypatch):
    models = {
        "default": {"model": "gpt-6-sol"},
        "override": {"model": "gpt-6-sol", "compaction_ratio": 0.80},
    }
    agent, _, _ = agent_factory(limit=1_050_000)
    monkeypatch.setitem(config.conf, "openai", models)
    compactions = []
    monkeypatch.setattr(agent, "_run_compaction", lambda reason: compactions.append(reason))

    agent._cmd_model("/model default")
    assert agent.compaction_ratio is None
    monkeypatch.setattr(agent, "_context_tokens", lambda: 629_999)
    agent.call_api()
    assert not compactions

    monkeypatch.setattr(agent, "_context_tokens", lambda: 630_001)
    agent.call_api()
    assert len(compactions) == 1

    agent._cmd_model("/model override")
    assert agent.compaction_ratio == 0.80
    agent.call_api()
    assert len(compactions) == 1


def test_default_compaction_uses_detected_window_not_model_profile(agent_factory, monkeypatch):
    # The profile has a 262,144-token window, but the server advertises a larger one.
    agent, _, _ = agent_factory(limit=600_000)
    compactions = []
    monkeypatch.setattr(agent, "_run_compaction", compactions.append)
    monkeypatch.setattr(agent, "_context_tokens", lambda: 360_001)
    agent.call_api()
    assert len(compactions) == 1


def test_model_switch_resets_discovery(agent_factory, monkeypatch):
    agent, queries, requests = agent_factory()
    agent.call_api()
    monkeypatch.setattr(config, "conf", {"openai": {"next": {
        "model": "other-checkpoint", "api_key": "test-key", "base_url": "http://server/v1",
    }}})
    agent._reasoning_observed = True
    agent._cmd_model("/model next")
    assert agent._reasoning_observed is False
    assert agent.show_thinking is True
    assert agent._startup_details()["reasoning"] == "auto (server default)"
    agent.call_api()
    assert queries == ["b0-step11280", "other-checkpoint"]
    assert agent.context_length == 32768
    assert requests[-1].max_output_tokens == 8192


class _OverflowError(Exception):
    status_code = 400


@pytest.mark.parametrize("reported", ["32768", "32,768"])
def test_overflow_learns_smaller_limit_and_retries_without_compacting(agent_factory, reported):
    agent, queries, requests = agent_factory(limit=None)
    compactions = []
    agent._run_compaction = lambda reason: compactions.append(reason) or False

    def complete(request):
        requests.append(request)
        if len(requests) == 1:
            raise _OverflowError(
                f"This model's maximum context length is {reported} tokens. "
                "However, you requested 32000 output tokens and your prompt "
                "contains at least 769 input tokens."
            )
        return CompletionResult(Message.assistant("done"), None, "stop")

    agent._blocking_completion = complete
    assert agent.call_api().text == "done"
    assert [request.max_output_tokens for request in requests] == [32000, 8192]
    assert agent.context_length == 32768
    assert compactions == []
    agent.call_api()
    assert len(queries) == 1
    assert requests[-1].max_output_tokens == 8192


def test_error_limit_recovery_is_bounded(agent_factory):
    agent, queries, requests = agent_factory(limit=None)
    agent._run_compaction = lambda reason: False

    def complete(request):
        requests.append(request)
        raise _OverflowError("maximum context length is 32768 tokens")

    agent._blocking_completion = complete
    with pytest.raises(RuntimeError, match="API request rejected"):
        agent.call_api()
    assert len(requests) == 2


def test_error_does_not_replace_explicit_context(agent_factory):
    agent, queries, requests = agent_factory(context_length=64000)
    agent._run_compaction = lambda reason: False
    def complete(request):
        raise _OverflowError("maximum context length is 32768 tokens")

    agent._blocking_completion = complete
    with pytest.raises(RuntimeError, match="API request rejected"):
        agent.call_api()
    assert queries == []
    assert agent.context_length == 64000


def test_output_cap_shrinks_when_prompt_plus_cap_would_overrun_the_window(agent_factory):
    """The compaction reserve is capped, so near the trigger the request cap shrinks."""
    agent, _, requests = agent_factory(
        limit=None, context_length=100_000, max_output_tokens=60_000,
    )
    # Real usage at 50k: under the trigger (100k - 32k - 8k = 60k), so no
    # compaction — but 50k + 60k would overrun the window.
    agent.token_estimator.observe(agent.context.total_chars, 50_000)

    agent.call_api()

    assert requests[-1].max_output_tokens == 100_000 - 50_000 - 2_000


def test_models_discovery_extracts_reasoning_efforts_and_publishes_to_status(monkeypatch, tmp_path):
    from ene.providers import ModelCapabilities

    monkeypatch.setattr(config, "conf", {"openai": {
        "next": {"model": "gateway-next", "api_key": "k", "base_url": "http://server/v1"},
    }})

    def handle(request):
        return httpx.Response(200, json={"object": "list", "data": [
            {
                "id": "gateway-model",
                "object": "model",
                "context_window": 200000,
                "default_reasoning_level": "medium",
                "supported_reasoning_levels": [
                    {"effort": "low"},
                    {"effort": "medium"},
                    {"effort": "ultra"},
                ],
            },
            {
                "id": "gateway-plain",
                "object": "model",
                "supported_reasoning_levels": [],
            },
        ]})

    provider = OpenAICompatibleProvider(ProviderSettings())
    client = OpenAI(
        api_key="test-key", base_url="http://server/v1", max_retries=0,
        http_client=httpx.Client(transport=httpx.MockTransport(handle)),
    )
    monkeypatch.setattr(provider, "_new_client", lambda: client)

    caps = provider.model_capabilities("gateway-model")
    assert caps == ModelCapabilities(
        context_length=200000,
        reasoning_efforts=("low", "medium", "ultra"),
        default_reasoning_effort="medium",
    )
    plain = provider.model_capabilities("gateway-plain")
    assert plain == ModelCapabilities(reasoning_efforts=())

    monkeypatch.setattr(
        OpenAICompatibleProvider,
        "model_capabilities",
        lambda self, model: (
            ModelCapabilities(
                context_length=200000,
                reasoning_efforts=("low", "medium", "ultra"),
                default_reasoning_effort="medium",
            )
            if model in ("gateway-model", "gateway-next")
            else None
        ),
    )
    agent = LLMAgent(
        model="gateway-model",
        api_key="k",
        base_url="http://server/v1",
        stream=False,
        terminal_prompts=False,
        console=AgentConsole(render_terminal=False),
        work_dir=str(tmp_path),
        reasoning_effort="high",
    )
    try:
        agent._initialize_chat_session()
        assert agent.supported_reasoning_efforts == ("low", "medium", "ultra")
        # "high" is unsupported -> coerced to closest supported level ("medium").
        assert agent.reasoning_effort == "medium"
        status = agent._status_suffix().event_data()
        assert status["reasoning_effort"] == "medium"
        assert status["reasoning_efforts"] == ["low", "medium", "ultra"]

        agent._cmd_effort("/effort ultra")
        assert agent.reasoning_effort == "ultra"

        sent = []
        agent._blocking_completion = lambda req: sent.append(req) or CompletionResult(
            Message.assistant("ok"), None, "stop"
        )
        agent.context.add(Message.user("hi"))
        agent.call_api()
        assert sent[0].reasoning_effort == "ultra"
        assert sent[0].supported_reasoning_efforts == ("low", "medium", "ultra")

        # Switching models in an active session discovers capabilities immediately.
        agent._cmd_model("/model next")
        assert agent.supported_reasoning_efforts == ("low", "medium", "ultra")
        assert agent.context_length == 200000
    finally:
        agent.close()


def test_codex_unknown_model_keeps_reasoning_control_consistent(tmp_path):
    agent = LLMAgent(
        model="gpt-7-future",
        provider_name="openai-codex",
        api_key="",
        base_url="",
        stream=False,
        terminal_prompts=False,
        console=AgentConsole(render_terminal=False),
        work_dir=str(tmp_path),
        reasoning_effort="high",
    )
    try:
        assert agent.supported_reasoning_efforts == ("none", "minimal", "low", "medium", "high", "xhigh")
        status = agent._status_suffix().event_data()
        assert status["reasoning_effort"] == "high"
        assert status["reasoning_efforts"] == ["none", "minimal", "low", "medium", "high", "xhigh"]
    finally:
        agent.close()
