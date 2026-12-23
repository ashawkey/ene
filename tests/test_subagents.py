"""Tests for built-in in-process subagent delegation."""

from __future__ import annotations

import json
import threading

from ene.backend import LLMAgent
from ene.backend.inbox import format_inbox_message
from ene.backend.subagents import _SubagentEventLog
from ene.messages import Message, ToolCall
from ene.providers import CompletionResult, CompletionStream, LLMProvider, ProviderUsage
from ene.tools.formatting import format_tool_result
from ene.tools.process_manager import process_status_snapshot
from ene.ui import AgentConsole
from ene.utils.io import AgentEvent, EventHub, InboxEvent


class _FakeStream(CompletionStream):
    def __init__(self, result_fn):
        self._result_fn = result_fn

    def consume(
        self,
        *,
        on_content=None,
        on_thinking=None,
        should_stop=None,
        on_first_token=None,
        on_output=None,
    ) -> CompletionResult:
        result = self._result_fn()
        text = result.message.text or ""
        if text:
            if on_first_token:
                on_first_token()
            if on_content:
                on_content(text)
            if on_output:
                on_output(len(text))
        return result

    def close(self) -> None:
        pass


class _FakeProvider(LLMProvider):
    """Thread-safe fake provider driving deterministic completion scripts."""

    id = "fake"

    def __init__(self, handler, *, on_cancel=None):
        self._handler = handler
        self._on_cancel = on_cancel
        self.calls = []
        self.closed = False
        self.cancelled = False

    def complete(self, request) -> CompletionResult:
        self.calls.append(request)
        return self._handler(request)

    def open_stream(self, request) -> CompletionStream:
        self.calls.append(request)
        return _FakeStream(lambda: self._handler(request))

    def cancel(self) -> None:
        self.cancelled = True
        if self._on_cancel is not None:
            self._on_cancel()

    def close(self) -> None:
        self.closed = True


def _make_agent(
    monkeypatch,
    tmp_path,
    provider_factory,
    *,
    persona="coder",
    exec_mode=False,
    delegation_depth=0,
):
    monkeypatch.setattr(
        "ene.backend.create_provider",
        lambda name, settings: provider_factory(name, settings),
    )
    events = EventHub()
    console = AgentConsole(events=events, render_terminal=False)
    return LLMAgent(
        model="test-model",
        api_key="test-key",
        base_url="http://localhost",
        provider_name="openai",
        model_alias="test",
        verbose=False,
        stream=False,
        reasoning_effort="medium",
        context_length=100_000,
        max_output_tokens=4096,
        persona=persona,
        exec_mode=exec_mode,
        delegation_depth=delegation_depth,
        work_dir=str(tmp_path),
        console=console,
        events=events,
        terminal_prompts=False,
    )


def test_subagent_foreground_run_and_delegation_depth_limit(monkeypatch, tmp_path):
    seen_tools_by_call = []

    def make_provider(_name, _settings):
        def complete(request):
            tool_names = {t["function"]["name"] for t in (request.tools or [])}
            seen_tools_by_call.append(tool_names)
            return CompletionResult(
                message=Message.assistant("child answer"),
                usage=ProviderUsage(prompt_tokens=10, completion_tokens=5, total_tokens=15),
                finish_reason="stop",
            )

        return _FakeProvider(complete)

    parent = _make_agent(monkeypatch, tmp_path, make_provider)
    try:
        parent_tools = {t["function"]["name"] for t in parent.tools}
        assert "subagent" in parent_tools
        assert "stop_subagent" in parent_tools

        result = parent.tool_executor.execute(
            "subagent",
            {"prompt": "inspect parser", "label": "parser check", "persona": "explorer"},
        )
        assert result["success"] is True, result
        assert result["agent_id"] == "a1"
        assert result["outcome"] == "completed"
        assert result["persona"] == "explorer"
        assert result["response"] == "child answer"
        assert result["turns"] == 1
        assert result["token_usage"]["total"] == 15
        # The parent model reads plain text, not escaped JSON.
        assert format_tool_result(result).startswith("Subagent a1 (explorer) completed")
        assert format_tool_result(result).endswith("child answer")

        # Child runs with explorer tools only and never receives delegation tools.
        assert len(seen_tools_by_call) == 1
        child_tools = seen_tools_by_call[0]
        assert "read_file" in child_tools
        assert "write_file" not in child_tools
        assert "exec_command" not in child_tools
        assert "subagent" not in child_tools
        assert "stop_subagent" not in child_tools

        # Activity and event stream are exposed through the shared process adapter.
        snapshot = process_status_snapshot(
            *parent.tool_executor.process_counts(),
            parent.tool_executor.process_activity(),
        )
        item = snapshot["processes"][0]
        assert item["process_id"] == "a1"
        assert item["kind"] == "agent"
        assert item["status"] == "exited"
        assert item["exit_code"] == 0
        assert item["events_bytes"] > 0

        events_out = parent.tool_executor.read_process_output("a1", stream="events")
        assert events_out["success"] is True
        event_types = [ev["type"] for ev in events_out["events"]]
        assert "user_message" in event_types
        assert event_types[-1] == "subagent_result"

        inspected = parent.tool_executor.inspect_processes(process_id="a1", log_tail_chars=1000)
        assert inspected["success"] is True
        assert "child answer" in inspected["processes"][0]["log_tail"]
    finally:
        parent.close()


