"""Regression tests for agent tool-call routing, compaction, and stream cleanup."""

import json
import os
import time
from contextlib import nullcontext
from types import SimpleNamespace as NS

import pytest

import ene.backend as backend
import ene.tools.results as tool_results
from ene.backend import LLMAgent
from ene.providers import CompletionResult, ProviderUsage
from ene.context import (
    SUMMARY_MARKER,
    ContextManager,
    TokenEstimator,
    ToolResultEnvelope,
    compact_context,
    compact_tool_result_envelope,
    estimate_context_chars,
    tool_result_char_budget,
)
from ene.messages import Message, ToolCall
from ene.utils.interrupt import RequestInterrupted
from ene.utils.io import EventHub, InputBroker
from ene.utils.interrupt import TurnOutcome
from ene.tools import ToolExecutor


class _Console:
    prompt_broker = None

    def __init__(self):
        self.results = []
        self.thinking_calls = []
        self.calls = []

    def print(self, *args, **kwargs):
        pass

    def debug(self, *args, **kwargs):
        pass

    def visible(self):
        return nullcontext()

    def tool(self, *args, **kwargs):
        self.calls.append(args)

    def tool_result(self, message, success):
        self.results.append((message, success))

    def thinking(self, **kwargs):
        self.thinking_calls.append(kwargs)
        return nullcontext()

    def stream_response(self, **kwargs):
        sink = NS(on_content=lambda text: None, on_thinking=lambda text: None)
        return nullcontext(sink)

    def warn(self, *args, **kwargs):
        pass


def test_direct_bash_routes_to_the_exec_tool(tmp_path):
    console = _Console()
    executed = []
    agent = NS(
        console=console,
        tool_executor=NS(
            execute=lambda name, args, *, user_command: executed.append((name, args, user_command))
            or {"stdout": "", "exit_code": 0, "success": True, "streamed": True}
        ),
        _operation=lambda label: nullcontext(),
    )

    LLMAgent._run_bash_command(agent, "echo hello")

    assert executed == [("exec_command", {"command": "echo hello"}, True)]
    # The executor announces the call; the shortcut must not add a second one.
    assert console.calls == []
    assert console.results and console.results[-1][1] is True


def test_compaction_uses_provider_neutral_summarizer():
    messages = [
        Message.user("first"),
        Message.assistant("second"),
        Message.user("third"),
        Message.assistant("fourth"),
    ]
    prompts = []

    def summarize(prompt):
        prompts.append(prompt)
        return "condensed history"

    result, _ = compact_context(messages, summarize)

    assert prompts and "first" in prompts[0]
    content = result[0].text
    assert content.startswith("[Previous conversation summary]")
    assert "## Original request\nfirst" in content
    assert "condensed history" in content


def test_failed_compaction_is_reported_as_no_compaction():
    """A failed summarization must be indistinguishable from 'nothing to do'.

    ``_run_compaction`` reads identity to decide whether the context shrank, so
    handing back a copy would make it announce a successful 0 % compaction.
    """
    messages = [
        Message.user("first"),
        Message.assistant("second"),
        Message.user("third"),
        Message.assistant("fourth"),
        Message.user("fifth"),
    ]
    warnings = []
    console = _Console()
    console.warn = lambda msg, **kwargs: warnings.append(msg)

    def fail(_prompt):
        raise RuntimeError("offline")

    result, _ = compact_context(messages, fail, console=console)

    assert result is messages
    assert warnings == [
        "Context compaction LLM call failed (RuntimeError: offline); preserving context"
    ]


def test_cancelling_a_compaction_is_not_reported_as_a_failure():
    """Escape tears down the request; that is the user's doing, not an error."""
    messages = [
        Message.user("first"),
        Message.assistant("second"),
        Message.user("third"),
        Message.assistant("fourth"),
        Message.user("fifth"),
    ]
    warnings = []
    console = _Console()
    console.warn = lambda msg, **kwargs: warnings.append(msg)

    def cancel(_prompt):
        raise RequestInterrupted()

    with pytest.raises(RequestInterrupted):
        compact_context(messages, cancel, console=console)

    assert warnings == []


@pytest.mark.parametrize(
    "error",
    [RequestInterrupted(), RuntimeError("400 prompt is too long")],
    ids=["cancelled", "rejected"],
)
def test_a_failed_request_keeps_the_context_management_it_paid_for(error):
    """Eviction and compaction are window maintenance, not turn state.

    Rolling them back would discard a summarization round-trip already spent —
    and on the overflow-retry path, the exact remediation the next attempt needs.
    """
    context = ContextManager("system prompt")
    for i in range(4):
        context.add(Message.user(f"message {i}"))

    console = _Console()
    console.system = lambda *args, **kwargs: None
    console.error = lambda *args, **kwargs: None

    def call_api():
        # Stands in for the compaction call_api runs before the
        # request; the assistant message is only ever appended on success.
        context.replace_messages([Message.user(SUMMARY_MARKER)])
        raise error

    agent = NS(
        console=console,
        context=context,
        verbose=False,
        call_api=call_api,
        _last_interrupted=False,
    )

    assert LLMAgent.get_response(agent) is None
    assert [m.text for m in context.messages] == [SUMMARY_MARKER]


