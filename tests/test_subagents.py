"""Tests for built-in in-process subagent delegation."""

from __future__ import annotations

import json
import re
import threading
import time

from ene import TurnOutcome
from ene.backend import LLMAgent
from ene.backend.inbox import format_inbox_message
from ene.backend.subagents import INBOX_RESPONSE_MAX_CHARS, _SubagentEventLog
from ene.messages import Message, ToolCall
from ene.providers import CompletionResult, CompletionStream, LLMProvider, ProviderUsage
from ene.tools.process_manager import process_status_snapshot
from ene.tools.schemas import BUILTIN_TOOL_SCHEMAS
from ene.ui import AgentConsole
from ene.utils.io import INBOX_EVENT_TEXT_LIMIT, AgentEvent, EventHub, InboxEvent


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


def _wait_for_inbox(agent: LLMAgent, count: int = 1, timeout: float = 5.0) -> list[InboxEvent]:
    """Wait until *count* inbox events arrive and return them."""
    deadline = time.monotonic() + timeout
    collected: list[InboxEvent] = []
    while len(collected) < count and time.monotonic() < deadline:
        events, _ = agent.input_broker.drain_events()
        collected.extend(events)
        if len(collected) < count:
            time.sleep(0.02)
    assert len(collected) >= count, f"Expected {count} inbox event(s), got {len(collected)}"
    return collected


def test_subagent_schema_exposes_minimal_background_interface():
    props = set(BUILTIN_TOOL_SCHEMAS["subagent"]["function"]["parameters"]["properties"])
    assert props == {"prompt", "agent_id", "label", "persona", "cwd"}
    assert BUILTIN_TOOL_SCHEMAS["subagent"]["function"]["parameters"]["required"] == ["prompt"]


def test_subagent_background_run_and_delegation_depth_limit(monkeypatch, tmp_path):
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

        launched = parent.tool_executor.execute(
            "subagent",
            {"prompt": "inspect parser", "label": "parser check", "persona": "explorer"},
        )
        assert launched["success"] is True, launched
        assert launched["agent_id"] == "a1"
        assert launched["status"] == "running"
        assert launched["persona"] == "explorer"
        assert launched["turns"] == 1

        events = _wait_for_inbox(parent)
        assert events[0].source == "agent:a1 parser check"
        assert 'Subagent a1 (explorer) completed (turn 1, 15 tokens). Continue it with agent_id="a1".' in events[0].text
        assert events[0].text.endswith("child answer")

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

        inspected_info = parent.subagents.record_info("a1")
        assert inspected_info is not None and inspected_info["notify"] == "exit"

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
        assert first["status"] == "running"
        ev1 = _wait_for_inbox(parent)[0]
        assert "reply 1" in ev1.text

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
        ev2 = _wait_for_inbox(parent)[0]
        assert "turn 2" in ev2.text
        assert "reply 2" in ev2.text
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


def test_subagent_concurrent_launches_report_other_running_siblings(monkeypatch, tmp_path):
    barrier = threading.Barrier(2, timeout=5.0)
    release_second = threading.Event()
    providers_created = {"count": 0}

    def make_provider(_name, _settings):
        idx = providers_created["count"]
        providers_created["count"] += 1

        def child_complete(request):
            barrier.wait()
            if idx == 2:
                release_second.wait(timeout=5.0)
            text = [m.text for m in request.messages if m.role == "user"][-1]
            return CompletionResult(
                message=Message.assistant(f"done: {text}"),
                usage=None,
                finish_reason="stop",
            )

        return _FakeProvider(child_complete)

    parent = _make_agent(monkeypatch, tmp_path, make_provider)
    try:
        r1 = parent.tool_executor.execute("subagent", {"prompt": "task A", "label": "A"})
        r2 = parent.tool_executor.execute("subagent", {"prompt": "task B", "label": "B"})
        assert r1["success"] and r1["agent_id"] == "a1"
        assert r2["success"] and r2["agent_id"] == "a2"

        first_event = _wait_for_inbox(parent, count=1)[0]
        assert "Subagent a1" in first_event.text
        assert "Other subagent still running: a2." in first_event.text
        assert "done: task A" in first_event.text

        release_second.set()
        second_event = _wait_for_inbox(parent, count=1)[0]
        assert "Subagent a2" in second_event.text
        assert "still running" not in second_event.text
        assert "done: task B" in second_event.text
    finally:
        release_second.set()
        parent.close()