def test_subagent_depth_one_blocks_nested_delegation(monkeypatch, tmp_path):
    child = _make_agent(
        monkeypatch,
        tmp_path,
        lambda _n, _s: _FakeProvider(
            lambda _r: CompletionResult(Message.assistant("ok"), None, "stop")
        ),
        exec_mode=True,
        delegation_depth=1,
    )
    try:
        names = {t["function"]["name"] for t in child.tools}
        assert "subagent" not in names
        assert "stop_subagent" not in names
        assert "Delegation Limit" in child.system_prompt

        rejected = child.tool_executor.execute("subagent", {"prompt": "nested"})
        assert rejected["success"] is False
        assert "Unknown tool" in rejected["error"]
    finally:
        child.close()


def test_subagent_continue_preserves_conversation_and_validates(monkeypatch, tmp_path):
    received_messages = []

    def make_provider(_name, _settings):
        turn = {"n": 0}

        def complete(request):
            turn["n"] += 1
            user_texts = [m.text for m in request.messages if m.role == "user" and m.text]
            received_messages.append(user_texts)
            return CompletionResult(
                message=Message.assistant(f"reply {turn['n']}"),
                usage=ProviderUsage(prompt_tokens=10, completion_tokens=5, total_tokens=15),
                finish_reason="stop",
            )

        return _FakeProvider(complete)

    parent = _make_agent(monkeypatch, tmp_path, make_provider)
    try:
        first = parent.tool_executor.execute(
            "subagent", {"prompt": "step one", "persona": "explorer"}
        )
        assert first["success"] is True, first
        assert first["agent_id"] == "a1"
        assert first["response"] == "reply 1"

        # Changing persona on an existing subagent is rejected.
        bad = parent.tool_executor.execute(
            "subagent", {"prompt": "step two", "agent_id": "a1", "persona": "coder"}
        )
        assert bad["success"] is False
        assert "Cannot change persona" in bad["error"]

        second = parent.tool_executor.execute(
            "subagent", {"prompt": "step two", "agent_id": "a1"}
        )
        assert second["success"] is True, second
        assert second["agent_id"] == "a1"
        assert second["turns"] == 2
        assert second["response"] == "reply 2"
        assert any("step one" in text for text in received_messages[1])
        assert any("step two" in text for text in received_messages[1])

        # Closing an idle subagent prevents further continuation.
        stopped = parent.tool_executor.execute("stop_subagent", {"agent_id": "a1"})
        assert stopped["success"] is True
        assert stopped["closed"] is True
        after_close = parent.tool_executor.execute(
            "subagent", {"prompt": "step three", "agent_id": "a1"}
        )
        assert after_close["success"] is False
        assert "closed" in after_close["error"]
    finally:
        parent.close()