def test_actual_failed_exec_capture_is_compacted_and_persisted(tmp_path):
    console = _Console()
    console.system = lambda *args, **kwargs: None
    executor = ToolExecutor(console=console, work_dir=str(tmp_path))
    command = (
        "python -c \"import sys; print('HEAD'); print('x' * 5000); "
        "print('brief stderr', file=sys.stderr); sys.exit(1)\""
    )
    tool_call = ToolCall("call-real-failed", "exec_command", json.dumps({"command": command}))
    agent = NS(
        verbose=False,
        console=console,
        tool_executor=executor,
        context_length=16_000,
        token_estimator=NS(chars_per_token=3.3),
        context=NS(messages=[], add=lambda message: agent.context.messages.append(message)),
        cancellation=None,
        work_dir=str(tmp_path),
        _session_id="test",
        round_id=3,
        tool_compaction_totals={"calls": 0, "original_chars": 0, "retained_chars": 0},
    )

    LLMAgent.execute_tool_calls(agent, [tool_call])

    stored = agent.context.messages[-1].text
    assert "Large exec_command result compacted" in stored
    assert "brief stderr" in stored
    artifact = (
        tmp_path / ".ene" / "tool-results" / "test"
        / "r3-call-real-failed-exec_command.txt"
    )
    captured = artifact.read_text()
    assert "HEAD" in captured and "brief stderr" in captured and len(captured) > 5_000


def test_midsize_exec_output_enters_history_whole_without_a_capture(tmp_path):
    """Below the ingress budget, output is kept as-is and nothing is left on disk.

    History is never trimmed after ingress, so a result that fits stays whole
    until compaction, whose transcript then keeps it verbatim.
    """
    console = _Console()
    console.system = lambda *args, **kwargs: None
    executor = ToolExecutor(console=console, work_dir=str(tmp_path))
    command = "python -c \"print('HEAD'); print('x' * 4000); print('TAIL')\""
    tool_call = ToolCall("call-mid", "exec_command", json.dumps({"command": command}))
    agent = NS(
        verbose=False,
        console=console,
        tool_executor=executor,
        context_length=200_000,  # exec budget 6k, so 4k of output is not compacted
        token_estimator=NS(chars_per_token=3.3),
        context=NS(messages=[], add=lambda message: agent.context.messages.append(message)),
        cancellation=None,
        work_dir=str(tmp_path),
        _session_id="midsize",
        round_id=4,
        tool_compaction_totals={"calls": 0, "original_chars": 0, "retained_chars": 0},
    )

    LLMAgent.execute_tool_calls(agent, [tool_call])

    stored = agent.context.messages[-1].text
    assert "HEAD" in stored and "TAIL" in stored
    assert "Captured output" not in stored
    assert not list(tmp_path.rglob("*.txt"))


def test_old_session_captures_are_pruned(tmp_path):
    root = tmp_path / ".ene" / "tool-results"
    for i in range(5):
        session = root / f"s{i}"
        session.mkdir(parents=True)
        (session / "r0-call-exec_command.txt").write_text("captured")
        os.utime(session, (i, i))  # s0 oldest … s4 newest
    live = root / "live"
    live.mkdir()
    os.utime(live, (0, 0))  # oldest on disk, but it is the running session

    removed = tool_results.prune_tool_result_artifacts(str(tmp_path), "live", keep=2)

    assert removed == 3
    assert {path.name for path in root.iterdir()} == {"live", "s3", "s4"}


@pytest.mark.parametrize("arguments", ["{not json", "null", "[]", '"text"', "42", "true"])
def test_unparseable_tool_call_arguments_are_repaired_in_history(arguments):
    """A malformed tool call is rewritten to valid JSON so it never poisons the wire.

    Providers reject the whole conversation when an assistant message carries a
    tool call whose ``arguments`` is not valid JSON (a truncation local models
    do often). Repairing it keeps the assistant/tool pairing valid so the round
    — and every later round — can continue instead of being rejected with 400.
    """
    context = ContextManager("system")
    context.add(Message.assistant(
        content="let me write",
        tool_calls=[ToolCall("call-1", "write_file", arguments)],
    ))
    original = context.messages[0]

    backend.sanitize_unparseable_tool_calls(context)

    repaired = context.messages[0]
    assert repaired is not original
    assert repaired.tool_calls[0].id == "call-1"
    assert repaired.tool_calls[0].name == "write_file"
    assert json.loads(repaired.tool_calls[0].arguments) == {}
    # Valid calls are left untouched, and the system/user messages are not altered.
    assert context.messages[0].is_assistant