def test_subagent_notifies_inbox_and_holds_one_shot_open(monkeypatch, tmp_path):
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
                assert 'Continue it with agent_id="a1".' in inbox_msg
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


def test_stop_subagent_cancels_running_child_without_inbox(monkeypatch, tmp_path):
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
            {"prompt": "long task", "label": "slow"},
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


def test_failed_subagent_keeps_partial_response_in_inbox(monkeypatch, tmp_path):
    def make_provider(_name, _settings):
        # A content-filtered reply ends the child turn as failed with partial text.
        return _FakeProvider(
            lambda _r: CompletionResult(Message.assistant("partial findings"), None, "content_filter")
        )

    parent = _make_agent(monkeypatch, tmp_path, make_provider)
    try:
        launched = parent.tool_executor.execute("subagent", {"prompt": "audit"})
        assert launched["success"] is True
        assert launched["agent_id"] == "a1"
        ev = _wait_for_inbox(parent)[0]
        assert "Subagent a1 (coder) failed" in ev.text
        assert "Error:" in ev.text
        assert "partial findings" in ev.text
    finally:
        parent.close()


def _response_file(tmp_path, event):
    # The pointer can precede or follow the preview and use native separators.
    text = event.text.replace("\\", "/")
    match = re.search(r"\.ene/processes/[^\n)]+?\.response\.md\b", text)
    assert match, "Inbox notification omitted the response file path"
    return tmp_path / match.group()


def test_oversized_subagent_response_saves_clean_response_file(monkeypatch, tmp_path):
    long_reply = "A" * (INBOX_RESPONSE_MAX_CHARS + 500) + "\nEND-MARKER"

    def make_provider(_name, _settings):
        return _FakeProvider(
            lambda _r: CompletionResult(Message.assistant(long_reply), None, "stop")
        )

    parent = _make_agent(monkeypatch, tmp_path, make_provider)
    try:
        launched = parent.tool_executor.execute("subagent", {"prompt": "big report"})
        assert launched["success"] is True
        ev = _wait_for_inbox(parent)[0]
        assert "truncated" in ev.text
        saved = _response_file(tmp_path, ev)
        assert saved.is_file()
        assert saved.read_text(encoding="utf-8") == long_reply
    finally:
        parent.close()


def test_continuation_waits_for_response_file(monkeypatch, tmp_path):
    writing = threading.Event()
    release = threading.Event()
    first = "A" * (INBOX_RESPONSE_MAX_CHARS + 1)
    second = "B" * (INBOX_RESPONSE_MAX_CHARS + 1)
    replies = iter([first, second])
    parent = _make_agent(monkeypatch, tmp_path, lambda _n, _s: _FakeProvider(
        lambda _r: CompletionResult(Message.assistant(next(replies)), None, "stop")
    ))
    save = parent.subagents._save_response_file

    def blocked_save(record, response):
        if response == first:
            writing.set()
            assert release.wait(timeout=5.0)
        return save(record, response)

    monkeypatch.setattr(parent.subagents, "_save_response_file", blocked_save)
    try:
        launch = parent.tool_executor.execute
        started = launch("subagent", {"prompt": "first"})
        assert started["success"], started
        followup = {"agent_id": started["agent_id"], "prompt": "next"}
        assert writing.wait(timeout=5.0)
        rejected = launch("subagent", followup)
        assert not rejected["success"], rejected
        assert "running" in rejected["error"]
        assert parent.input_broker.inbox_size == 0

        release.set()
        ev1 = _wait_for_inbox(parent)[0]
        resumed = launch("subagent", followup)
        assert resumed["success"] and resumed["turns"] == 2, resumed
        ev2 = _wait_for_inbox(parent)[0]
        path1, path2 = _response_file(tmp_path, ev1), _response_file(tmp_path, ev2)
        assert path1 != path2
        assert path1.read_text(encoding="utf-8") == first
        assert path2.read_text(encoding="utf-8") == second
    finally:
        release.set()
        parent.close()