def test_subagent_parallel_foreground_calls_run_concurrently(monkeypatch, tmp_path):
    barrier = threading.Barrier(2, timeout=5.0)
    providers_created = {"count": 0}

    def make_provider(_name, _settings):
        idx = providers_created["count"]
        providers_created["count"] += 1
        if idx == 0:
            turn = {"n": 0}

            def parent_complete(_request):
                turn["n"] += 1
                if turn["n"] == 1:
                    return CompletionResult(
                        message=Message.assistant(
                            "",
                            tool_calls=[
                                ToolCall(
                                    id="c1",
                                    name="subagent",
                                    arguments=json.dumps({"prompt": "task A", "label": "A"}),
                                ),
                                ToolCall(
                                    id="c2",
                                    name="subagent",
                                    arguments=json.dumps({"prompt": "task B", "label": "B"}),
                                ),
                            ],
                        ),
                        usage=None,
                        finish_reason="tool_calls",
                    )
                return CompletionResult(
                    message=Message.assistant("combined A+B"),
                    usage=None,
                    finish_reason="stop",
                )

            return _FakeProvider(parent_complete)

        def child_complete(request):
            # Both children must reach the barrier concurrently; sequential execution would time out.
            barrier.wait()
            text = [m.text for m in request.messages if m.role == "user"][-1]
            return CompletionResult(
                message=Message.assistant(f"done: {text}"),
                usage=None,
                finish_reason="stop",
            )

        return _FakeProvider(child_complete)

    parent = _make_agent(monkeypatch, tmp_path, make_provider)
    seen_events: list = []
    parent.events.add_listener(seen_events.append)
    try:
        reply = parent.execute("run both")
        assert reply == "combined A+B"
        tool_msgs = [m.text for m in parent.context.messages if m.role == "tool"]
        assert len(tool_msgs) == 2
        assert "done: task A" in tool_msgs[0]
        assert "done: task B" in tool_msgs[1]

        tool_events = [e for e in seen_events if e.type in ("tool_start", "tool_result")]
        assert [e.type for e in tool_events[:2]] == ["tool_start", "tool_start"]
        assert [(e.data.get("call_id"), e.data.get("primary")) for e in tool_events[:2]] == [
            ("c1", '"A"'),
            ("c2", '"B"'),
        ]
        result_ids = {e.data.get("call_id"): e.data.get("label") for e in tool_events[2:]}
        assert result_ids == {"c1": 'subagent "A"', "c2": 'subagent "B"'}

        exec_indicators = [
            e.data.get("suffix")
            for e in seen_events
            if e.type == "thinking_start" and e.data.get("label") == "Executing"
        ]
        assert exec_indicators == ['2× subagent · "A", "B"']
    finally:
        parent.close()


def test_subagent_background_notifies_inbox_and_holds_one_shot_open(monkeypatch, tmp_path):
    release = threading.Event()
    providers_created = {"count": 0}

    def make_provider(_name, _settings):
        idx = providers_created["count"]
        providers_created["count"] += 1
        if idx == 0:
            turn = {"n": 0}

            def parent_complete(request):
                turn["n"] += 1
                if turn["n"] == 1:
                    return CompletionResult(
                        message=Message.assistant(
                            "",
                            tool_calls=[
                                ToolCall(
                                    id="bg1",
                                    name="subagent",
                                    arguments=json.dumps({
                                        "prompt": "slow audit",
                                        "label": "audit",
                                        "background": True,
                                    }),
                                )
                            ],
                        ),
                        usage=None,
                        finish_reason="tool_calls",
                    )
                if turn["n"] == 2:
                    threading.Timer(0.05, release.set).start()
                    return CompletionResult(
                        message=Message.assistant("started audit"),
                        usage=None,
                        finish_reason="stop",
                    )
                inbox_msg = request.messages[-1].text
                assert "Subagent a1" in inbox_msg
                assert "audit clean" in inbox_msg
                return CompletionResult(
                    message=Message.assistant("final: audit clean"),
                    usage=None,
                    finish_reason="stop",
                )

            return _FakeProvider(parent_complete)

        def child_complete(_request):
            release.wait(timeout=5.0)
            return CompletionResult(
                message=Message.assistant("audit clean"),
                usage=ProviderUsage(prompt_tokens=20, completion_tokens=10, total_tokens=30),
                finish_reason="stop",
            )

        return _FakeProvider(child_complete)

    parent = _make_agent(monkeypatch, tmp_path, make_provider)
    try:
        reply = parent.execute("audit in background", notify_timeout=5.0)
        assert reply == "final: audit clean"
        assert parent.tool_executor.has_pending_notifications() is False
    finally:
        parent.close()