@pytest.mark.parametrize("arguments", ["{not json", "null", "[]", '"text"', "42", "true"])
def test_execute_tool_calls_repairs_malformed_call_in_context(tmp_path, arguments):
    """A malformed call is repaired in the stored assistant message before reuse."""
    context = ContextManager("system")
    context.add(Message.user("write a file"))
    bad = ToolCall("bad", "write_file", arguments)
    good = ToolCall("good", "write_file", json.dumps({"file": "ok.txt", "content": "ok"}))
    context.add(Message.assistant(content=None, tool_calls=[bad, good]))
    original_assistant = context.messages[-1]

    console = _Console()
    console.error = lambda *args, **kwargs: None
    executed = []

    agent = NS(
        verbose=False,
        console=console,
        tool_executor=NS(execute=lambda name, args: executed.append((name, args)) or {"success": True, "message": "written"}),
        context=context,
        cancellation=None,
        context_length=16_000,
        token_estimator=NS(chars_per_token=3.3),
        work_dir=str(tmp_path),
        _session_id="test",
        round_id=1,
        tool_compaction_totals={"calls": 0, "original_chars": 0, "retained_chars": 0},
    )

    outcome = LLMAgent.execute_tool_calls(agent, [bad, good])

    assert outcome == TurnOutcome.COMPLETED
    assert executed == [("write_file", {"file": "ok.txt", "content": "ok"})]
    assistant = next(message for message in context.messages if message.is_assistant)
    assert assistant is not original_assistant
    assert json.loads(assistant.tool_calls[0].arguments) == {}
    assert assistant.tool_calls[0].id == "bad"
    # The repaired call still pairs with its error result, so nothing is unpaired.
    results = [message for message in context.messages if message.is_tool]
    assert [message.tool_call_id for message in results] == ["bad", "good"]
    assert "Invalid tool arguments" in results[0].text


def test_call_api_sanitizes_history_before_sending():
    """The request built for a re-send never carries malformed tool-call JSON."""
    usage = ProviderUsage(prompt_tokens=10, completion_tokens=1, total_tokens=11)
    seen_requests = []
    context = ContextManager("system")
    context.add(Message.user("do it"))
    context.add(Message.assistant(
        content=None,
        tool_calls=[ToolCall("call-1", "write_file", "{not json")],
    ))
    context.add(Message.tool("call-1", "Invalid tool arguments: Unterminated string"))

    def completion(request):
        seen_requests.append(request)
        return CompletionResult(Message.assistant("done"), usage, "stop")

    agent = NS(
        console=_Console(),
        _interruptible_sleep=lambda seconds: None,
        context_length=0,
        _discover_model_limits=lambda: None,
        _context_length_override=0,
        model="test-model",
        max_output_tokens=1_000,
        INITIAL_BACKOFF=0.01,
        MAX_BACKOFF=0.02,
        verbose=False,
        round_id=1,
        _session_id=None,
        _isolated_turn_active=False,
        stream=False,
        tools=[],
        profile=NS(reasoning=None, supports_image_input=False),
        reasoning_effort="high",
        _blocking_completion=completion,
        cancellation=None,
        _accumulate_usage=lambda value: None,
        token_estimator=NS(observe=lambda *args: None),
        context=context,
        _run_compaction=lambda reason: False,
    )
    agent._context_tokens = lambda: 1

    LLMAgent.call_api(agent)

    sent = seen_requests[0].messages
    sent_tool_call = next(m for m in sent if m.is_assistant).tool_calls[0]
    assert json.loads(sent_tool_call.arguments) == {}
    # The repair is applied to the history, so the saved context is clean too.
    assert json.loads(context.messages[1].tool_calls[0].arguments) == {}


def test_interrupted_wait_skips_later_sequential_calls(tmp_path):
    console = _Console()
    executed = []
    calls = [
        ToolCall("wait", "wait", '{"seconds": 10}'),
        ToolCall("inspect", "inspect_processes", '{}'),
    ]

    def execute(name, args):
        executed.append((name, args))
        return {"error": "Wait was interrupted by the user.", "success": False, "interrupted": True}

    agent = NS(
        verbose=False,
        console=console,
        tool_executor=NS(execute=execute),
        context=NS(messages=[], add=lambda message: agent.context.messages.append(message)),
        cancellation=None,
        context_length=16_000,
        token_estimator=NS(chars_per_token=3.3),
        work_dir=str(tmp_path),
        _session_id="test",
        round_id=1,
        tool_compaction_totals={"calls": 0, "original_chars": 0, "retained_chars": 0},
    )

    outcome = LLMAgent.execute_tool_calls(agent, calls)

    assert outcome == TurnOutcome.USER_INTERRUPTED
    assert executed == [("wait", {"seconds": 10})]
    assert [message.tool_call_id for message in agent.context.messages] == ["wait", "inspect"]
    assert "skipped" in agent.context.messages[-1].text.lower()