def test_oversized_response_sanitizes_surrogates(monkeypatch, tmp_path):
    tail = "🚀" * INBOX_RESPONSE_MAX_CHARS
    monkeypatch.setattr(LLMAgent, "execute", lambda *_a, **_kw: "before\ud800after" + tail)
    parent = _make_agent(monkeypatch, tmp_path, lambda _n, _s: _FakeProvider(None))
    try:
        launched = parent.tool_executor.execute("subagent", {"prompt": "report"})
        assert launched["success"], launched
        ev = _wait_for_inbox(parent)[0]
        assert "before�after" in ev.text
        assert _response_file(tmp_path, ev).read_text(encoding="utf-8") == "before�after" + tail
    finally:
        parent.close()


def test_long_subagent_error_preserves_partial_response_pointer(monkeypatch, tmp_path):
    partial = "partial findings\n" + "A" * INBOX_RESPONSE_MAX_CHARS

    def failed_turn(child, *args, **kwargs):
        child._last_turn_outcome = TurnOutcome.FAILED
        child._last_error = "long error: " + "E" * INBOX_EVENT_TEXT_LIMIT
        return partial

    monkeypatch.setattr(LLMAgent, "execute", failed_turn)
    parent = _make_agent(monkeypatch, tmp_path, lambda _n, _s: _FakeProvider(None))
    try:
        launched = parent.tool_executor.execute("subagent", {"prompt": "report"})
        assert launched["success"], launched
        ev = _wait_for_inbox(parent)[0]
        assert "failed" in ev.text and "long error:" in ev.text
        assert _response_file(tmp_path, ev).read_text(encoding="utf-8") == partial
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
                "subagent", {"prompt": "task"}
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


def test_subagent_inherits_parent_model_profile_and_effort(monkeypatch, tmp_path):
    parent = _make_agent(
        monkeypatch,
        tmp_path,
        lambda _n, _s: _FakeProvider(lambda _r: CompletionResult(Message.assistant("ok"), None, "stop")),
    )
    try:
        parent.model_profile = "claude"
        kwargs = parent.subagents._parent_model_kwargs()
        assert kwargs["model_profile"] == "claude"
        assert kwargs["reasoning_effort"] == "medium"
        assert kwargs["model_alias"] == "test"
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


def test_subagent_event_log_filters_high_frequency_status_noise(tmp_path):
    events_file = tmp_path / "a1.events.jsonl"
    log_file = tmp_path / "a1.log"
    activity_calls = []
    log = _SubagentEventLog(
        events_file, log_file, lambda _line: None, on_activity=lambda: activity_calls.append(1)
    )
    try:
        log(AgentEvent(seq=1, type="user_message", data={"text": "hello"}, timestamp=0.0))
        log(AgentEvent(seq=2, type="process_status", data={"running": 1, "processes": []}, timestamp=0.1))
        log(AgentEvent(seq=3, type="round_progress", data={"id": "r1"}, timestamp=0.2))
        log(AgentEvent(seq=4, type="thinking_start", data={"label": "Thinking"}, timestamp=0.3))
        log(AgentEvent(seq=5, type="thinking_update", data={"tps": 40}, timestamp=0.4))
        log(AgentEvent(seq=6, type="thinking_stop", data={}, timestamp=0.5))
        log(AgentEvent(seq=7, type="iteration_start", data={"n": 1}, timestamp=0.6))
        log(AgentEvent(seq=8, type="assistant_message", data={"text": "world"}, timestamp=0.7))
    finally:
        log.close()

    records = [json.loads(line) for line in events_file.read_text(encoding="utf-8").splitlines()]
    assert [record["type"] for record in records] == ["user_message", "assistant_message"]
    assert len(activity_calls) == 2