def test_stop_subagent_cancels_running_background_child_without_inbox(monkeypatch, tmp_path):
    started = threading.Event()
    cancelled_seen = threading.Event()

    def make_provider(_name, _settings):
        def complete(_request):
            started.set()
            cancelled_seen.wait(timeout=10.0)
            return CompletionResult(message=Message.assistant("late"), usage=None, finish_reason="stop")

        return _FakeProvider(complete, on_cancel=cancelled_seen.set)

    parent = _make_agent(monkeypatch, tmp_path, make_provider)
    try:
        launched = parent.tool_executor.execute(
            "subagent",
            {"prompt": "long task", "label": "slow", "background": True},
        )
        assert launched["success"] is True
        assert launched["status"] == "running"
        assert started.wait(timeout=3.0)
        assert parent.tool_executor.has_pending_notifications() is True

        stopped = parent.tool_executor.execute("stop_subagent", {"agent_id": launched["agent_id"]})
        assert stopped["success"] is True
        assert stopped["status"] == "exited"
        assert stopped["closed"] is True
        assert parent.tool_executor.has_pending_notifications() is False
        assert parent.input_broker.inbox_size == 0
    finally:
        cancelled_seen.set()
        parent.close()


def test_failed_foreground_subagent_keeps_partial_response(monkeypatch, tmp_path):
    def make_provider(_name, _settings):
        # A content-filtered reply ends the child turn as failed with partial text.
        return _FakeProvider(
            lambda _r: CompletionResult(Message.assistant("partial findings"), None, "content_filter")
        )

    parent = _make_agent(monkeypatch, tmp_path, make_provider)
    try:
        result = parent.tool_executor.execute("subagent", {"prompt": "audit"})
        assert result["success"] is False
        assert result["agent_id"] == "a1"
        text = format_tool_result(result)
        assert "Subagent a1" in text
        assert "partial findings" in text
        assert "Unknown error" not in text
    finally:
        parent.close()


def test_parallel_launches_cannot_exceed_concurrency_limit(monkeypatch, tmp_path):
    from ene.backend import subagents as subagents_module

    monkeypatch.setattr(subagents_module, "MAX_CONCURRENT_SUBAGENTS", 1)
    release = threading.Event()

    def make_provider(_name, _settings):
        def complete(_request):
            release.wait(timeout=5.0)
            return CompletionResult(Message.assistant("ok"), None, "stop")

        return _FakeProvider(complete)

    parent = _make_agent(monkeypatch, tmp_path, make_provider)
    gate = threading.Barrier(2, timeout=5.0)
    original = parent.subagents._create_record

    def slow_create(*args, **kwargs):
        # Both launches hold a reserved slot before either registers.
        try:
            gate.wait()
        except threading.BrokenBarrierError:
            pass
        return original(*args, **kwargs)

    monkeypatch.setattr(parent.subagents, "_create_record", slow_create)
    results = []
    try:
        threads = [
            threading.Thread(target=lambda: results.append(parent.tool_executor.execute(
                "subagent", {"prompt": "task", "background": True}
            )))
            for _ in range(2)
        ]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(timeout=10.0)
        assert sorted(item["success"] for item in results) == [False, True]
        assert any("Too many concurrent" in str(item.get("error")) for item in results)
    finally:
        release.set()
        parent.close()


def test_subagent_inherits_parent_model_profile(monkeypatch, tmp_path):
    parent = _make_agent(
        monkeypatch,
        tmp_path,
        lambda _n, _s: _FakeProvider(lambda _r: CompletionResult(Message.assistant("ok"), None, "stop")),
    )
    try:
        parent.model_profile = "claude"
        kwargs, _alias, _effort = parent.subagents._resolve_model(None, None)
        assert kwargs["model_profile"] == "claude"
    finally:
        parent.close()


def test_inbox_formats_agent_source():
    _, display = format_inbox_message(
        [InboxEvent(id="1", source="agent:a1 parser", text="Subagent a1 completed.", created_at=0.0)]
    )
    assert "a1 [parser]" in display


def test_subagent_event_log_replaces_oversized_events(tmp_path):
    events_file = tmp_path / "a1.events.jsonl"
    log_file = tmp_path / "a1.log"
    seen = []
    log = _SubagentEventLog(events_file, log_file, seen.append)
    try:
        log(AgentEvent(seq=1, type="debug", data={"text": "x" * 250_000}, timestamp=0.0))
        log(AgentEvent(seq=2, type="assistant_message", data={"text": "done"}, timestamp=0.1))
    finally:
        log.close()

    records = [json.loads(line) for line in events_file.read_text(encoding="utf-8").splitlines()]
    assert len(records) == 2
    assert records[0]["data"]["text"] == "(debug event too large to display)"
    assert records[1]["type"] == "assistant_message"
    assert seen[-1] == "done"