def test_large_tool_result_is_persisted_before_context(tmp_path):
    console = _Console()
    console.system = lambda *args, **kwargs: None
    result_text = "first\n" + "noise\n" * 3000 + "ERROR final\n"
    tool_call = ToolCall("call-1", "exec_command", '{"command": "noisy"}')
    agent = NS(
        verbose=False,
        console=console,
        tool_executor=NS(execute=lambda *args: {"stdout": result_text, "exit_code": 0, "success": True}),
        context_length=16_000,
        token_estimator=NS(chars_per_token=3.3),
        context=NS(messages=[], add=lambda message: agent.context.messages.append(message)),
        cancellation=None,
        work_dir=str(tmp_path),
        _session_id="test",
        round_id=2,
        tool_compaction_totals={"calls": 0, "original_chars": 0, "retained_chars": 0},
    )

    outcome = LLMAgent.execute_tool_calls(agent, [tool_call])

    assert outcome == TurnOutcome.COMPLETED
    stored = agent.context.messages[-1].text
    assert len(stored) <= tool_result_char_budget(16_000, tool_name="exec_command")
    assert "Large exec_command result compacted" in stored
    artifact = tmp_path / ".ene" / "tool-results" / "test" / "r2-call-1-exec_command.txt"
    # No producer capture on this stub, so the formatted result is persisted:
    # the whole untruncated output plus the exec status line it ends with.
    captured = artifact.read_text()
    assert captured.startswith(result_text)
    assert captured.endswith("[exit_code: 0, interrupted: false, timed_out: false]")
    if os.name == "posix":  # Windows has no Unix permission bits
        assert artifact.stat().st_mode & 0o077 == 0


def test_pending_message_steers_next_agentic_iteration():
    context = ContextManager("system")
    context.add(Message.user("start"))
    broker = InputBroker(EventHub())
    user_inputs = []
    request_contexts = []
    tool_call = ToolCall("call-1", "read_file", '{"file": "a.py"}')
    responses = [
        Message.assistant(content=None, tool_calls=[tool_call]),
        Message.assistant("done"),
    ]

    def call_api():
        request_contexts.append(list(context.messages))
        message = responses.pop(0)
        context.add(message)
        return message

    def execute_tool_calls(_tool_calls):
        context.add(Message.tool("call-1", "file contents"))
        broker.submit("use @config.py instead", source="web")
        return False

    printed = []
    console = NS(
        response=lambda text, **kwargs: None,
        user_input=lambda text, **kwargs: (
            user_inputs.append((text, kwargs)), printed.append("message")
        ),
        rule=lambda: printed.append("rule"),
    )
    agent = NS(
        verbose=False,
        stream=False,
        context=context,
        input_broker=broker,
        _inject_inbox=lambda **kwargs: False,
        console=console,
        call_api=call_api,
        execute_tool_calls=execute_tool_calls,
        _last_interrupted=False,
        _isolated_turn_active=False,
        round_id=4,
    )
    agent._inject_pending_steer = lambda: LLMAgent._inject_pending_steer(agent)

    assert LLMAgent.get_response(agent) == "done"
    assert [message.role for message in request_contexts[1]] == [
        "user", "assistant", "tool", "user",
    ]
    assert request_contexts[1][-1].text == "use config.py instead"
    assert broker.submission is None
    assert user_inputs[0][0] == "use config.py instead"
    assert user_inputs[0][1]["source"] == "web"
    assert user_inputs[0][1]["steer"] is True
    # Framed by rules like any other message, even mid-round.
    assert printed == ["rule", "message", "rule"]
    assert agent.round_id == 4


def test_wait_submission_never_steers_current_round():
    broker = InputBroker(EventHub())
    submission = broker.submit("follow up", delay=0, steer=False)
    context = ContextManager("system")
    agent = NS(
        input_broker=broker,
        _inject_inbox=lambda **kwargs: False,
        context=context,
        console=NS(user_input=lambda *args, **kwargs: None),
        _isolated_turn_active=False,
    )

    assert not LLMAgent._inject_pending_steer(agent)
    assert broker.submission == submission
    assert context.messages == []


def test_slash_command_shape_excludes_paths():
    from ene.utils.io import is_local_query, is_slash_command

    assert is_slash_command("/help")
    assert is_slash_command("/model gpt-5 high")
    assert is_slash_command("/my-skill do it")
    assert not is_slash_command("/")
    assert not is_slash_command("/home/user/ckpt")
    assert not is_slash_command("/tmp/a.log what failed?")
    assert not is_local_query("/home/user/ckpt")


@pytest.mark.parametrize("query", ["/help", "!git status", "exit", "quit"])
def test_pending_local_query_waits_for_round_completion(query):
    broker = InputBroker(EventHub())
    submission = broker.submit(query)
    context = ContextManager("system")
    agent = NS(
        input_broker=broker,
        _inject_inbox=lambda **kwargs: False,
        context=context,
        console=NS(user_input=lambda *args, **kwargs: None),
        _isolated_turn_active=False,
    )

    assert not LLMAgent._inject_pending_steer(agent)
    assert broker.submission == submission
    assert context.messages == []


def test_interrupted_tool_iteration_does_not_consume_pending_message():
    context = ContextManager("system")
    context.add(Message.user("start"))
    broker = InputBroker(EventHub())
    pending = None
    tool_call = ToolCall("call-1", "read_file", '{"file": "a.py"}')

    def call_api():
        message = Message.assistant(content=None, tool_calls=[tool_call])
        context.add(message)
        return message

    def execute_tool_calls(_tool_calls):
        nonlocal pending
        pending = broker.submit("steer later")
        return True

    agent = NS(
        verbose=False,
        stream=False,
        context=context,
        input_broker=broker,
        _inject_inbox=lambda **kwargs: False,
        console=NS(response=lambda text, **kwargs: None, system=lambda text: None),
        call_api=call_api,
        execute_tool_calls=execute_tool_calls,
        _last_interrupted=False,
    )
    agent._inject_pending_steer = lambda: LLMAgent._inject_pending_steer(agent)

    assert LLMAgent.get_response(agent) is None
    assert broker.submission == pending
    assert agent._last_interrupted