def test_subagent_elapsed_excludes_idle_time_between_turns(monkeypatch, tmp_path):
    now = {"t": 1000.0}
    monkeypatch.setattr("ene.backend.subagents.time.time", lambda: now["t"])

    def make_provider(_name, _settings):
        turn = {"n": 0}

        def complete(_request):
            turn["n"] += 1
            now["t"] += 12.0 if turn["n"] == 1 else 8.0
            return CompletionResult(Message.assistant(f"reply {turn['n']}"), None, "stop")

        return _FakeProvider(complete)

    parent = _make_agent(monkeypatch, tmp_path, make_provider)
    try:
        r1 = parent.tool_executor.execute("subagent", {"prompt": "turn one"})
        assert r1["success"]
        _wait_for_inbox(parent)
        info1 = parent.subagents.record_info("a1")
        assert info1 is not None
        assert info1["status"] == "exited"
        assert info1["elapsed_seconds"] == 12.0

        # Simulate a 5-hour idle gap before continuing the same subagent.
        now["t"] += 5 * 3600.0

        r2 = parent.tool_executor.execute(
            "subagent", {"agent_id": "a1", "prompt": "turn two"}
        )
        assert r2["success"]
        _wait_for_inbox(parent)
        info2 = parent.subagents.record_info("a1")
        assert info2 is not None
        assert info2["status"] == "exited"
        assert info2["elapsed_seconds"] == 20.0
    finally:
        parent.close()


def test_subagent_retires_running_flag_even_if_completion_message_fails(monkeypatch, tmp_path):
    parent = _make_agent(
        monkeypatch,
        tmp_path,
        lambda _n, _s: _FakeProvider(
            lambda _r: CompletionResult(Message.assistant("done"), None, "stop")
        ),
    )

    def broken_completion(*_args, **_kwargs):
        raise RuntimeError("boom during completion")

    monkeypatch.setattr(parent.subagents, "_completion_message", broken_completion)
    try:
        launched = parent.tool_executor.execute("subagent", {"prompt": "task"})
        assert launched["success"]
        ev = _wait_for_inbox(parent)[0]
        assert "Subagent a1" in ev.text
        info = parent.subagents.record_info("a1")
        assert info is not None
        assert info["status"] == "exited"
        assert info["watching"] is False
    finally:
        parent.close()


def test_stop_subagent_interrupts_blocked_parallel_readonly_tools(monkeypatch, tmp_path):
    tool_entered = threading.Event()
    release_tool = threading.Event()
    provider_calls = {"n": 0}

    def make_provider(_name, _settings):
        def complete(_request):
            provider_calls["n"] += 1
            if provider_calls["n"] == 1:
                return CompletionResult(
                    message=Message.assistant(
                        "",
                        tool_calls=[
                            ToolCall(id="c1", name="read_file", arguments='{"file": "a.txt"}'),
                            ToolCall(id="c2", name="read_file", arguments='{"file": "b.txt"}'),
                        ],
                    ),
                    usage=None,
                    finish_reason="tool_calls",
                )
            return CompletionResult(Message.assistant("unexpected"), None, "stop")

        return _FakeProvider(complete)

    parent = _make_agent(monkeypatch, tmp_path, make_provider)
    original_create = parent.subagents._create_record

    def create_with_blocking_read(*args, **kwargs):
        record, err = original_create(*args, **kwargs)
        if record is not None and record.agent is not None:
            child = record.agent

            def slow_read(file, **_kw):
                tool_entered.set()
                release_tool.wait(timeout=10.0)
                return {"result": file, "success": True}

            monkeypatch.setattr(child.tool_executor, "_read_file", slow_read)
        return record, err

    monkeypatch.setattr(parent.subagents, "_create_record", create_with_blocking_read)
    try:
        launched = parent.tool_executor.execute("subagent", {"prompt": "read two files"})
        assert launched["success"]
        assert tool_entered.wait(timeout=3.0)

        t0 = time.monotonic()
        stopped = parent.tool_executor.execute("stop_subagent", {"agent_id": "a1"})
        elapsed = time.monotonic() - t0
        assert stopped["success"] is True
        assert stopped["status"] == "exited"
        assert stopped["closed"] is True
        assert elapsed < 3.0
    finally:
        release_tool.set()
        parent.close()