def test_call_api_preserves_output_limited_response_for_continuation():
    kwargs_seen = {}
    added = []
    max_output_tokens = 20_000
    usage = ProviderUsage(
        prompt_tokens=1,
        completion_tokens=max_output_tokens,
        total_tokens=max_output_tokens + 1,
    )

    def completion(request):
        kwargs_seen.update({
            "model": request.model,
            "max_tokens": request.max_output_tokens,
        })
        return CompletionResult(
            Message.assistant("partial"), usage, "length"
        )

    agent = NS(
        context_length=0,
        _discover_model_limits=lambda: None,
        _context_length_override=0,
        model="test-model",
        max_output_tokens=max_output_tokens,
        INITIAL_BACKOFF=1.0,
        MAX_BACKOFF=64.0,
        verbose=False,
        round_id=1,
        _session_id=None,
        _isolated_turn_active=False,
        stream=False,
        tools=[],
        profile=NS(reasoning=None, supports_image_input=False),
        reasoning_effort="high",
        _blocking_completion=completion,
        cancellation=None,
        _accumulate_usage=lambda value: None,
        token_estimator=NS(observe=lambda *args: None),
        context=NS(add=added.append, get=lambda **kwargs: []),
    )

    message = LLMAgent.call_api(agent)

    assert kwargs_seen["max_tokens"] == max_output_tokens
    assert message.text == "partial"
    assert added == [message]
    assert agent._last_finish_reason == "length"


@pytest.mark.parametrize("unfinished_reason", [None, "length"])
def test_get_response_warns_and_automatically_continues(unfinished_reason):
    context = ContextManager("system")
    context.add(Message.user("write it"))
    warnings = []
    responses = iter([
        (Message.assistant("partial "), unfinished_reason),
        (Message.assistant("answer"), "stop"),
    ])

    agent = _unfinished_agent(context, warnings)

    def call_api():
        message, finish_reason = next(responses)
        agent._last_finish_reason = finish_reason
        context.add(message)
        return message

    agent.call_api = call_api

    assert LLMAgent.get_response(agent) == "answer"
    assert len(warnings) == 1
    assert agent._last_turn_outcome == TurnOutcome.COMPLETED
    assert agent._last_error is None
    assert "automatically continuing (1/3)" in warnings[0]
    assert [message.text for message in context.messages] == [
        "write it", "partial ", "answer"
    ]


def test_get_response_continues_after_empty_stopped_response():
    """A "stop" round with no text and no tool call left the task mid-flight."""
    context = ContextManager("system")
    context.add(Message.user("keep going"))
    warnings = []
    responses = iter([
        (Message.assistant(content=None), "stop"),
        (Message.assistant("answer"), "stop"),
    ])

    agent = _unfinished_agent(context, warnings)

    def call_api():
        message, finish_reason = next(responses)
        agent._last_finish_reason = finish_reason
        context.add(message)
        return message

    agent.call_api = call_api

    assert LLMAgent.get_response(agent) == "answer"
    assert len(warnings) == 1
    assert "no text or tool call" in warnings[0]
    assert "automatically continuing (1/3)" in warnings[0]


def test_get_response_stops_after_repeated_empty_responses():
    context = ContextManager("system")
    context.add(Message.user("keep going"))
    warnings = []

    agent = _unfinished_agent(context, warnings)
    agent.MAX_AUTO_CONTINUES = 2

    def call_api():
        agent._last_finish_reason = "stop"
        message = Message.assistant("")
        context.add(message)
        return message

    agent.call_api = call_api

    assert LLMAgent.get_response(agent) is None
    assert "still unfinished after 2 automatic continuations" in warnings[-1]
    assert agent._last_turn_outcome == TurnOutcome.FAILED
    assert agent._last_error == warnings[-1]
    assert not agent._failure_reverts_prompt
    # Nothing in a contentless assistant turn reaches the next request, so none
    # of them may accumulate in the history that every later round re-sends.
    assert [message.role for message in context.messages] == ["user"]


def _unfinished_agent(context, warnings):
    agent = NS(
        console=NS(
            warn=lambda text: warnings.append(text),
            response=lambda text, **kwargs: None,
            debug=lambda text: None,
            error=lambda text: None,
        ),
        context=context,
        verbose=False,
        stream=False,
        _last_interrupted=False,
        MAX_AUTO_CONTINUES=3,
    )
    agent._resolve_unexecuted_tool_calls = (
        lambda message: LLMAgent._resolve_unexecuted_tool_calls(agent, message)
    )
    return agent


def test_truncated_tool_call_is_answered_so_history_stays_valid():
    """A cut-off tool call must not leave the turn unresolved.

    Providers reject an assistant message whose tool calls have no matching
    results, so an unanswered pair would fail every later request in the
    session rather than just this round.
    """
    context = ContextManager("system")
    context.add(Message.user("run it"))
    warnings = []
    agent = _unfinished_agent(context, warnings)

    def call_api():
        agent._last_finish_reason = "length"
        message = Message.assistant(
            content=None,
            tool_calls=[ToolCall("call-cut", "exec_command", '{"command": "ls -')],
        )
        context.add(message)
        return message

    agent.call_api = call_api

    assert LLMAgent.get_response(agent) is None
    assert "cannot automatically continue safely" in warnings[-1]
    assert agent._last_turn_outcome == TurnOutcome.FAILED
    assert agent._last_error == warnings[-1]
    assert not agent._failure_reverts_prompt
    assert [message.role for message in context.messages] == [
        "user", "assistant", "tool"
    ]
    result = context.messages[-1]
    assert result.tool_call_id == "call-cut"
    assert "never executed" in result.text


@pytest.mark.parametrize('has_tool_call', [False, True])
@pytest.mark.parametrize('text', ['', 'Partial response'])
def test_content_filtered_response_stops_without_executing_or_continuing(has_tool_call, text):
    from ene.providers.responses import response_result

    output = []
    if text:
        output.append({'type': 'message', 'content': [{'type': 'output_text', 'text': text}]})
    if has_tool_call:
        output.append({'type': 'function_call', 'call_id': 'call-filtered',
                       'name': 'exec_command', 'arguments': '{"command":"echo unsafe"}',
                       'status': 'incomplete'})
    result = response_result({
        'status': 'incomplete', 'incomplete_details': {'reason': 'content_filter'},
        'output': output,
    }, 'gpt-6-astra', 'openai-responses')
    context = ContextManager('system')
    context.add(Message.user('run it'))
    warnings = []
    agent = _unfinished_agent(context, warnings)
    calls = []

    def call_api():
        assert not calls, 'A filtered response must not be automatically continued'
        calls.append(True)
        agent._last_finish_reason = result.finish_reason
        context.add(result.message)
        return result.message

    agent.call_api = call_api
    agent.execute_tool_calls = lambda _: pytest.fail('Filtered tool call was executed')
    assert LLMAgent.get_response(agent) == (text or None)
    assert agent._last_turn_outcome == TurnOutcome.FAILED
    assert 'content filter' in agent._last_error
    assert result.message.provider_state is None
    if has_tool_call:
        assert context.messages[-1].tool_call_id == 'call-filtered'
        assert 'never executed' in context.messages[-1].text
    elif not text:
        assert [message.role for message in context.messages] == ['user']


def test_truncated_tool_call_without_an_id_withdraws_the_message():
    """A call cut off before its id cannot be answered, so it cannot stay."""
    context = ContextManager("system")
    context.add(Message.user("run it"))
    warnings = []
    agent = _unfinished_agent(context, warnings)

    def call_api():
        agent._last_finish_reason = "length"
        message = Message.assistant(
            content=None,
            tool_calls=[ToolCall("", "", "")],
        )
        context.add(message)
        return message

    agent.call_api = call_api

    assert LLMAgent.get_response(agent) is None
    assert [message.role for message in context.messages] == ["user"]


def test_empty_response_with_provider_state_is_kept_for_replay():
    """Provider state is what the continuation replays; dropping it loses the turn."""
    context = ContextManager("system")
    context.add(Message.user("keep going"))
    warnings = []
    agent = _unfinished_agent(context, warnings)
    responses = iter([
        (Message.assistant(content=None, provider_state={"openai-codex": {}}), "stop"),
        (Message.assistant("answer"), "stop"),
    ])

    def call_api():
        message, finish_reason = next(responses)
        agent._last_finish_reason = finish_reason
        context.add(message)
        return message

    agent.call_api = call_api

    assert LLMAgent.get_response(agent) == "answer"
    assert [message.role for message in context.messages] == [
        "user", "assistant", "assistant"
    ]


def _compaction_agent(token_readings):
    """Agent stub for :meth:`LLMAgent._run_compaction`, driven by token readings.

    Messages are bulky on purpose: the history has to reach past the kept
    recent slice *and* leave enough behind it to clear the yield bar, otherwise
    compaction is a no-op and never reaches the floor bookkeeping these tests
    are about.
    """
    console = _Console()
    console.system = lambda *args, **kwargs: None
    console.responses = []
    console.response = lambda text, **kwargs: console.responses.append(text)
    context = ContextManager("system prompt")
    for i in range(10):
        context.add(Message.user(f"request {i} " + "x" * 6_000))
        context.add(Message.assistant(f"reply {i} " + "y" * 6_000))
    readings = iter(token_readings)
    return NS(
        console=console,
        context=context,
        context_length=100_000,
        max_output_tokens=0,
        token_estimator=TokenEstimator(),
        cancellation=None,
        provider=NS(cancel=lambda: None),
        compaction_totals={"count": 0, "tokens_before": 0, "tokens_after": 0},
        _compaction_floor_tokens=None,
        _context_tokens=lambda: next(readings),
        _sync_skill_catalog=lambda: None,
        _snapshot_before_compaction=lambda: None,
        _save_compaction_transcript=lambda text: None,
        _summarize=lambda prompt: "## Goal\nsummary",
    )


def test_ineffective_compaction_sets_a_floor_against_repeating():
    agent = _compaction_agent([90_000, 89_000])

    assert LLMAgent._run_compaction(agent, "pressure") is True
    # Freed 1k of a 100k window, under the 10% yield bar: hold off until the
    # context has actually grown again.
    assert agent._compaction_floor_tokens == 99_000
    assert agent.compaction_totals["count"] == 1
    # The model-written handoff is shown like a model response.
    assert agent.console.responses == ["## Goal\nsummary"]


def test_effective_compaction_still_holds_off_the_next_one():
    """Even a good pass must not leave the marginal pass behind it unguarded."""
    agent = _compaction_agent([90_000, 40_000])
    agent._compaction_floor_tokens = 99_000

    assert LLMAgent._run_compaction(agent, "pressure") is True
    # Freed 50k, well past the yield bar — but the floor still moves to where
    # this pass landed, so the next one waits for 10% of real growth instead of
    # firing again on the very next tool result.
    assert agent._compaction_floor_tokens == 50_000


def test_compaction_is_skipped_while_the_floor_holds():
    context = ContextManager("system prompt")
    for i in range(6):
        context.add(Message.user("x" * 5_000))
        context.add(Message.assistant("y" * 5_000))

    compactions = []
    usage = ProviderUsage(prompt_tokens=10, completion_tokens=1, total_tokens=11)
    console = _Console()
    console.system = lambda *args, **kwargs: None

    agent = NS(
        console=console,
        context=context,
        _discover_model_limits=lambda: None,
        context_length=1_000,  # far below usage: compaction would normally fire
        compaction_ratio=None,
        token_estimator=TokenEstimator(),
        _compaction_floor_tokens=10**9,
        _run_compaction=lambda reason: compactions.append(reason) or True,
        model="test-model",
        max_output_tokens=100,
        INITIAL_BACKOFF=0.01,
        MAX_BACKOFF=0.02,
        verbose=False,
        round_id=1,
        _session_id=None,
        _isolated_turn_active=False,
        stream=False,
        tools=[],
        profile=NS(reasoning=None, supports_image_input=False),
        reasoning_effort="high",
        cancellation=None,
        _accumulate_usage=lambda value: None,
        _blocking_completion=lambda request: CompletionResult(
            Message.assistant("ok"), usage, "stop"
        ),
    )
    agent._context_tokens = lambda: agent.token_estimator.prompt_tokens(
        agent.context.total_chars
    )

    LLMAgent.call_api(agent)

    assert compactions == []


class _OverflowError(Exception):
    status_code = 400


def _overflow_agent(completion, compactions):
    console = _Console()
    console.system = lambda *args, **kwargs: None
    return NS(
        console=console,
        _interruptible_sleep=lambda seconds: None,
        context_length=0,
        _discover_model_limits=lambda: None,
        _context_length_override=0,
        model="test-model",
        max_output_tokens=1_000,
        INITIAL_BACKOFF=0.01,
        MAX_BACKOFF=0.02,
        verbose=False,
        round_id=1,
        _session_id=None,
        _isolated_turn_active=False,
        stream=False,
        tools=[],
        profile=NS(reasoning=None, supports_image_input=False),
        reasoning_effort="high",
        _blocking_completion=completion,
        cancellation=None,
        _accumulate_usage=lambda value: None,
        token_estimator=NS(observe=lambda *args: None),
        context=NS(add=lambda message: None, get=lambda **kwargs: []),
        _run_compaction=lambda reason: compactions.append(reason) or True,
    )


def test_context_overflow_compacts_and_retries_instead_of_failing():
    compactions = []
    calls = []
    usage = ProviderUsage(prompt_tokens=10, completion_tokens=1, total_tokens=11)

    def completion(request):
        calls.append(request)
        if len(calls) == 1:
            raise _OverflowError("maximum context length is 200000 tokens")
        return CompletionResult(Message.assistant("ok"), usage, "stop")

    message = LLMAgent.call_api(_overflow_agent(completion, compactions))

    assert compactions == ["Context overflow reported by the API"]
    assert len(calls) == 2
    assert message.text == "ok"


def test_context_overflow_recovery_is_attempted_only_once():
    compactions = []
    calls = []

    def completion(request):
        calls.append(request)
        raise _OverflowError("maximum context length is 200000 tokens")

    with pytest.raises(RuntimeError, match="API request rejected"):
        LLMAgent.call_api(_overflow_agent(completion, compactions))

    assert len(compactions) == 1
    assert len(calls) == 2


def test_rate_limit_mentioning_tokens_is_not_treated_as_overflow():
    """A retryable 429 must keep retrying, not trigger compaction."""
    compactions = []
    calls = []
    usage = ProviderUsage(prompt_tokens=10, completion_tokens=1, total_tokens=11)

    class _RateLimit(Exception):
        status_code = 429

    def completion(request):
        calls.append(request)
        if len(calls) == 1:
            raise _RateLimit("rate limit: too many tokens per minute")
        return CompletionResult(Message.assistant("ok"), usage, "stop")

    LLMAgent.call_api(_overflow_agent(completion, compactions))

    assert compactions == []
    assert len(calls) == 2


def test_stream_is_closed_when_consumption_is_cancelled(monkeypatch):
    class Stream:
        close_calls = 0

        def consume(self, **kwargs):
            return CompletionResult(
                Message.assistant("partial"), None, None
            )

        def close(self):
            self.close_calls += 1

    stream = Stream()
    provider = NS(open_stream=lambda request: stream, cancel=lambda: None)

    def interruptible(fn, cancellation, on_cancel=None):
        fn()
        raise RequestInterrupted()

    monkeypatch.setattr("ene.backend.run_interruptible", interruptible)
    agent = NS(
        console=_Console(),
        cancellation=None,
        show_thinking=False,
        _status_suffix=lambda: "",
        provider=provider,
    )

    request = NS(stream=True)
    with pytest.raises(RequestInterrupted):
        LLMAgent._stream_completion(agent, request)

    assert stream.close_calls == 1


def test_stream_status_remains_active_while_body_is_consumed(monkeypatch):
    state = {"thinking": False}

    class Thinking:
        def __enter__(self):
            state["thinking"] = True

        def __exit__(self, *args):
            state["thinking"] = False

    class Console(_Console):
        def thinking(self, **kwargs):
            return Thinking()

    class Stream:
        def consume(self, **kwargs):
            assert state["thinking"] is True
            return CompletionResult(
                Message.assistant("done"), None, "stop"
            )

        def close(self):
            pass

    monkeypatch.setattr(
        "ene.backend.run_interruptible",
        lambda fn, cancellation, on_cancel=None: fn(),
    )
    agent = NS(
        console=Console(),
        cancellation=None,
        show_thinking=False,
        _status_suffix=lambda: "",
        provider=NS(open_stream=lambda request: Stream(), cancel=lambda: None),
    )

    LLMAgent._stream_completion(agent, NS(stream=True))

    assert state["thinking"] is False


def test_stream_stamps_reply_and_reports_first_token(monkeypatch):
    from ene.ui import AgentConsole

    marks = []

    class Indicator:
        def __enter__(self):
            return self

        def __exit__(self, *args):
            pass

        def set_first_token(self):
            marks.append("indicator")

    class Console(AgentConsole):
        def thinking(self, **kwargs):
            return Indicator()

    class Stream:
        def consume(self, *, on_content, on_first_token, **kwargs):
            on_first_token()
            on_content("Hello\n")
            return CompletionResult(Message.assistant("Hello"), None, "stop")

        def close(self):
            pass

    monkeypatch.setattr(
        "ene.backend.run_interruptible",
        lambda fn, cancellation, on_cancel=None: fn(),
    )
    console = Console(render_terminal=False)
    agent = NS(
        console=console,
        cancellation=None,
        show_thinking=False,
        _status_suffix=lambda: "",
        _mark_first_token=lambda: marks.append("agent"),
        provider=NS(open_stream=lambda request: Stream(), cancel=lambda: None),
    )

    before = time.time()
    result = LLMAgent._stream_completion(agent, NS(stream=True))

    assert marks == ["agent", "indicator"]
    assert before <= result.message.created_at <= time.time()


@pytest.mark.parametrize("steer", [False, True])
def test_notifications_are_framed_by_rules(steer):
    printed = []
    broker = InputBroker(EventHub())
    broker.post_event("process 7 exited", "harness")
    agent = NS(
        input_broker=broker,
        _one_shot=False,
        tool_executor=NS(has_pending_notifications=lambda: False),
        context=ContextManager("system"),
        _maybe_announce_peers=lambda: printed.append("peers"),
        console=NS(
            rule=lambda: printed.append("rule"),
            user_input=lambda text, **kwargs: printed.append(kwargs["source"]),
        ),
    )

    assert LLMAgent._inject_inbox(agent, steer=steer) is True
    expected = ["rule", "inbox", "rule"] if steer else ["rule", "peers", "inbox", "rule"]
    assert printed == expected
    assert agent.context.messages[-1].is_inbox


def _tool_call_msg(name, args_json):
    return Message.assistant(
        content=None,
        tool_calls=[ToolCall("t1", name, args_json)],
    )


@pytest.mark.parametrize('status, text', [
    (400, 'content_length_limit: Request content length exceeded 32 MB limit.'),
    (413, 'Request rejected'),
])
def test_payload_overflow_without_images_compacts_once_then_fails(status, text):
    from ene.providers.types import ProviderError

    compactions = []
    calls = []

    def completion(request):
        calls.append(request)
        raise ProviderError(text, status_code=status)

    with pytest.raises(RuntimeError, match='HTTP body-size limit is separate'):
        LLMAgent.call_api(_overflow_agent(completion, compactions))
    assert compactions == ['Request byte limit reported by the API']
    assert len(calls) == 2


def test_payload_size_text_in_rate_limit_is_not_compacted():
    from ene.providers.types import ProviderError

    compactions = []
    calls = []

    def completion(request):
        calls.append(request)
        if len(calls) == 1:
            raise ProviderError('payload too large for rate limit', status_code=429)
        return CompletionResult(Message.assistant('ok'), ProviderUsage(10, 1, 11), 'stop')

    LLMAgent.call_api(_overflow_agent(completion, compactions))
    assert compactions == []
    assert len(calls) == 2
