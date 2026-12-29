import contextlib
import queue
import socket
import threading
import time
from types import SimpleNamespace

import pytest

from ene import live
from ene import cli as live_cli
from ene import live_worker
from ene.live_terminal import LiveTerminal
from ene.live_worker import Worker, _active_indicator, _replay_events
from ene.ui import ContextStatus
from ene.utils.io import CancellationToken, EventHub, InputBroker, PromptBroker


def test_validate_name_rejects_empty_and_control_characters():
    assert live.validate_name("  useful work  ") == "useful work"
    with pytest.raises(live.LiveError):
        live.validate_name("  ")
    with pytest.raises(live.LiveError):
        live.validate_name("bad\nname")


def test_framed_protocol_round_trip():
    left, right = socket.socketpair()
    try:
        live.send_frame(left, {"type": "event", "text": "héllo"})
        assert live.recv_frame(right) == {"type": "event", "text": "héllo"}
    finally:
        left.close()
        right.close()


def test_connect_keeps_bounded_timeout_after_acknowledgement(monkeypatch):
    class FakeSocket:
        def __init__(self):
            self.timeouts = []
            self.closed = False

        def settimeout(self, timeout):
            self.timeouts.append(timeout)

        def close(self):
            self.closed = True

    sock = FakeSocket()
    monkeypatch.setattr(socket, "create_connection", lambda *_args, **_kwargs: sock)
    monkeypatch.setattr(live, "send_frame", lambda *_args, **_kwargs: None)
    monkeypatch.setattr(live, "recv_frame", lambda _sock: {"ok": True})

    connected = live.connect({"port": 1234, "token": "secret"}, "status")

    assert connected is sock
    assert sock.timeouts == [live.REQUEST_TIMEOUT]
    assert not sock.closed


def test_connect_normalizes_transport_failure(monkeypatch):
    monkeypatch.setattr(
        socket,
        "create_connection",
        lambda *_args, **_kwargs: (_ for _ in ()).throw(ConnectionRefusedError()),
    )

    with pytest.raises(live.LiveError, match="Could not connect"):
        live.connect({"port": 1234}, "status")


def test_connect_marks_a_reserved_attachment_slot_as_busy(monkeypatch):
    """A busy slot is retryable; every other rejection is fatal."""
    class FakeSocket:
        def settimeout(self, _timeout):
            pass

        def close(self):
            pass

    reply = {}
    monkeypatch.setattr(socket, "create_connection", lambda *_args, **_kwargs: FakeSocket())
    monkeypatch.setattr(live, "send_frame", lambda *_args, **_kwargs: None)
    monkeypatch.setattr(live, "recv_frame", lambda _sock: reply)

    reply.update(ok=False, code="attached", error="Another terminal is already attached")
    with pytest.raises(live.LiveBusyError, match="already attached"):
        live.connect({"port": 1234, "token": "secret"}, "attach")

    reply.clear()
    reply.update(ok=False, error="Forbidden")
    with pytest.raises(live.LiveError) as rejected:
        live.connect({"port": 1234, "token": "secret"}, "attach")
    assert not isinstance(rejected.value, live.LiveBusyError)


def test_kill_session_waits_for_worker_process_exit(monkeypatch, tmp_path):
    class FakeSocket:
        def __enter__(self):
            return self

        def __exit__(self, *_args):
            pass

    record = {"runtime_id": "runtime", "pid": 123, "token": "secret"}
    monkeypatch.setattr(live, "LIVE_DIR", tmp_path / "live")
    monkeypatch.setattr(live, "REGISTRY_LOCK", tmp_path / "live" / ".lock")
    monkeypatch.setattr(live, "connect", lambda *_args, **_kwargs: FakeSocket())
    monkeypatch.setattr(live, "recv_frame", lambda _sock: {"type": "stopping"})
    waited = []
    monkeypatch.setattr(
        live,
        "process_exited",
        lambda pid, timeout: waited.append((pid, timeout)) or True,
    )

    live.kill_session(record)

    assert waited == [(123, live.STOP_TIMEOUT)]


def test_unlink_record_removes_worker_log(tmp_path):
    path = tmp_path / "runtime.json"
    log_path = path.with_suffix(".log")
    path.write_text("{}")
    log_path.write_text("startup output")

    live.unlink_record(path)

    assert not path.exists()
    assert not log_path.exists()


def test_list_records_keeps_stopping_worker_reserved(monkeypatch, tmp_path):
    monkeypatch.setattr(live, "LIVE_DIR", tmp_path / "live")
    monkeypatch.setattr(live, "REGISTRY_LOCK", tmp_path / "live" / ".lock")
    record = live.create_record(name="reserved", workspace=str(tmp_path), options={})
    live.update_record(
        record["runtime_id"], status="stopping", stopping_at=time.time()
    )
    monkeypatch.setattr(live, "probe", lambda _record: None)

    records = live.list_records()

    assert [item["name"] for item in records] == ["reserved"]
    assert live.record_path(record["runtime_id"]).exists()


def test_list_records_keeps_live_detached_worker_after_transient_probe_failure(
    monkeypatch, tmp_path
):
    monkeypatch.setattr(live, "LIVE_DIR", tmp_path / "live")
    monkeypatch.setattr(live, "REGISTRY_LOCK", tmp_path / "live" / ".lock")
    record = live.create_record(name="waiting", workspace=str(tmp_path), options={})
    record = live.update_record(record["runtime_id"], status="ready", pid=123)
    replies = iter([
        None,
        {"session": {"attached": False, "needs_attention": True}},
    ])
    monkeypatch.setattr(live, "probe", lambda _record: next(replies))
    monkeypatch.setattr(live, "process_exited", lambda _pid: False)

    first = live.list_records()
    current = live.read_record(live.record_path(record["runtime_id"]))

    assert [item["name"] for item in first] == ["waiting"]
    assert current is not None
    assert "unreachable_since" in current

    second = live.list_records()
    current = live.read_record(live.record_path(record["runtime_id"]))

    assert second[0]["needs_attention"] is True
    assert current is not None
    assert "unreachable_since" not in current


def test_list_records_reaps_unreachable_record_without_worker_pid(monkeypatch, tmp_path):
    monkeypatch.setattr(live, "LIVE_DIR", tmp_path / "live")
    monkeypatch.setattr(live, "REGISTRY_LOCK", tmp_path / "live" / ".lock")
    record = live.create_record(name="failed", workspace=str(tmp_path), options={})
    live.update_record(record["runtime_id"], status="ready", pid=0)
    monkeypatch.setattr(live, "probe", lambda _record: None)

    assert live.list_records() == []
    assert not live.record_path(record["runtime_id"]).exists()


def test_list_records_keeps_live_worker_unreachable_indefinitely(monkeypatch, tmp_path):
    monkeypatch.setattr(live, "LIVE_DIR", tmp_path / "live")
    monkeypatch.setattr(live, "REGISTRY_LOCK", tmp_path / "live" / ".lock")
    record = live.create_record(name="waiting", workspace=str(tmp_path), options={})
    live.update_record(
        record["runtime_id"],
        status="ready",
        pid=123,
        unreachable_since=time.time() - 24 * 60 * 60,
    )
    monkeypatch.setattr(live, "probe", lambda _record: None)
    monkeypatch.setattr(live, "process_exited", lambda _pid: False)

    records = live.list_records()

    assert [item["name"] for item in records] == ["waiting"]
    assert live.record_path(record["runtime_id"]).exists()


def test_live_worker_finish_waits_for_round_before_saving_and_closing():
    worker = Worker.__new__(Worker)
    calls = []
    release = threading.Event()
    agent_thread = threading.Thread(
        target=lambda: release.wait(), name="active-agent-round"
    )
    agent_thread.start()
    worker.agent = SimpleNamespace(
        _session_id="conversation",
        save_session=lambda session_id: calls.append(("save", session_id)),
        close=lambda: calls.append(("close", None)),
    )
    finishing = threading.Thread(target=worker._finish_agent, args=(agent_thread,))
    finishing.start()

    time.sleep(0.05)
    assert calls == []
    assert finishing.is_alive()

    release.set()
    finishing.join(timeout=1)
    agent_thread.join(timeout=1)

    assert calls == [("save", "conversation"), ("close", None)]
    assert not finishing.is_alive()


def test_live_worker_marks_record_stopping_before_closing_listener(monkeypatch):
    worker = Worker.__new__(Worker)
    worker.runtime_id = "runtime"
    worker.record = {"runtime_id": "runtime"}
    worker._shutdown_lock = threading.Lock()
    worker._shutdown_started = False
    worker.stop_event = threading.Event()
    worker.cancellation = SimpleNamespace(cancel=lambda: None)
    worker.prompts = SimpleNamespace(active=None)
    worker.agent = None
    worker.server = SimpleNamespace(close=lambda: closed.append(True))
    worker.connections_lock = threading.Lock()
    worker.connections = set()
    updates = []
    closed = []
    monkeypatch.setattr(
        live_worker,
        "update_record",
        lambda runtime_id, **changes: updates.append((runtime_id, changes))
        or worker.record | changes,
    )
    monkeypatch.setattr(worker, "_force_exit_after_timeout", lambda: None)

    worker._request_stop()

    assert updates[0][0] == "runtime"
    assert updates[0][1]["status"] == "stopping"
    assert closed == [True]


def test_event_hub_listeners_receive_events_and_can_be_removed():
    events = EventHub()
    received = []
    received_append = received.append
    events.add_listener(received_append)
    first = events.publish("system", text="one")
    events.remove_listener(received_append)
    events.publish("system", text="two")
    assert received == [first]


def test_event_hub_listener_delivery_follows_sequence_across_publishers():
    events = EventHub()
    received = []
    first_entered = threading.Event()
    release_first = threading.Event()

    def listener(event):
        if event.seq == 1:
            first_entered.set()
            assert release_first.wait(timeout=2)
        received.append(event.seq)

    events.add_listener(listener)
    first = threading.Thread(target=events.publish, args=("system",), kwargs={"text": "one"})
    second = threading.Thread(target=events.publish, args=("system",), kwargs={"text": "two"})
    first.start()
    assert first_entered.wait(timeout=2)
    second.start()
    time.sleep(0.05)
    assert received == []

    release_first.set()
    first.join(timeout=2)
    second.join(timeout=2)

    assert received == [1, 2]


def test_event_hub_listener_failure_does_not_break_publication():
    events = EventHub()
    received = []

    def fail(_event):
        raise OSError("disk full")

    events.add_listener(fail)
    events.add_listener(received.append)

    event = events.publish("system", text="still delivered")

    assert received == [event]
    assert events.snapshot() == [event]


def test_resolve_fuzzy_name_accepts_unique_prefix(monkeypatch):
    record = {"runtime_id": "runtime-id", "name": "test", "status": "ready"}
    monkeypatch.setattr(live, "list_records", lambda: [record])

    assert live.resolve("t", fuzzy_name=True) is record
    assert live.resolve("te", fuzzy_name=True) is record
    assert live.resolve("tes", fuzzy_name=True) is record


def test_resolve_fuzzy_name_rejects_ambiguous_prefix(monkeypatch):
    records = [
        {"runtime_id": "a" * 32, "name": "test", "status": "ready"},
        {"runtime_id": "b" * 32, "name": "team", "status": "ready"},
        {"runtime_id": "c" * 32, "name": "other", "status": "ready"},
    ]
    monkeypatch.setattr(live, "list_records", lambda: records)

    with pytest.raises(live.LiveError) as exc:
        live.resolve("te", fuzzy_name=True)

    assert str(exc.value) == (
        "Ambiguous live session: te\n"
        f"Use a full runtime ID from these matches:\n  {records[0]['runtime_id']}\n  {records[1]['runtime_id']}"
    )
    for record in records[:2]:
        assert live.resolve(record["name"], fuzzy_name=True) is record


@pytest.mark.parametrize("fuzzy_name", [False, True])
def test_resolve_ambiguous_id_prefix_lists_ids_not_uuid_shaped_names(monkeypatch, fuzzy_name):
    records = [
        {"runtime_id": "abc" + "1" * 29, "name": "e" * 32},
        {"runtime_id": "abc" + "2" * 29, "name": ""},
        {"runtime_id": "e" * 32, "name": "unrelated"},
    ]
    monkeypatch.setattr(live, "list_records", lambda: records)

    with pytest.raises(live.LiveError) as exc:
        live.resolve("abc", fuzzy_name=fuzzy_name)

    assert str(exc.value) == (
        "Ambiguous live session: abc\n"
        f"Use a full runtime ID from these matches:\n  {records[0]['runtime_id']}\n  {records[1]['runtime_id']}"
    )


def test_resolve_exact_name_wins_over_other_name_prefix(monkeypatch):
    exact = {"runtime_id": "first-id", "name": "test", "status": "ready"}
    records = [
        exact,
        {"runtime_id": "second-id", "name": "testing", "status": "ready"},
    ]
    monkeypatch.setattr(live, "list_records", lambda: records)

    assert live.resolve("test", fuzzy_name=True) is exact


def test_resolve_rejects_worker_that_is_still_starting(monkeypatch, tmp_path):
    monkeypatch.setattr(live, "LIVE_DIR", tmp_path / "live")
    monkeypatch.setattr(live, "REGISTRY_LOCK", tmp_path / "live" / ".lock")
    record = live.create_record(name="warming", workspace=str(tmp_path), options={})

    with pytest.raises(live.LiveError, match="still starting"):
        live.resolve(record["runtime_id"])


def test_duplicate_display_names_keep_distinct_runtime_addresses(monkeypatch, tmp_path):
    monkeypatch.setattr(live, "LIVE_DIR", tmp_path / "live")
    monkeypatch.setattr(live, "REGISTRY_LOCK", tmp_path / "live" / ".lock")
    first = live.create_record(name="same", workspace=str(tmp_path), options={})
    second = live.create_record(name="same", workspace=str(tmp_path), options={})
    assert first["runtime_id"] != second["runtime_id"]
    with pytest.raises(live.LiveError, match="Ambiguous"):
        live.resolve("same")


class _Buffer:
    def __init__(self):
        self.text = ""
        self.cursor_position = 0


class _App:
    def __init__(self):
        self.current_buffer = _Buffer()
        self.is_running = False


class _Terminal:
    def __init__(self):
        self.busy = None
        self.process_status = None
        self.app = _App()

    def set_busy(self, busy):
        self.busy = busy

    def set_process_status(self, status):
        self.process_status = status


class _Indicator:
    def __init__(self):
        self.entered = False
        self.exited = False

    def __enter__(self):
        self.entered = True
        return self

    def __exit__(self, *_):
        self.exited = True


class _Console:
    def __init__(self):
        self.thinking_args = None
        self.indicator = _Indicator()

    def thinking(self, **kwargs):
        self.thinking_args = kwargs
        return self.indicator


def test_live_worker_status_includes_prompt_opened_before_attach():
    events = EventHub()
    worker = Worker.__new__(Worker)
    worker.runtime_id = "runtime"
    worker.record = {"workspace": "/tmp", "created_at": 0}
    worker.terminal_attached = False
    worker.attachment_owner = ""
    worker.events = events
    worker.inputs = SimpleNamespace(submission=None)
    worker.prompts = PromptBroker(events)
    worker.cancellation = SimpleNamespace(operation_id=None)
    worker.agent = None
    result = []
    prompt_thread = threading.Thread(
        target=lambda: result.append(worker.prompts.ask("text", "Detached question"))
    )
    prompt_thread.start()
    deadline = time.monotonic() + 1
    while worker.prompts.active is None and time.monotonic() < deadline:
        time.sleep(0.01)

    status = worker._status()

    assert status["active_prompt"]["message"] == "Detached question"
    worker.prompts.cancel(status["active_prompt"]["id"])
    prompt_thread.join(timeout=1)


def test_prompt_cancelled_during_open_publishes_in_order(tmp_path, monkeypatch):
    worker = Worker({"runtime_id": "runtime", "token": "test", "workspace": str(tmp_path)})
    publish = worker.events.publish

    def cancel_before_open(event_type, **data):
        if event_type == "prompt_open":
            assert worker.prompts.cancel(data["id"], source="shutdown")
        return publish(event_type, **data)

    monkeypatch.setattr(worker.events, "publish", cancel_before_open)
    assert worker.prompts.ask("text", "question") is None
    assert [e.type for e in worker.events.snapshot()] == ["prompt_open", "prompt_resolved"]
    assert worker.events.snapshot()[-1].data["source"] == "shutdown"
    assert worker.prompts.active is None and worker._state == "done"


@pytest.mark.parametrize("cancel", [False, True])
def test_next_prompt_cannot_overtake_previous_resolution(tmp_path, monkeypatch, cancel):
    worker = Worker({"runtime_id": "runtime", "token": "test", "workspace": str(tmp_path)})
    broker = worker.prompts
    opened = queue.Queue()
    attempted = threading.Event()
    wait = broker._cond.wait
    publish = worker.events.publish

    def wait_for_slot(*args, **kwargs):
        attempted.set()
        return wait(*args, **kwargs)

    def publish_event(event_type, **data):
        if event_type == "prompt_resolved" and data["id"] == first_id:
            # Start a new question after the first answer wins but before
            # its resolution reaches the worker, terminal or Web observers.
            second.start()
            assert attempted.wait(3)
        event = publish(event_type, **data)
        if event_type == "prompt_open":
            opened.put(data["id"])
            if data["message"] == "second":
                attempted.set()
        return event

    monkeypatch.setattr(broker._cond, "wait", wait_for_slot)
    monkeypatch.setattr(worker.events, "publish", publish_event)
    first, second = (threading.Thread(target=broker.ask, args=("text", msg), daemon=True)
                     for msg in ("first", "second"))
    first.start()
    first_id = opened.get(timeout=3)
    assert broker.cancel(first_id) if cancel else broker.resolve(first_id, "answer")
    second_id = opened.get(timeout=3)
    try:
        assert worker._state == "input"
        assert [(e.type, e.data["id"]) for e in worker.events.snapshot()] == [
            ("prompt_open", first_id), ("prompt_resolved", first_id), ("prompt_open", second_id),
        ]
    finally:
        broker.cancel(second_id)
        first.join(timeout=3)
        second.join(timeout=3)


def test_live_worker_status_includes_current_active_indicator():
    worker = Worker({
        "runtime_id": "runtime",
        "token": "token",
        "workspace": "/tmp",
        "created_at": 0,
    })
    operation_id = worker.cancellation.begin("agent response")
    worker.events.publish(
        "thinking_start",
        label="Waiting for processes",
        suffix="",
        started_at=123.0,
    )
    worker.events.publish("thinking_update", suffix="still waiting")

    status = worker._status()

    assert status["operation_id"] == operation_id
    assert status["active_indicator"] == {
        "label": "Waiting for processes",
        "suffix": "still waiting",
        "started_at": 123.0,
    }


def test_live_worker_status_omits_stopped_active_indicator():
    worker = Worker({
        "runtime_id": "runtime",
        "token": "token",
        "workspace": "/tmp",
        "created_at": 0,
    })
    worker.cancellation.begin("agent response")
    worker.events.publish("thinking_start", label="Waiting for processes")
    worker.events.publish("thinking_stop")

    assert "active_indicator" not in worker._status()


def test_live_worker_status_includes_current_process_activity():
    worker = Worker.__new__(Worker)
    worker.runtime_id = "runtime"
    worker.record = {"workspace": "/tmp", "created_at": 0}
    worker.terminal_attached = False
    worker.attachment_owner = ""
    worker.inputs = SimpleNamespace(submission=None)
    worker.prompts = SimpleNamespace(active=None)
    worker.cancellation = SimpleNamespace(operation_id=None)
    worker.agent = SimpleNamespace(
        _session_id="session",
        _startup_details=lambda: {},
        _slash_command_help=lambda: {},
        INSTANT_COMMANDS=frozenset(),
        INSTANT_LISTING_COMMANDS=frozenset(),
        tool_executor=SimpleNamespace(
            process_counts=lambda: (1, 0),
            process_activity=lambda: [{
                "process_id": "1",
                "pid": 42,
                "label": "review parser",
                "command": "python review.py",
                "status": "running",
                "elapsed_seconds": 12,
                "last_line": "reading src/parse.py",
            }],
        ),
    )

    status = worker._status()

    assert status["process_status"] == (
        "1 running (⚙1) · 0 finished\n"
        "└ ⚙ 1 [review parser] (12s) reading src/parse.py"
    )
    assert status["processes"] == {
        "running": 1,
        "finished": 0,
        "processes": [{
            "process_id": "1",
            "label": "review parser",
            "command": "python review.py",
            "elapsed_seconds": 12.0,
            "last_line": "reading src/parse.py",
            "watching": False,
            "status": "running",
            "exit_code": None,
            "log_bytes": 0,
            "events_bytes": 0,
            "kind": "shell",
        }],
    }


def test_live_worker_waits_while_watchers_or_notifications_remain(monkeypatch):
    monkeypatch.setattr("ene.utils.io.INBOX_BATCH_SECONDS", 0)
    worker = Worker({"runtime_id": "runtime", "token": "token", "workspace": "/tmp"})

    worker.events.publish("background_status", watchers=0, background=1)
    status = worker._status()
    # Any running background process keeps the session out of "done".
    assert status["needs_attention"] is False
    assert worker._state == "waiting"
    assert (status["watchers"], status["background"]) == (0, 1)

    worker.events.publish("background_status", watchers=2, background=1)
    status = worker._status()
    assert status["needs_attention"] is False and status["watchers"] == 2
    assert worker._state == "waiting"

    # A delivered-but-unread notification still keeps the session waiting.
    worker.inputs.post_event("job finished", "process:1")
    worker.events.publish("background_status", watchers=0, background=0)
    assert worker._state == "waiting"
    worker.inputs.drain_events()
    assert worker._state == "done"
    assert worker._status()["needs_attention"] is True


def test_live_worker_status_tracks_state_transition_time(monkeypatch):
    timestamps = iter([10.0, 20.0, 30.0, 40.0])
    monkeypatch.setattr("ene.utils.io.time.time", lambda: next(timestamps))
    worker = Worker({
        "runtime_id": "runtime",
        "token": "token",
        "workspace": "/tmp",
        "created_at": 5.0,
    })

    assert worker._status()["state_changed_at"] == 5.0

    operation_id = worker.cancellation.begin("working")
    working = worker._status()
    assert working["busy"] is True
    assert working["state_changed_at"] == 10.0

    worker.inputs.submit("follow up")
    assert worker._status()["state_changed_at"] == 10.0

    worker.cancellation.finish(operation_id)
    waiting = worker._status()
    assert waiting["needs_attention"] is False
    assert waiting["state_changed_at"] == 30.0

    worker.inputs.withdraw()
    done = worker._status()
    assert done["needs_attention"] is True
    assert done["state_changed_at"] == 40.0


def test_live_worker_status_includes_pending_submission_and_operation_id():
    worker = Worker.__new__(Worker)
    worker.runtime_id = "runtime"
    worker.record = {"workspace": "/tmp", "created_at": 0}
    worker.terminal_attached = False
    worker.attachment_owner = ""
    worker.inputs = SimpleNamespace(submission=SimpleNamespace(
        id="pending-1",
        text="follow up",
        source="terminal",
        action_id=None,
        steer=False,
        ready_at_wall=None,
        appendable=True,
    ))
    worker.prompts = SimpleNamespace(active=None)
    worker.cancellation = SimpleNamespace(operation_id="operation-1")
    worker.agent = None

    status = worker._status()

    assert status["operation_id"] == "operation-1"
    assert status["busy"] is True
    assert status["pending"] == {
        "id": "pending-1",
        "text": "follow up",
        "source": "terminal",
        "action_id": None,
        "steer": False,
        "ready_at": None,
        "appendable": True,
    }


def test_live_worker_runs_instant_terminal_command_despite_pending_input():
    events = EventHub()
    inputs = InputBroker(events)
    queued = inputs.submit("follow up")
    dispatched = []
    worker = Worker.__new__(Worker)
    worker.inputs = inputs
    worker.agent = SimpleNamespace(
        is_instant_command=lambda text: text == "/context",
        console=SimpleNamespace(user_input=lambda *args, **kwargs: None),
        _run_command=dispatched.append,
    )

    worker._submit_attached("/context")

    assert dispatched == ["/context"]
    assert inputs.submission == queued


def test_live_worker_rejects_idle_only_command_while_working():
    from ene.backend.commands import AgentCommandsMixin

    events = EventHub()
    inputs = InputBroker(events)
    token = CancellationToken(events)
    worker = Worker.__new__(Worker)
    worker.inputs = inputs
    agent = type("Agent", (AgentCommandsMixin,), {})()
    agent.cancellation = token
    worker.agent = agent

    with token.operation("agent response"):
        with pytest.raises(ValueError, match="/tr is unavailable"):
            worker._submit_attached("/tr")
    assert inputs.submission is None

    worker._submit_attached("/tr en")
    assert inputs.submission.text == "/tr en"


def test_live_worker_detach_preserves_round_waiting_for_prompt_response():
    events = EventHub()
    worker = Worker.__new__(Worker)
    worker.runtime_id = "runtime"
    worker.record = {"workspace": "/tmp", "created_at": 0}
    worker.stop_event = threading.Event()
    worker.events = events
    worker.inputs = InputBroker(events)
    worker.prompts = PromptBroker(events)
    worker.cancellation = CancellationToken(events, worker.prompts)
    worker.terminal_attached = True
    worker.attachment_owner = "terminal"
    worker.agent = None

    result = []
    ask_thread = threading.Thread(
        target=lambda: result.append(worker.prompts.ask("text", "Need input"))
    )
    ask_thread.start()
    deadline = time.monotonic() + 1
    while worker.prompts.active is None and time.monotonic() < deadline:
        time.sleep(0.01)
    assert worker.prompts.active is not None

    left, right = socket.socketpair()
    serving = threading.Thread(target=worker._serve_terminal, args=(right,))
    serving.start()
    assert live.recv_frame(left)["session"]["active_prompt"]["message"] == "Need input"
    live.send_frame(left, {"type": "detach"})
    serving.join(timeout=1)

    assert not serving.is_alive()
    assert ask_thread.is_alive()
    assert worker.prompts.active is not None
    assert not worker.stop_event.is_set()

    worker.prompts.resolve(worker.prompts.active.id, "answer")
    ask_thread.join(timeout=1)
    left.close()
    right.close()
    assert result == ["answer"]


def test_live_worker_terminal_prompt_cancel_resolves_open_prompt():
    """A terminal that aborts its picker closes the worker's open prompt."""
    events = EventHub()
    worker = Worker.__new__(Worker)
    worker.runtime_id = "runtime"
    worker.record = {"workspace": "/tmp", "created_at": 0}
    worker.stop_event = threading.Event()
    worker.terminal_attached = False
    worker.attachment_owner = ""
    worker.events = events
    worker.inputs = SimpleNamespace(submission=None)
    worker.prompts = PromptBroker(events)
    worker.cancellation = SimpleNamespace(operation_id=None)
    worker.agent = None

    result = []
    ask_thread = threading.Thread(
        target=lambda: result.append(
            worker.prompts.ask("select", "Pick one", choices=["a", "b"])
        )
    )
    ask_thread.start()
    deadline = time.monotonic() + 1
    while worker.prompts.active is None and time.monotonic() < deadline:
        time.sleep(0.01)
    assert worker.prompts.active is not None
    prompt_id = worker.prompts.active.id

    left, right = socket.socketpair()
    server = threading.Thread(
        target=lambda: worker._serve_terminal(right, replay_history=False),
        daemon=True,
    )
    server.start()
    try:
        assert live.recv_frame(left)["type"] == "attached"
        live.send_frame(left, {"type": "prompt_cancel", "id": prompt_id})
        ask_thread.join(timeout=1)

        assert result == [None]
        assert worker.prompts.active is None
    finally:
        left.close()
        right.close()
        server.join(timeout=2)


def test_live_terminal_reports_reattach_command_when_session_detaches():
    client = LiveTerminal({})
    messages = []
    client.console = SimpleNamespace(system=messages.append)

    client._show_detached("my session")

    assert messages == [
        "Detached; the session is still running.",
        "reattach with: ene attach 'my session'",
    ]


def test_live_terminal_reports_resume_command_when_session_stops():
    client = LiveTerminal({})
    messages = []
    client.console = SimpleNamespace(system=messages.append)
    client.conversation_id = "conversation-123"

    client._show_session_stopped()

    assert messages == [
        "Session stopped.",
        "resume with ene resume conversation-123",
    ]


def test_live_terminal_updates_title_and_status_label_for_session_metadata():
    client = LiveTerminal({})
    names = []
    labels = []
    client.terminal = SimpleNamespace(
        set_title_name=names.append,
        set_session_label=labels.append,
        set_busy=lambda _busy: None,
    )
    client.operation_id = None
    client._render = lambda *_args: None

    client._event({
        "type": "session_meta",
        "data": {
            "name": "renamed",
            "title": "renamed",
            "conversation_id": "conversation-456",
        },
    })
    client._event({
        "type": "session_meta",
        "data": {"name": "", "title": "workspace"},
    })

    assert names == ["renamed", "workspace"]
    assert labels == ["renamed", "conversation-456"]
    client._event({
        "type": "session_meta",
        "data": {"name": "", "title": "workspace", "conversation_id": "conversation-789"},
    })
    assert labels[-1] == "conversation-789"
    assert client.conversation_id == "conversation-789"


def test_live_terminal_renders_structured_output_with_ansi_styles():
    client = LiveTerminal({})
    printed = []
    client.console = SimpleNamespace(
        print=lambda text, **kwargs: printed.append(("print", text, kwargs)),
        stream_output=lambda text, **kwargs: printed.append(("stream", text, kwargs)),
    )

    client._render_unlocked("output", {
        "text": "user tool",
        "ansi": "\x1b[1;33muser\x1b[0m \x1b[90mtool\x1b[0m",
    })

    assert printed == [(
        "stream", "\x1b[1;33muser\x1b[0m \x1b[90mtool\x1b[0m", {"dim": False},
    )]


def test_live_terminal_classifies_instant_commands_from_worker_metadata():
    client = LiveTerminal({})
    client.commands = {
        "context": "Show context",
        "compact": "Compact context",
        "name": "Show or set name",
    }
    client.instant_commands = {"context", "name"}
    client.instant_listing_commands = set()

    assert client._is_instant_command("/context")
    assert client._is_instant_command("/context 3")
    assert client._is_instant_command("/name")
    assert client._is_instant_command("/name new name")
    assert not client._is_instant_command("/compact")
    assert not client._is_instant_command("follow up")


@pytest.mark.parametrize(
    "pending, text, allowed",
    [
        ({"id": "p", "text": "first", "appendable": True}, "follow up", True),
        ({"id": "p", "text": "first", "appendable": True}, "/compact", False),
        ({"id": "p", "text": "first", "appendable": True}, "!ls", False),
        ({"id": "p", "text": "/compact", "appendable": False}, "follow up", False),
        ({"id": "p", "text": "later", "appendable": False}, "follow up", False),
        ({"id": "p", "text": "first", "appendable": False}, "/context", True),
    ],
)
def test_live_terminal_appends_plain_messages_to_pending(pending, text, allowed):
    client = LiveTerminal({})
    client.commands = {"context": "Show context", "compact": "Compact context"}
    client.instant_commands = {"context"}
    client.instant_listing_commands = set()
    client.pending = pending

    assert client._can_submit_while_pending(text) is allowed


def test_live_terminal_cancelled_remote_prompt_cancels_worker_prompt():
    client = LiveTerminal({})
    prompt = {
        "id": "prompt-1",
        "kind": "select",
        "message": "Pick a session to resume",
        "choices": ["a", "b"],
        "default": "",
    }
    client.prompt = prompt
    client.console = SimpleNamespace(select_terminal=lambda *_args, **_kwargs: None)
    sent = []
    client._send = sent.append

    client._answer_prompt(prompt)

    assert sent == [{"type": "prompt_cancel", "id": "prompt-1"}]
    assert client.prompt is None


def test_live_terminal_answers_prompt_replayed_before_editor_starts():
    events = EventHub()
    prompts = PromptBroker(events)
    result = []
    worker = threading.Thread(
        target=lambda: result.append(prompts.ask("text", "Detached question"))
    )
    worker.start()
    deadline = time.monotonic() + 1
    while prompts.active is None and time.monotonic() < deadline:
        time.sleep(0.01)
    assert prompts.active is not None

    client = LiveTerminal({})
    client.terminal = _Terminal()
    client.console = SimpleNamespace(ask_text_terminal=lambda *_args, **_kwargs: "answer")
    client._send = lambda message: prompts.resolve(
        str(message["id"]), str(message["answer"]), "terminal"
    )
    client._event({
        "type": "prompt_open",
        "data": {
            "id": prompts.active.id,
            "kind": "text",
            "message": "Detached question",
            "default": "",
        },
    })

    client._interrupt_pending()
    assert client.prompt is not None
    client._answer_prompt(client.prompt)
    worker.join(timeout=1)

    assert result == ["answer"]
    assert client.prompt is None


@pytest.mark.parametrize("name", ["my session", ""])
@pytest.mark.parametrize("peer_inbox", [True, False])
def test_live_terminal_hydrates_pending_and_operation_from_attach(monkeypatch, name, peer_inbox):
    class FakeSocket:
        def settimeout(self, _timeout):
            pass

        def sendall(self, _data):
            pass  # Heartbeat pings go nowhere in this test.

        def close(self):
            pass

    class FakeTerminal:
        def __init__(self, **_kwargs):
            self.app = SimpleNamespace(is_running=False)
            self.busy = []

        def set_runtime_state(self, **state):
            self.runtime_state = state

        def set_process_status(self, _status):
            pass

        def set_status(self, _status):
            pass

        def set_busy(self, busy):
            self.busy.append(busy)

        def close_title(self):
            self.title_closed = True

        def prompt(self, **_kwargs):
            assert client.stopped.wait(timeout=1)
            raise EOFError

    attached = {
        "type": "attached",
        "session": {
            "runtime_id": "a" * 32,
            "name": name,
            "conversation_id": "conversation-123",
            "workspace": "/tmp",
            "operation_id": "operation-1",
            "pending": {"id": "pending-1", "text": "follow up"},
        },
    }
    calls = 0

    def receive(_sock):
        nonlocal calls
        calls += 1
        if calls == 1:
            return attached
        raise EOFError

    terminal = FakeTerminal()
    monkeypatch.setattr("ene.live_terminal.connect", lambda *_args, **_options: FakeSocket())
    monkeypatch.setattr("ene.live_terminal.recv_frame", receive)
    # patch_stdout needs a real console, which pytest does not provide.
    monkeypatch.setattr(
        "ene.live_terminal.patch_stdout",
        lambda **_kwargs: contextlib.nullcontext(),
    )
    terminal_options = {}
    monkeypatch.setattr(
        "ene.live_terminal.TerminalInput",
        lambda **kwargs: terminal_options.update(kwargs) or terminal,
    )
    client = LiveTerminal({"runtime_id": "a" * 32, "peer_inbox": True, "peer_api": 2 if peer_inbox else None})
    client.console = SimpleNamespace(
        interactive_input=False,
        status_sink=None,
        system=lambda _text: None,
        warn=lambda _text: None,
    )

    result = client.run()

    assert result == ("disconnect", "")
    assert terminal_options["session_label"] == (name or "conversation-123")
    assert terminal_options["peer_runtime_id"] == ("a" * 32 if peer_inbox else "")
    assert client.operation_id == "operation-1"
    assert client.pending == {"id": "pending-1", "text": "follow up"}
    assert terminal.busy == [True]
    assert terminal.title_closed is True
    sent = []
    client._send = sent.append
    client._request = lambda message: sent.append(message) or {"ok": True}
    terminal.runtime_state["cancel"]()
    assert client._edit_pending() == "follow up"
    assert sent == [
        {"type": "cancel", "operation_id": "operation-1"},
        {"type": "withdraw_pending", "id": "pending-1"},
    ]


def test_live_terminal_normalizes_disconnect_during_attach(monkeypatch):
    class FakeSocket:
        def __init__(self):
            self.closed = False

        def close(self):
            self.closed = True

    sock = FakeSocket()
    monkeypatch.setattr("ene.live_terminal.connect", lambda *_args, **_kwargs: sock)
    monkeypatch.setattr(
        "ene.live_terminal.recv_frame",
        lambda _sock: (_ for _ in ()).throw(EOFError()),
    )
    client = LiveTerminal({})

    with pytest.raises(live.LiveError, match="Could not attach"):
        client.run()

    assert sock.closed


def test_live_terminal_keeps_pending_message_when_withdrawal_is_rejected():
    client = LiveTerminal({})
    pending = {"id": "pending-1", "text": "already running"}
    client.pending = pending
    warnings = []
    client.console = SimpleNamespace(warn=warnings.append)
    client._request = lambda _message: {
        "ok": False, "error": "Pending message is no longer available"
    }

    assert client._edit_pending() is None
    assert client.pending is pending
    assert warnings == ["Pending message is no longer available"]


def test_live_terminal_cancelled_switch_keeps_attachment():
    client = LiveTerminal({}, switch_picker=lambda: None)
    detached = []
    client._detach_from_worker = lambda: detached.append(True)

    assert client._select_switch() is False
    assert client.switch_record is None
    assert detached == []


def test_live_terminal_switch_forces_startup_panel_despite_replay():
    client = LiveTerminal({})
    panels = []
    client.console = SimpleNamespace(startup_panel=lambda **details: panels.append(details))
    client.force_startup_panel = True
    startup = {
        "model": "test",
        "context": "100K",
        "reasoning": "high",
        "persona": "coder",
        "skills": "1 available",
        "workspace": "/tmp/project",
    }

    client._show_attach_preamble({
        "startup": startup,
        "has_replay": True,
        "show_startup": False,
    })

    assert panels == [startup]


def test_live_terminal_regular_reattach_does_not_repeat_startup_panel():
    client = LiveTerminal({})
    panels = []
    client.console = SimpleNamespace(startup_panel=lambda **details: panels.append(details))

    client._show_attach_preamble({
        "startup": {"model": "test"},
        "has_replay": True,
        "show_startup": False,
    })

    assert panels == []


def test_live_terminal_new_failure_keeps_current_attachment():
    client = LiveTerminal(
        {}, new_session=lambda _name: (_ for _ in ()).throw(
            live.LiveError("A live session named 'taken' already exists")
        )
    )
    warnings = []
    detached = []
    client.console = SimpleNamespace(warn=warnings.append)
    client._detach_from_worker = lambda: detached.append(True)

    assert client._start_new("taken") is False
    assert client.new_record is None
    assert warnings == ["A live session named 'taken' already exists"]
    assert detached == []


@pytest.mark.parametrize(
    "command, name, fails",
    [
        ("/clear", "", False),
        ("/clear ignored-name", "", False),
        ("/clear", "", True),
        ("/new fresh", "fresh", False),
    ],
)
def test_live_terminal_replaces_session(monkeypatch, tmp_path, command, name, fails):
    actions = []
    warnings = []
    messages = []
    replacement = {"runtime_id": "replacement"}

    def start_new(requested_name):
        actions.append(("start", requested_name))
        if fails:
            raise live.LiveError("Could not start session")
        return replacement

    client = LiveTerminal({"workspace": str(tmp_path)}, new_session=start_new)
    client.console = SimpleNamespace(system=messages.append, warn=warnings.append)
    sock = SimpleNamespace(settimeout=lambda _: None, close=lambda: None)
    client._attach = lambda: sock
    client._read_loop = lambda: None
    client._ping_loop = lambda: None

    def send(message):
        actions.append((message["type"], ""))
        client.stopped.set()

    client._send = send
    terminal = _Terminal()
    terminal.set_runtime_state = lambda **_: None
    terminal.set_status = lambda _: None
    prompts = iter([command, "/detach"])
    terminal.prompt = lambda **_: next(prompts)
    monkeypatch.setattr("ene.live_terminal.TerminalInput", lambda **_: terminal)
    monkeypatch.setattr("ene.live_terminal.patch_stdout", lambda **_: contextlib.nullcontext())
    monkeypatch.setattr("ene.live_terminal.recv_frame", lambda _: {
        "session": {
            "name": "old-name",
            "conversation_id": "old-conversation",
            "operation_id": "active-round",
            "pending": {"id": "pending-1", "text": "queued message"},
        },
    })

    result = client.run()

    assert client._is_instant_command(command)
    assert "clear" in client.commands
    if fails:
        assert result == ("detach", "")
        assert client.new_record is None
        assert warnings == ["Could not start session"]
        assert actions == [("start", ""), ("detach", "")]
    else:
        assert result == ("new", name)
        assert client.new_record is replacement
        assert warnings == []
        closes = command.startswith("/clear")
        assert actions == [("start", name), ("kill" if closes else "detach", "")]
        assert ("Session stopped." in messages) is closes
        if closes:
            assert "resume with ene resume old-conversation" in messages


@pytest.mark.parametrize(
    ("method", "frame_type"),
    [("_stop_worker", "kill"), ("_detach_from_worker", "detach")],
)
def test_live_terminal_waits_for_worker_disconnect(method, frame_type):
    client = LiveTerminal({})
    sent = []
    finished = threading.Event()

    def disconnect():
        assert client.detaching.wait(timeout=1)
        time.sleep(0.02)
        client.stopped.set()
        finished.set()

    worker = threading.Thread(target=disconnect)
    worker.start()
    client._send = sent.append

    getattr(client, method)()
    worker.join(timeout=1)

    assert sent == [{"type": frame_type}]
    assert finished.is_set()


def test_live_terminal_interrupts_running_editor_when_connection_stops():
    client = LiveTerminal({})
    terminal = _Terminal()
    terminal.app.is_running = True
    terminal.app.loop = SimpleNamespace(call_soon_threadsafe=lambda callback: callback())
    terminal.app.exit = lambda **kwargs: setattr(terminal.app, "exception", kwargs["exception"])
    client.terminal = terminal
    client.stopped.set()

    client._interrupt_pending()

    assert terminal.app.exception is EOFError


def test_live_terminal_updates_idle_model_from_context_events():
    client = LiveTerminal({})
    statuses = []
    client.terminal = SimpleNamespace(
        set_context_status=statuses.append, set_busy=lambda _busy: None,
    )
    client._event({"type": "context_status", "data": {
        "context_tokens": 10, "context_limit": 100, "model": "deepseek-v4",
    }})
    assert statuses[-1].model == "deepseek-v4"
    assert statuses[-1].tokens == 10


def test_live_terminal_reconstructs_remote_status_bar():
    client = LiveTerminal({})
    client.terminal = _Terminal()
    client.console = _Console()

    client._event({
        "type": "thinking_start",
        "data": {
            "label": "Executing",
            "context_tokens": 25,
            "context_limit": 100,
            "input_tokens": 20,
            "output_tokens": 5,
            "cached_tokens": 16,
            "started_at": 0,
            "round_elapsed": 12,
        },
    })

    status = client.console.thinking_args["status_suffix"]
    assert isinstance(status, ContextStatus)
    assert status.fraction == 0.25
    assert status.cache_hit_ratio == 0.8
    assert client.console.thinking_args["label"] == "Executing"
    assert client.console.thinking_args["round_elapsed"] == 12
    assert client.console.indicator.entered

    client._event({"type": "thinking_stop", "data": {}})
    assert client.console.indicator.exited
    assert client.indicator is None

    client._event({"type": "process_status", "data": {"text": "1 process"}})
    assert client.terminal.process_status == "1 process"

    drafts = []
    client.terminal.restore_draft = drafts.append
    client._event({"type": "draft_set", "data": {"text": "restored prompt"}})
    assert drafts == ["restored prompt"]


def test_live_terminal_forwards_parallel_tool_call_id_and_label():
    seen = []
    client = LiveTerminal({})
    client.console = SimpleNamespace(
        tool=lambda text, **kwargs: seen.append(("tool", text, kwargs)),
        tool_result=lambda text, success, **kwargs: seen.append(("tool_result", text, success, kwargs)),
    )

    client._event({
        "type": "tool_start",
        "data": {
            "text": 'subagent "A"',
            "name": "subagent",
            "primary": '"A"',
            "qualifiers": ["explorer"],
            "call_id": "c1",
        },
    })
    client._event({
        "type": "tool_result",
        "data": {
            "text": "a1 · completed",
            "success": True,
            "call_id": "c1",
            "label": 'subagent "A"',
        },
    })

    assert seen == [
        ("tool", 'subagent "A"', {"name": "subagent", "primary": '"A"', "qualifiers": ["explorer"], "call_id": "c1"}),
        ("tool_result", "a1 · completed", True, {"call_id": "c1", "label": 'subagent "A"'}),
    ]


def test_live_worker_accepts_input_while_replay_is_still_sending(monkeypatch):
    left, right = socket.socketpair()
    worker = Worker.__new__(Worker)
    worker.events = EventHub()
    worker.events.publish("user_message", text="current")
    worker.events.publish("iteration_start", iteration=1)
    worker.stop_event = threading.Event()
    worker.inputs = InputBroker(worker.events)
    worker.prompts = PromptBroker(worker.events)
    worker.cancellation = CancellationToken(worker.events, worker.prompts)
    worker._status = lambda: {"runtime_id": "runtime"}
    replay_started = threading.Event()
    release_replay = threading.Event()
    real_send_frame = live.send_frame

    def delayed_send(sock, message):
        if message.get("type") == "event" and not replay_started.is_set():
            replay_started.set()
            assert release_replay.wait(timeout=1)
        real_send_frame(sock, message)

    monkeypatch.setattr("ene.live_worker.send_frame", delayed_send)
    serving = threading.Thread(target=worker._serve_terminal, args=(right,))
    serving.start()

    attached = live.recv_frame(left)
    assert attached["session"]["has_replay"] is True
    assert replay_started.wait(timeout=1)
    live.send_frame(left, {"type": "submit", "text": "typed during replay"})
    deadline = time.monotonic() + 1
    while worker.inputs.submission is None and time.monotonic() < deadline:
        time.sleep(0.01)

    assert worker.inputs.submission is not None
    assert worker.inputs.submission.text == "typed during replay"
    release_replay.set()
    live.recv_frame(left)
    live.send_frame(left, {"type": "detach"})
    serving.join(timeout=1)
    left.close()
    right.close()
    assert not serving.is_alive()


def test_live_worker_acknowledges_accepted_and_rejected_submissions():
    left, right = socket.socketpair()
    worker = Worker.__new__(Worker)
    worker.events = EventHub()
    worker.stop_event = threading.Event()
    worker.inputs = InputBroker(worker.events)
    worker.prompts = PromptBroker(worker.events)
    worker.cancellation = CancellationToken(worker.events, worker.prompts)
    worker._status = lambda: {"runtime_id": "runtime"}
    serving = threading.Thread(target=worker._serve_terminal, args=(right,))
    serving.start()

    live.recv_frame(left)  # attached
    live.send_frame(left, {
        "type": "submit", "request_id": "first", "text": "accepted"
    })

    def receive_result(request_id):
        while True:
            message = live.recv_frame(left)
            if (
                message.get("type") == "action_result"
                and message.get("request_id") == request_id
            ):
                return message

    assert receive_result("first")["ok"] is True
    live.send_frame(left, {
        "type": "submit", "request_id": "second", "text": "!rejected"
    })
    rejected = receive_result("second")
    assert rejected["ok"] is False
    assert "already pending" in rejected["error"]
    assert worker.inputs.submission.text == "accepted"
    live.send_frame(left, {
        "type": "submit", "request_id": "third", "text": "appended"
    })
    assert receive_result("third")["ok"] is True
    assert worker.inputs.submission.text == "accepted\n\nappended"

    live.send_frame(left, {"type": "detach"})
    serving.join(timeout=1)
    left.close()
    right.close()
    assert not serving.is_alive()


def test_live_worker_acknowledges_stale_pending_withdrawal():
    left, right = socket.socketpair()
    worker = Worker.__new__(Worker)
    worker.events = EventHub()
    worker.stop_event = threading.Event()
    worker.inputs = InputBroker(worker.events)
    worker.prompts = PromptBroker(worker.events)
    worker.cancellation = CancellationToken(worker.events, worker.prompts)
    worker._status = lambda: {"runtime_id": "runtime"}
    serving = threading.Thread(target=worker._serve_terminal, args=(right,))
    serving.start()

    live.recv_frame(left)  # attached
    live.send_frame(left, {
        "type": "withdraw_pending", "request_id": "withdraw", "id": "stale"
    })
    result = live.recv_frame(left)
    assert result == {
        "type": "action_result",
        "request_id": "withdraw",
        "ok": False,
        "error": "Pending message is no longer available",
    }

    live.send_frame(left, {"type": "detach"})
    serving.join(timeout=1)
    left.close()
    right.close()
    assert not serving.is_alive()


def test_live_worker_disconnects_attachment_when_event_backlog_fills(monkeypatch):
    left, right = socket.socketpair()
    worker = Worker.__new__(Worker)
    worker.events = EventHub()
    worker.events.publish("user_message", text="current")
    worker.events.publish("iteration_start", iteration=1)
    worker.stop_event = threading.Event()
    worker._status = lambda: {"runtime_id": "runtime"}
    replay_started = threading.Event()
    release_replay = threading.Event()
    real_send_frame = live.send_frame

    def delayed_send(sock, message):
        if message.get("type") == "event" and not replay_started.is_set():
            replay_started.set()
            assert release_replay.wait(timeout=1)
        real_send_frame(sock, message)

    monkeypatch.setattr(live_worker, "ATTACH_EVENT_QUEUE_SIZE", 2)
    monkeypatch.setattr("ene.live_worker.send_frame", delayed_send)
    serving = threading.Thread(target=worker._serve_terminal, args=(right,))
    serving.start()

    attached = live.recv_frame(left)
    assert attached["session"]["has_replay"] is True
    assert replay_started.wait(timeout=1)
    worker.events.publish("system", text="one")
    worker.events.publish("system", text="two")
    worker.events.publish("system", text="overflow")
    release_replay.set()
    serving.join(timeout=1)
    left.close()
    right.close()

    assert not serving.is_alive()


def test_live_worker_can_attach_without_replaying_history():
    left, right = socket.socketpair()
    worker = Worker.__new__(Worker)
    worker.events = EventHub()
    worker.events.publish("user_message", text="current")
    worker.stop_event = threading.Event()
    worker._status = lambda: {"runtime_id": "runtime"}
    serving = threading.Thread(
        target=worker._serve_terminal,
        args=(right,),
        kwargs={"replay_history": False},
    )
    serving.start()

    attached = live.recv_frame(left)
    live.send_frame(left, {"type": "detach"})
    serving.join(timeout=1)
    left.close()
    right.close()

    assert attached["session"]["has_replay"] is False
    assert attached["session"]["show_startup"] is False
    assert not serving.is_alive()


def test_live_worker_attach_keeps_direct_transcript_beyond_bounded_history():
    left, right = socket.socketpair()
    worker = Worker.__new__(Worker)
    worker.events = EventHub(max_events=2, keep_transcript=True)
    worker.events.publish("user_message", text="old question")
    worker.events.publish("assistant_message", text="old answer")
    worker.events.publish("tool_result", text="output 1")
    worker.events.publish("thinking", text="reasoning")
    worker.events.publish("tool_result", text="output 2")
    assert all(
        event.type not in {"user_message", "assistant_message"}
        for event in worker.events.snapshot()
    )
    worker.stop_event = threading.Event()
    worker._status = lambda: {"runtime_id": "runtime"}
    serving = threading.Thread(target=worker._serve_terminal, args=(right,))
    serving.start()

    live.recv_frame(left)  # attached
    replay = [live.recv_frame(left)["event"] for _ in range(3)]
    live.send_frame(left, {"type": "detach"})
    serving.join(timeout=1)
    left.close()
    right.close()

    assert [(event["type"], event["data"]["text"]) for event in replay] == [
        ("user_message", "old question"),
        ("assistant_message", "old answer"),
        ("system", "2 messages hidden"),
    ]
    assert not serving.is_alive()


def test_live_worker_attach_prefers_tracked_indicator_over_bounded_history():
    left, right = socket.socketpair()
    worker = Worker({
        "runtime_id": "runtime",
        "token": "token",
        "workspace": "/tmp",
        "created_at": 0,
    })
    worker.events = EventHub(max_events=2)
    worker.events.add_listener(worker._track_state)
    worker.cancellation.events = worker.events
    worker.cancellation.begin("agent response")
    worker.events.publish(
        "thinking_start", label="Waiting for processes", started_at=123.0
    )
    worker.events.publish("process_status", text="first update")
    worker.events.publish("process_status", text="second update")
    assert all(event.type != "thinking_start" for event in worker.events.snapshot())
    serving = threading.Thread(target=worker._serve_terminal, args=(right,))
    serving.start()

    attached = live.recv_frame(left)
    live.send_frame(left, {"type": "detach"})
    serving.join(timeout=1)
    left.close()
    right.close()

    assert attached["session"]["active_indicator"] == {
        "label": "Waiting for processes", "started_at": 123.0
    }
    assert not serving.is_alive()


def test_live_worker_attach_restores_only_current_active_indicator():
    left, right = socket.socketpair()
    worker = Worker.__new__(Worker)
    worker.events = EventHub()
    worker.events.publish("thinking_start", label="Old", started_at=1.0)
    worker.events.publish("thinking_stop")
    worker.events.publish("thinking_start", label="Executing", started_at=123.0)
    worker.stop_event = threading.Event()
    worker._status = lambda: {"runtime_id": "runtime", "operation_id": "operation"}
    serving = threading.Thread(target=worker._serve_terminal, args=(right,))
    serving.start()

    attached = live.recv_frame(left)
    live.send_frame(left, {"type": "detach"})
    serving.join(timeout=1)
    left.close()
    right.close()

    assert attached["session"]["active_indicator"] == {
        "label": "Executing", "started_at": 123.0
    }
    assert not serving.is_alive()


def _attached_worker(monkeypatch, sock, *, idle_timeout: float = 0.1):
    """Run _handle on an attached connection with the idle timeout shortened."""
    monkeypatch.setattr(live_worker, "TERMINAL_IDLE_TIMEOUT", idle_timeout)
    worker = Worker.__new__(Worker)
    worker.runtime_id = "runtime"
    worker.token = "token"
    worker.terminal_lock = threading.Lock()
    worker.terminal_attached = False
    worker.attachment_owner = ""
    worker.connections = set()
    worker.connections_lock = threading.Lock()
    worker.events = EventHub()
    worker.stop_event = threading.Event()
    worker._status = lambda: {"runtime_id": "runtime"}
    handling = threading.Thread(target=worker._handle, args=(sock,))
    handling.start()
    return worker, handling


def test_live_worker_releases_silent_attachment_without_stopping(monkeypatch):
    """A half-open attachment must free the session, never stop the agent."""
    left, right = socket.socketpair()
    worker, handling = _attached_worker(monkeypatch, right)

    live.send_frame(left, {"type": "attach", "token": "token"})
    assert live.recv_frame(left)["ok"] is True
    assert live.recv_frame(left)["type"] == "attached"
    assert worker.terminal_attached is True

    # A force-killed shell can leave the socket open with nothing ever arriving
    # on it. The worker must release the attachment (so the session is
    # attachable again) without setting the stop event (so the agent keeps
    # finishing its work). Deliberately no close(): that is the whole point.
    handling.join(timeout=2)

    assert not handling.is_alive()
    assert worker.terminal_attached is False
    assert not worker.stop_event.is_set()
    left.close()
    right.close()


def test_live_worker_abrupt_terminal_loss_detaches_without_stopping(monkeypatch):
    """Losing the terminal mid-work must detach the session, never stop it."""
    left, right = socket.socketpair()
    worker, handling = _attached_worker(monkeypatch, right)

    live.send_frame(left, {"type": "attach", "token": "token"})
    assert live.recv_frame(left)["ok"] is True
    assert live.recv_frame(left)["type"] == "attached"
    assert worker.terminal_attached is True

    # A closing shell drops its socket without sending detach.
    left.close()
    handling.join(timeout=2)

    assert not handling.is_alive()
    assert worker.terminal_attached is False
    assert not worker.stop_event.is_set()
    right.close()


def test_live_worker_rejects_a_second_attachment_as_retryable(monkeypatch):
    """A reserved slot is reported with the code a reattach can wait on."""
    left, right = socket.socketpair()
    worker, handling = _attached_worker(monkeypatch, right, idle_timeout=5.0)
    live.send_frame(left, {"type": "attach", "token": "token"})
    assert live.recv_frame(left)["ok"] is True
    assert live.recv_frame(left)["type"] == "attached"

    second_left, second_right = socket.socketpair()
    rejecting = threading.Thread(target=worker._handle, args=(second_right,))
    rejecting.start()
    live.send_frame(second_left, {"type": "attach", "token": "token"})
    reply = live.recv_frame(second_left)
    rejecting.join(timeout=2)

    assert reply == {
        "ok": False,
        "code": "attached",
        "owner": "terminal",
        "error": "Another terminal is already attached",
    }
    assert not rejecting.is_alive()
    assert worker.terminal_attached is True

    live.send_frame(left, {"type": "detach"})
    handling.join(timeout=2)
    assert worker.terminal_attached is False
    for sock in (left, right, second_left, second_right):
        sock.close()


def test_live_worker_drops_a_connection_that_never_identifies_itself(monkeypatch):
    """A client that dies before the handshake must not park a worker thread."""
    monkeypatch.setattr(live_worker, "REQUEST_TIMEOUT", 0.1)
    left, right = socket.socketpair()
    worker = Worker.__new__(Worker)
    worker.token = "token"
    worker.terminal_lock = threading.Lock()
    worker.terminal_attached = False
    worker.attachment_owner = ""
    worker.connections = set()
    worker.connections_lock = threading.Lock()
    handling = threading.Thread(target=worker._handle, args=(right,))
    handling.start()

    # Nothing is ever sent on the connection.
    handling.join(timeout=2)

    assert not handling.is_alive()
    assert worker.connections == set()
    assert worker.terminal_attached is False
    left.close()
    right.close()


def test_live_terminal_waits_for_a_killed_terminal_to_release_the_session(monkeypatch):
    """Reattaching inside the previous terminal's idle window must succeed."""
    monkeypatch.setattr("ene.live_terminal.ATTACH_RETRY_INTERVAL", 0.01)
    attempts = []
    attached = object()

    def fake_connect(_record, _kind, **_options):
        attempts.append(_kind)
        if len(attempts) < 3:
            raise live.LiveBusyError("Another terminal is already attached")
        return attached

    monkeypatch.setattr("ene.live_terminal.connect", fake_connect)
    client = LiveTerminal({})
    messages = []
    client.console = SimpleNamespace(system=messages.append)

    assert client._attach() is attached
    assert attempts == ["attach"] * 3
    assert len(messages) == 1  # announced once, not once per retry


def test_live_terminal_gives_up_on_a_session_that_stays_attached(monkeypatch):
    """A terminal that is genuinely attached elsewhere still reports the conflict."""
    monkeypatch.setattr("ene.live_terminal.ATTACH_RETRY_INTERVAL", 0.01)
    monkeypatch.setattr("ene.live_terminal.ATTACH_WAIT_TIMEOUT", 0.05)
    monkeypatch.setattr(
        "ene.live_terminal.connect",
        lambda *_args, **_options: (_ for _ in ()).throw(
            live.LiveBusyError("Another terminal is already attached")
        ),
    )
    client = LiveTerminal({})
    client.console = SimpleNamespace(system=lambda _text: None)

    with pytest.raises(live.LiveBusyError, match="already attached"):
        client._attach()


def test_live_terminal_refuses_a_web_owned_session_without_waiting(monkeypatch):
    """A web attachment is released by the user, so waiting it out is pointless."""
    monkeypatch.setattr("ene.live_terminal.ATTACH_RETRY_INTERVAL", 10)
    attempts = []

    def fake_connect(_record, _kind, **_options):
        attempts.append(_kind)
        raise live.LiveBusyError("This session is attached in the web UI", "web")

    monkeypatch.setattr("ene.live_terminal.connect", fake_connect)
    client = LiveTerminal({})
    client.console = SimpleNamespace(system=lambda _text: None)

    with pytest.raises(live.LiveBusyError, match="detach it there") as excinfo:
        client._attach()

    assert excinfo.value.owner == "web"
    assert attempts == ["attach"]  # no retry loop


def test_live_worker_keeps_attachment_alive_with_heartbeats(monkeypatch):
    """Live terminals that keep pinging must never be released as stale."""
    monkeypatch.setattr(live_worker, "TERMINAL_IDLE_TIMEOUT", 0.4)
    left, right = socket.socketpair()
    worker = Worker.__new__(Worker)
    worker.events = EventHub()
    worker.stop_event = threading.Event()
    worker._status = lambda: {"runtime_id": "runtime"}
    serving = threading.Thread(target=worker._serve_terminal, args=(right,))
    serving.start()

    live.recv_frame(left)  # attached
    for _ in range(6):
        live.send_frame(left, {"type": "ping"})
        time.sleep(0.05)
    assert serving.is_alive()

    live.send_frame(left, {"type": "detach"})
    serving.join(timeout=1)
    left.close()
    right.close()
    assert not serving.is_alive()


def test_live_terminal_pings_while_attached(monkeypatch):
    monkeypatch.setattr("ene.live_terminal.TERMINAL_PING_INTERVAL", 0.05)
    client = LiveTerminal.__new__(LiveTerminal)
    sent = []
    client._send = sent.append
    client.stopped = threading.Event()
    ping_thread = threading.Thread(target=client._ping_loop)
    ping_thread.start()
    deadline = time.monotonic() + 1
    while len(sent) < 2 and time.monotonic() < deadline:
        time.sleep(0.01)
    client.stopped.set()
    ping_thread.join(timeout=1)

    assert all(message == {"type": "ping"} for message in sent)
    assert len(sent) >= 2
    assert not ping_thread.is_alive()


def test_live_worker_replays_full_history_compactly_in_original_order():
    events = []
    seq = 0
    for turn in range(1, 13):
        for kind, data in [
            ("user_message", {"text": f"prompt {turn}"}),
            ("iteration_start", {"iteration": 1}),
            ("assistant_message", {"text": f"intermediate {turn}"}),
            ("tool_start", {"text": "read_file"}),
            ("tool_result", {"text": "many lines"}),
            ("warning", {"text": "historical warning"}),
            ("iteration_start", {"iteration": 2}),
            ("assistant_message", {"text": f"final {turn}"}),
        ]:
            seq += 1
            events.append({"seq": seq, "type": kind, "data": data})

    replay = _replay_events(events)

    assert replay[0]["data"]["text"] == "prompt 1"
    assert replay[1]["data"]["text"] == "intermediate 1"
    assert replay[2]["data"]["text"] == "3 messages hidden"
    assert replay[3]["data"]["text"] == "final 1"
    assert replay[-1]["data"]["text"] == "final 12"
    assert {event["type"] for event in replay} == {
        "system", "user_message", "assistant_message",
    }
    assert len(replay) == 48
    assert _replay_events([]) == []


def test_live_worker_replay_preserves_final_reply_when_bounded_history_lost_prompt():
    events = [
        {"seq": 101, "type": "tool_result", "data": {"text": "old result"}},
        {"seq": 102, "type": "assistant_message", "data": {"text": "tool call"}},
        {"seq": 103, "type": "tool_result", "data": {"text": "recent result"}},
        {"seq": 104, "type": "assistant_message", "data": {"text": "final answer"}},
    ]

    assert [event["data"]["text"] for event in _replay_events(events)] == [
        "1 message hidden", "tool call", "1 message hidden", "final answer"
    ]


def test_live_worker_replay_keeps_slash_commands_as_direct_user_messages():
    events = [
        {"type": "user_message", "data": {"text": "/usage"}},
        {"type": "system", "data": {"text": "usage"}},
        {"type": "user_message", "data": {"text": "question"}},
        {"type": "iteration_start", "data": {"iteration": 1}},
        {"type": "assistant_message", "data": {"text": "answer"}},
    ]

    assert [event["data"]["text"] for event in _replay_events(events)] == [
        "/usage", "1 message hidden", "question", "answer"
    ]


def test_live_worker_replay_starts_after_latest_timeline_reset():
    events = [
        {"type": "user_message", "data": {"text": "discarded"}},
        {"type": "iteration_start", "data": {"iteration": 1}},
        {"type": "assistant_message", "data": {"text": "old answer"}},
        {"type": "timeline_reset", "data": {}},
        {"type": "user_message", "data": {"text": "current", "source": "replay"}},
        {"type": "assistant_message", "data": {"text": "current answer"}},
    ]

    assert [event["data"]["text"] for event in _replay_events(events)] == [
        "current", "current answer"
    ]


def test_live_worker_replay_preserves_steering_and_final_response():
    events = [
        {"type": "user_message", "data": {"text": "question"}},
        {"type": "iteration_start", "data": {"iteration": 1}},
        {"type": "assistant_message", "data": {"text": "tool call"}},
        {"type": "tool_start", "data": {"text": "read_file"}},
        {"type": "tool_result", "data": {"text": "result"}},
        {"type": "user_message", "data": {"text": "steer", "steer": True}},
        {"type": "iteration_start", "data": {"iteration": 2}},
        {"type": "assistant_message", "data": {"text": "final answer"}},
    ]

    assert [event["data"]["text"] for event in _replay_events(events)] == [
        "question", "tool call", "2 messages hidden", "steer", "final answer"
    ]


def test_live_worker_replay_hydrates_active_stream_deltas():
    events = [
        {"type": "user_message", "data": {"text": "question"}},
        {"type": "iteration_start", "data": {"iteration": 1}},
        {"type": "thinking_delta", "data": {"text": "reasoning"}},
        {"type": "assistant_delta", "data": {"text": "partial answer"}},
    ]

    replay = _replay_events(events)

    assert [(event["type"], event["data"]["text"]) for event in replay] == [
        ("user_message", "question"),
        ("thinking_delta", "reasoning"),
        ("assistant_delta", "partial answer"),
    ]


def test_active_indicator_uses_latest_suffix_update():
    assert _active_indicator([
        {"type": "thinking_start", "data": {"label": "Batch", "suffix": "0/3"}},
        {"type": "thinking_update", "data": {"suffix": "1/3"}},
        {"type": "thinking_update", "data": {"suffix": "2/3"}},
    ]) == {"label": "Batch", "suffix": "2/3"}


def test_active_indicator_keeps_latest_output_rate():
    assert _active_indicator([
        {"type": "thinking_start", "data": {"label": "Working", "suffix": "ctx"}},
        {"type": "thinking_update", "data": {"tps": 12.5}},
        {"type": "thinking_update", "data": {"tps": 40.0}},
    ]) == {"label": "Working", "suffix": "ctx", "tps": 40.0}


def test_active_indicator_ignores_completed_historical_status():
    active = {"label": "Executing", "started_at": 123.0}
    assert _active_indicator([
        {"type": "thinking_start", "data": {"label": "Old"}},
        {"type": "thinking_stop", "data": {}},
        {"type": "thinking_start", "data": active},
    ]) == active
    assert _active_indicator([
        {"type": "thinking_start", "data": active},
        {"type": "thinking_stop", "data": {}},
    ]) is None


def test_live_worker_session_metadata_uses_switched_conversation_id(monkeypatch):
    worker = Worker.__new__(Worker)
    worker.runtime_id = "runtime"
    worker.record = {"name": "", "workspace": "/tmp/workspace"}
    worker.agent = SimpleNamespace(_session_id="old-conversation")
    events = []
    worker.events = SimpleNamespace(
        publish=lambda kind, **data: events.append((kind, data))
    )
    monkeypatch.setattr(
        live_worker,
        "update_identity",
        lambda _runtime_id, **changes: worker.record | changes,
    )

    # Identity callbacks run before the agent replaces its current session ID.
    worker._session_changed("new-conversation", "")

    assert events == [("session_meta", {
        "name": "",
        "title": "workspace",
        "conversation_id": "new-conversation",
    })]


def test_live_worker_records_model_switch(monkeypatch):
    worker = Worker.__new__(Worker)
    worker.runtime_id = "runtime"
    worker.record = {"model": "fast", "workspace": "/tmp/workspace"}
    events = []
    worker.events = SimpleNamespace(
        publish=lambda kind, **data: events.append((kind, data))
    )
    monkeypatch.setattr(
        live_worker,
        "update_record",
        lambda _runtime_id, **changes: worker.record | changes,
    )

    worker._model_changed("smart")

    assert worker.record["model"] == "smart"
    assert events == [("model_changed", {"model": "smart"})]


def test_live_worker_restores_saved_name_when_resuming(monkeypatch):
    worker = Worker.__new__(Worker)
    worker.runtime_id = "runtime"
    worker.record = {
        "name": "",
        "workspace": "/tmp/workspace",
        "options": {"resume": "conversation"},
    }
    worker._make_agent = lambda: SimpleNamespace(
        session_name="",
        model_alias="model",
        _session_id="conversation",
        load_session=lambda _session_id: setattr(worker.agent, "session_name", "saved name") or True,
        _initialize_chat_session=lambda _session_id: None,
        _refresh_slash_commands=lambda: None,
    )
    identities = []
    monkeypatch.setattr(
        live_worker,
        "update_identity",
        lambda runtime_id, **changes: identities.append((runtime_id, changes)) or worker.record | changes,
    )
    # Stop startup right after identity restoration, before the worker opens
    # its control listener.
    monkeypatch.setattr(
        live_worker,
        "update_record",
        lambda _runtime_id, **changes: (
            (_ for _ in ()).throw(RuntimeError("stop"))
            if "status" in changes
            else worker.record | changes
        ),
    )

    with pytest.raises(RuntimeError, match="stop"):
        worker.start()

    assert identities == [("runtime", {
        "name": "saved name",
        "workspace": "/tmp/workspace",
        "conversation_id": "conversation",
    })]
    assert worker.record["name"] == "saved name"


@pytest.mark.parametrize("fresh_worker", [True, False], ids=["slash-resume", "launch-resume"])
def test_resume_reaps_only_the_dead_conversation_owner(monkeypatch, tmp_path, fresh_worker):
    monkeypatch.setattr(live, "LIVE_DIR", tmp_path / "live")
    monkeypatch.setattr(live, "REGISTRY_LOCK", live.LIVE_DIR / ".lock")

    def dead_owner(workspace, conversation, pid):
        record = live.create_record(name="", workspace=str(workspace), options={})
        live.update_record(record["runtime_id"], status="ready", conversation_id=conversation, pid=pid)
        return live.record_path(record["runtime_id"])

    dead = dead_owner(tmp_path, "saved", 123)
    dead.with_suffix(".log").touch()
    other_tree = dead_owner(tmp_path / "other", "saved", 456)
    other_conversation = dead_owner(tmp_path, "other", 789)
    lock = live.FileLock(str(live.REGISTRY_LOCK))
    monkeypatch.setattr(live, "FileLock", lambda _: lock)
    monkeypatch.setattr(live, "probe", lambda _: pytest.fail("reservation made a network probe"))

    def exited(pid):
        assert lock.is_locked and pid == 123
        return True

    unlink = live.unlink_record

    def reap(path):
        assert lock.is_locked and path == dead
        unlink(path)

    monkeypatch.setattr(live, "process_exited", exited)
    monkeypatch.setattr(live, "unlink_record", reap)
    if fresh_worker:
        own = live.create_record(name="", workspace=str(tmp_path), options={})
        assert dead.exists()  # A fresh launch doesn't inspect or clean other conversations.
        result = live.update_identity(own["runtime_id"], name="", workspace=str(tmp_path), conversation_id="saved")
    else:
        monkeypatch.setattr(live, "launch_worker", lambda record, **_: record)
        result = live.start_session(name="", workspace=str(tmp_path), options={"resume": "saved"})

    assert live.read_record(live.record_path(result["runtime_id"]))["conversation_id"] == "saved"
    assert not dead.exists() and not dead.with_suffix(".log").exists()
    assert other_tree.exists() and other_conversation.exists()


@pytest.mark.parametrize(("status", "recent", "running", "reserved"), [
    ("ready", False, True, True),
    ("starting", True, False, True), ("stopping", True, False, True),
    ("starting", False, True, True), ("stopping", False, True, True),
    ("starting", False, False, False), ("stopping", False, False, False),
])
def test_resume_respects_worker_liveness_and_transition_grace(
    monkeypatch, tmp_path, status, recent, running, reserved,
):
    monkeypatch.setattr(live, "LIVE_DIR", tmp_path / "live")
    monkeypatch.setattr(live, "REGISTRY_LOCK", live.LIVE_DIR / ".lock")
    owner = live.create_record(name="", workspace=str(tmp_path), options={"resume": "saved"})
    at = time.time() if recent else 0
    live.update_record(owner["runtime_id"], status=status, pid=123 if running else 0,
                       created_at=at, stopping_at=at)
    monkeypatch.setattr(live, "probe", lambda _: pytest.fail("reservation made a network probe"))
    monkeypatch.setattr(live, "process_exited", lambda _: not running)
    if reserved:
        with pytest.raises(live.LiveError, match="already live"):
            live.create_record(name="", workspace=str(tmp_path), options={"resume": "saved"})
    else:
        live.create_record(name="", workspace=str(tmp_path), options={"resume": "saved"})
    assert live.record_path(owner["runtime_id"]).exists() == reserved


def test_update_identity_renames_and_rejects_live_conflicts(monkeypatch, tmp_path):
    monkeypatch.setattr(live, "LIVE_DIR", tmp_path / "live")
    monkeypatch.setattr(live, "REGISTRY_LOCK", tmp_path / "live" / ".lock")
    first = live.create_record(name="first", workspace=str(tmp_path), options={})
    second = live.create_record(name="second", workspace=str(tmp_path), options={})

    updated = live.update_identity(
        first["runtime_id"], name="renamed", workspace=str(tmp_path), conversation_id="one"
    )
    assert updated["name"] == "renamed"
    second = live.update_identity(
        second["runtime_id"], name="renamed", workspace=str(tmp_path), conversation_id="two"
    )
    assert second["name"] == updated["name"] and second["runtime_id"] != updated["runtime_id"]
    with pytest.raises(live.LiveError, match="already live"):
        live.update_identity(
            second["runtime_id"], name="other", workspace=str(tmp_path), conversation_id="one"
        )


@pytest.mark.parametrize('api_mode', ['chat_completions', 'responses'])
@pytest.mark.parametrize('alias', ['', 'gpt-6', 'gpt-6-astra'])
def test_worker_startup_resolves_model_and_forwards_api(monkeypatch, tmp_path, api_mode, alias):
    from ene.providers import OpenAIResponsesProvider

    monkeypatch.setattr(live_worker, 'conf', {'openai': {
        'gpt-6-astra': {'model': 'gpt-6-astra', 'api': api_mode},
    }})
    created = []

    def make_agent(**kwargs):
        from ene.providers import ProviderSettings, create_provider
        created.append(kwargs)
        return create_provider(kwargs['provider_name'], ProviderSettings(api=kwargs['api']))

    monkeypatch.setattr(live_worker, 'LLMAgent', make_agent)
    worker = Worker({'runtime_id': 'test', 'token': 'test', 'workspace': str(tmp_path),
                     'options': {'model': alias}})
    provider = worker._make_agent()
    assert isinstance(provider, OpenAIResponsesProvider) == (api_mode == 'responses')
    assert created[0]['model_alias'] == 'gpt-6-astra'
    assert created[0]['api'] == api_mode
    provider.close()


@pytest.mark.parametrize(('alias', 'error'), [
    ('gpt', "Ambiguous model 'gpt'. Matches: gpt-6-astra, gpt-5"),
    ('missing', "Model 'missing' not found"),
])
def test_worker_startup_rejects_unresolved_alias(monkeypatch, tmp_path, alias, error):
    monkeypatch.setattr(live_worker, 'conf', {'openai': {
        'gpt-6-astra': {}, 'gpt-5': {},
    }})
    monkeypatch.setattr(live_worker, 'LLMAgent', lambda **kwargs: pytest.fail('created agent'))
    worker = Worker({'runtime_id': 'test', 'token': 'test', 'workspace': str(tmp_path),
                     'options': {'model': alias}})
    with pytest.raises(live.LiveError, match=error):
        worker._make_agent()


def test_live_terminal_interrupted_new_session_keeps_current_attachment():
    def interrupted(_name):
        raise KeyboardInterrupt

    client = LiveTerminal({}, new_session=interrupted)
    warnings = []
    client.console = SimpleNamespace(warn=warnings.append)

    assert client._start_new("next") is False
    assert client.new_record is None
    assert warnings == ["New session cancelled."]


def test_live_terminal_interrupted_switch_picker_keeps_attachment():
    def interrupted():
        raise KeyboardInterrupt

    client = LiveTerminal({}, switch_picker=interrupted)

    assert client._select_switch() is False
    assert client.switch_record is None


def test_live_terminal_key_binding_send_failures_warn_instead_of_raising():
    client = LiveTerminal({})
    client.pending = {"id": "pending-1", "text": "queued"}
    warnings = []
    client.console = SimpleNamespace(warn=warnings.append)

    def lost(_message):
        raise live.LiveError("Connection to the live session was lost")

    client._send = lost
    client._request = lost

    client._cancel_operation()
    assert client._edit_pending() is None
    assert warnings == ["Connection to the live session was lost"] * 2
    assert client.pending == {"id": "pending-1", "text": "queued"}


def test_live_terminal_prompt_answer_survives_lost_connection():
    client = LiveTerminal({})
    prompt = {"id": "prompt-1", "kind": "text", "message": "Name?"}
    client.prompt = prompt
    client.console = SimpleNamespace(ask_text_terminal=lambda *_args, **_kwargs: "x")

    def lost(_message):
        raise live.LiveError("Connection to the live session was lost")

    client._send = lost
    client._answer_prompt(prompt)

    assert client.prompt is None


def test_live_worker_wait_readable_uses_selectors():
    left, right = socket.socketpair()
    try:
        assert live_worker._wait_readable(left, 0.01) is False
        right.sendall(b"x")
        assert live_worker._wait_readable(left, 1) is True
    finally:
        left.close()
        right.close()


def test_live_worker_stop_signal_uses_normal_stop_path():
    import signal

    worker = SimpleNamespace(stop_event=threading.Event())
    previous = signal.getsignal(signal.SIGTERM)
    previous_hup = signal.getsignal(signal.SIGHUP) if hasattr(signal, "SIGHUP") else None
    try:
        live_worker._install_stop_signals(worker)
        signal.raise_signal(signal.SIGTERM)
        assert worker.stop_event.is_set()
    finally:
        signal.signal(signal.SIGTERM, previous)
        if previous_hup is not None:
            signal.signal(signal.SIGHUP, previous_hup)


def test_live_worker_watchdog_waits_for_each_shutdown_phase(monkeypatch):
    worker = Worker.__new__(Worker)
    worker._shutdown_done = threading.Event()
    exits = []
    monkeypatch.setattr(live_worker, "SHUTDOWN_PHASE_TIMEOUT", 0.2)
    monkeypatch.setattr(live_worker.os, "_exit", exits.append)
    worker._extend_shutdown_deadline()
    watchdog = threading.Thread(target=worker._force_exit_after_timeout, daemon=True)
    watchdog.start()

    time.sleep(0.15)
    # The agent round settled, so cleanup gets a fresh phase.
    worker._extend_shutdown_deadline()
    time.sleep(0.15)
    assert exits == []

    watchdog.join(timeout=2)
    assert exits == [1]


def test_launch_worker_terminates_and_reaps_worker_that_never_starts(monkeypatch, tmp_path):
    monkeypatch.setattr(live, "LIVE_DIR", tmp_path / "live")
    monkeypatch.setattr(live, "REGISTRY_LOCK", tmp_path / "live" / ".lock")
    monkeypatch.setattr(live, "START_TIMEOUT", 0.1)
    record = live.create_record(name="", workspace=str(tmp_path), options={})
    exited = threading.Event()
    calls = []

    class Process:
        returncode = None

        def terminate(self):
            calls.append("terminate")
            exited.set()

        def wait(self):
            exited.wait(5)
            calls.append("wait")

    def popen(*args, stdout, **kwargs):
        stdout.write(b"slow import\n")
        return Process()

    monkeypatch.setattr(live.subprocess, "Popen", popen)

    with pytest.raises(live.LiveError, match="did not become ready") as excinfo:
        live.launch_worker(record)

    message = str(excinfo.value)
    assert "still starting Python and importing Ene" in message
    assert "slow import" in message
    assert wait_for(lambda: calls == ["terminate", "wait"])


def test_launch_worker_reports_early_exit_with_startup_output(monkeypatch, tmp_path):
    monkeypatch.setattr(live, "LIVE_DIR", tmp_path / "live")
    monkeypatch.setattr(live, "REGISTRY_LOCK", tmp_path / "live" / ".lock")
    record = live.create_record(name="", workspace=str(tmp_path), options={})

    class Process:
        returncode = 1

        def terminate(self):
            pass

        def wait(self):
            return 1

    def popen(*args, stdout, **kwargs):
        stdout.write(b"ModuleNotFoundError: No module named 'x'\n")
        return Process()

    monkeypatch.setattr(live.subprocess, "Popen", popen)

    with pytest.raises(live.LiveError, match=r"exited during startup \(exit code 1\)") as excinfo:
        live.launch_worker(record)

    assert "No module named 'x'" in str(excinfo.value)


def wait_for(predicate, timeout=2.0):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return True
        time.sleep(0.01)
    return predicate()


def test_atomic_write_creates_record_owner_only(monkeypatch, tmp_path):
    created_modes = []
    real_open = live.os.open

    def recording_open(path, flags, mode=0o777, *args, **kwargs):
        created_modes.append(mode)
        return real_open(path, flags, mode, *args, **kwargs)

    monkeypatch.setattr(live.os, "open", recording_open)
    path = tmp_path / "record.json"
    live._atomic_write(path, {"token": "secret"})

    assert created_modes == [0o600]
    assert live.read_record(path) == {"token": "secret"}


def _notify_worker():
    worker = Worker({"runtime_id": "a" * 32, "token": "secret", "conversation_id": "test"})
    worker.agent = SimpleNamespace(_session_id="test", _session_store=None)
    return worker


@pytest.mark.parametrize(
    "hello, accepted, source",
    [
        ({"text": "deploy finished", "source": "ci"}, True, "notify:ci"),
        ({"text": "ping"}, True, "notify"),
        ({"text": "  "}, False, None),
        ({"text": "ping", "token": "wrong"}, False, None),
    ],
)
def test_live_worker_queues_notify_requests(hello, accepted, source):
    worker = _notify_worker()
    left, right = socket.socketpair()
    live.send_frame(left, {"type": "notify", "token": "secret", **hello})
    worker._handle(right)

    assert live.recv_frame(left)["ok"] is accepted
    left.close()
    if accepted:
        events, _ = worker.inputs.drain_events()
        assert [(event.text, event.source) for event in events] == [(hello["text"], source)]
    else:
        assert worker.inputs.inbox_size == 0


def test_notify_session_sends_text_and_source(monkeypatch):
    sent = []

    @contextlib.contextmanager
    def connect(record, kind, **data):
        sent.append((record["runtime_id"], kind, data))
        yield None

    monkeypatch.setattr(live, "connect", connect)
    live.notify_session({"runtime_id": "r1"}, "build done", "ci")
    assert sent == [("r1", "notify", {"text": "build done", "source": "ci"})]


def test_live_worker_web_stop_terminates_the_managed_process(tmp_path):
    from ene.backend import LLMAgent, ToolExecutor

    events = EventHub()
    agent = LLMAgent.__new__(LLMAgent)
    agent.tool_executor = ToolExecutor(work_dir=str(tmp_path))
    agent.console = SimpleNamespace(
        system=lambda text: events.publish("system", text=text),
        warn=lambda text: events.publish("warning", text=text),
        print=lambda *args, **kwargs: None,
    )
    worker = Worker({"runtime_id": "runtime", "token": "test", "workspace": str(tmp_path)})
    worker.agent = agent
    started = agent.tool_executor.execute(
        "start_process", {"command": "python -c \"import time; time.sleep(60)\"", "label": "sleeper"}
    )
    try:
        worker._stop_process(started["process_id"])
        deadline = time.time() + 15
        while time.time() < deadline:
            status = agent.tool_executor.inspect_processes(started["process_id"])
            if status["processes"][0]["status"] == "exited":
                break
            time.sleep(0.05)
        assert status["processes"][0]["status"] == "exited"
        deadline = time.time() + 5
        while time.time() < deadline and not any(
            event.type == "system" and "Stopped process" in event.data["text"]
            for event in events.after(0)
        ):
            time.sleep(0.05)
        assert any(
            event.type == "system" and "Stopped process" in event.data["text"]
            for event in events.after(0)
        )
    finally:
        agent.tool_executor.shutdown_processes()


def test_live_terminal_stamps_relayed_messages_with_their_own_time():
    client = LiveTerminal({})
    calls = []
    client.console = SimpleNamespace(
        user_input=lambda text, **kwargs: calls.append(("user", text, kwargs)),
        response=lambda text, **kwargs: calls.append(("response", text, kwargs)),
        round_summary=lambda record: calls.append(("round", record["duration"], {})),
    )

    client._render_unlocked("user_message", {"text": "new", "created_at": 10.0}, 99.0)
    client._render_unlocked("user_message", {"text": "old", "created_at": None}, 99.0)
    # A worker that predates the field: fall back to the event time.
    client._render_unlocked("user_message", {"text": "legacy", "source": "inbox"}, 99.0)
    inbox_payload = {"events": [{"source": "notify:ci", "label": "[notify:ci]", "text": "a\nb"}], "dropped": []}
    client._render_unlocked(
        "user_message",
        {"text": "[notify:ci] a b", "source": "inbox", "inbox": inbox_payload, "created_at": 11.0},
        99.0,
    )
    client._render_unlocked("assistant_message", {"text": "reply", "created_at": 12.0}, 99.0)
    client._render_unlocked("round_stats", {"duration": 5.0}, 99.0)

    assert [(kind, text, kwargs.get("created_at")) for kind, text, kwargs in calls] == [
        ("user", "new", 10.0),
        ("user", "old", None),
        ("user", "legacy", 99.0),
        ("user", "[notify:ci] a b", 11.0),
        ("response", "reply", 12.0),
        ("round", 5.0, None),
    ]
    assert calls[2][2]["source"] == "inbox"
    assert calls[3][2]["inbox"] == inbox_payload


def test_forked_worker_places_its_draft_in_the_first_attached_editor():
    def attach() -> list[dict]:
        left, right = socket.socketpair()
        with left, right:
            left.settimeout(2)
            serving = threading.Thread(target=worker._serve_terminal, args=(right,))
            serving.start()
            try:
                assert live.recv_frame(left)["type"] == "attached"
                # A live event follows all replay frames. Detaching earlier can
                # cancel replay before the editor receives its draft.
                marker = worker.events.publish("system", text="after replay")
                events = []
                while True:
                    event = live.recv_frame(left)["event"]
                    if event["seq"] == marker.seq:
                        return events
                    events.append(event)
            finally:
                live.send_frame(left, {"type": "detach"})
                serving.join(timeout=2)

    worker = Worker.__new__(Worker)
    worker.events = EventHub(keep_transcript=True)
    worker.events.publish("user_message", text="earlier")
    worker.stop_event = threading.Event()
    worker._status = lambda: {"runtime_id": "runtime"}
    worker._initial_draft = "try another approach"

    first = attach()
    assert first[-1]["type"] == "draft_set"
    assert first[-1]["data"] == {"text": "try another approach"}
    assert all(event["type"] != "draft_set" for event in attach())


def test_fork_launch_inherits_session_options(monkeypatch):
    started = []

    def fake_start(*, name, workspace, options):
        started.append((name, workspace, options))
        return {"runtime_id": "r2"}

    monkeypatch.setattr("ene.live_worker.start_session", fake_start)
    worker = Worker.__new__(Worker)
    worker.events = EventHub()
    worker.record = {
        "workspace": "/work",
        "options": {"model": "fast", "persona": "", "stream": True, "resume": "old"},
    }
    worker._api_key = "secret"
    worker.agent = SimpleNamespace(model_alias="smart", reasoning_effort="low")

    assert worker._launch_fork("forked", "", "prompt") == "r2"
    assert worker._launch_fork("forked2", "alt", "") == "r2"

    _, workspace, options = started[0]
    assert workspace == "/work"
    assert options == {
        "model": "smart", "persona": "", "stream": True, "resume": "forked",
        "reasoning_effort": "low", "draft": "prompt", "api_key": "secret",
    }
    assert "draft" not in started[1][2]
    assert [event.type for event in worker.events.snapshot()] == [
        "session_forked", "session_forked",
    ]
    assert worker.events.snapshot()[0].data["runtime_id"] == "r2"


@pytest.mark.parametrize("operation_id,command,expected", [
    ("working", "/fork alternate", ["fork_choices", "fork_reply"]),
    ("working", "/fork --reply 12.5 alternate", ["fork_reply"]),
    (None, "/fork --reply 12.5 alternate", ["fork_reply"]),
    (None, "/fork alternate", ["submit"]),
])
def test_terminal_fork_switches_foreground(monkeypatch, tmp_path, operation_id, command, expected):
    client = LiveTerminal({"workspace": str(tmp_path)})
    terminal = _Terminal()
    terminal.set_runtime_state = lambda **_: None
    terminal.set_status = lambda _: None
    commands = iter([command])
    terminal.prompt = lambda **_: next(commands)
    client._attach = lambda: SimpleNamespace(settimeout=lambda _: None, close=lambda: None)
    client._read_loop = client._ping_loop = lambda: None
    sent = []
    client._detach_from_worker = lambda: sent.append("detach")
    terminal.clear_screen = lambda: sent.append("clear_screen")
    client.console = SimpleNamespace(
        system=lambda _: None, select_terminal=lambda message, labels: labels[1],
    )
    child = {"runtime_id": "child"}
    monkeypatch.setattr("ene.live_terminal.resolve", {"child": child}.__getitem__)
    monkeypatch.setattr("ene.live_terminal.TerminalInput", lambda **_: terminal)
    monkeypatch.setattr("ene.live_terminal.patch_stdout", lambda **_: contextlib.nullcontext())
    monkeypatch.setattr("ene.live_terminal.recv_frame", lambda _: {"session": {"operation_id": operation_id}})

    def request(action):
        sent.append(action["type"])
        if action["type"] == "fork_choices":
            return {"ok": True, "choices": [
                {"created_at": ts, "label": "Same preview"} for ts in (16, 12.5)
            ]}
        if action["type"] == "submit":
            assert action["text"] == command
            client._event({"type": "session_forked", "data": {"runtime_id": "child"}})
        else:
            assert action == {"type": "fork_reply", "created_at": 12.5, "name": "alternate"}
        return {"ok": True, **child}

    client._request = request
    assert client.run() == ("switch", "")
    assert client.switch_record is child
    assert sent == [*expected, "detach", "clear_screen"]
    assert client._can_submit_while_pending(command)


def test_cancelled_or_empty_local_fork_picker_keeps_parent():
    client = LiveTerminal({})
    seen = []
    client.console = SimpleNamespace(system=lambda _: None, select_terminal=lambda *_: None)
    for choices in ([], [{"label": "answer", "created_at": 12.5}]):
        def request(action):
            seen.append(action)
            return {"ok": True, "choices": choices}
        client._request = request
        client._fork_completed("")
    assert seen == [{"type": "fork_choices"}] * 2
    assert client.fork_runtime_id is None


def test_attached_fork_actions_are_scoped_and_never_submit(monkeypatch):
    worker = Worker.__new__(Worker)
    worker.stop_event = threading.Event()
    worker.events = EventHub()
    worker._status = lambda: {"operation_id": "parent-op"}
    choices = [{"created_at": 12.5, "label": "first answer"}]
    worker.record = {"workspace": "/work"}
    worker.agent = SimpleNamespace(
        fork_choices=lambda: choices, model_alias="fast", reasoning_effort="low",
    )

    def fork_reply(created_at, name):
        if created_at != 12.5:
            raise ValueError("stale reply")
        assert name == "child name"
        return worker._launch_fork("child-conversation", name, "", announce=False)

    worker.agent.fork_reply = fork_reply
    monkeypatch.setattr(live_worker, "start_session", lambda **kwargs: {"runtime_id": "child-id"})
    left, right = socket.socketpair()
    with left, right:
        left.settimeout(2)
        serving = threading.Thread(target=worker._serve_terminal, args=(right,))
        serving.start()
        try:
            assert live.recv_frame(left)["session"]["operation_id"] == "parent-op"
            for i, (action, result) in enumerate([
                ({"type": "fork_choices"}, {"ok": True, "choices": choices}),
                ({"type": "fork_reply", "created_at": True}, {"ok": False, "error": "Invalid fork target or name."}),
                ({"type": "fork_reply", "created_at": 99}, {"ok": False, "error": "stale reply"}),
                ({"type": "fork_reply", "created_at": 12.5, "name": "child name"}, {"ok": True, "runtime_id": "child-id"}),
            ]):
                live.send_frame(left, {**action, "request_id": str(i)})
                assert live.recv_frame(left) == {"type": "action_result", "request_id": str(i), **result}
            assert not worker.events.snapshot()
        finally:
            live.send_frame(left, {"type": "detach"})
            serving.join(timeout=2)


def test_fork_in_flight_rejects_duplicate_and_discards_result_after_disconnect():
    worker = Worker.__new__(Worker)
    worker.events = EventHub()
    worker.stop_event = threading.Event()
    worker._status = lambda: {}
    started, release = threading.Event(), threading.Event()
    launches = []

    def fork_reply(at, name):
        launches.append(threading.current_thread())
        started.set()
        assert release.wait(5)
        return "child-id"

    worker.agent = SimpleNamespace(fork_reply=fork_reply)
    left, right = socket.socketpair()
    with left, right:
        left.settimeout(2)
        serving = threading.Thread(target=worker._serve_terminal, args=(right,))
        serving.start()
        try:
            live.recv_frame(left)
            action = {"type": "fork_reply", "created_at": 12.5}
            live.send_frame(left, {**action, "request_id": "first"})
            assert started.wait(2)
            live.send_frame(left, {**action, "request_id": "second"})
            assert live.recv_frame(left) == {
                "type": "action_result", "request_id": "second", "ok": False,
                "error": "A fork is already in progress.",
            }
            left.shutdown(socket.SHUT_WR)
            serving.join(2)
            assert not serving.is_alive()  # no wait for child startup to release the slot
        finally:
            release.set()
            for launch in launches:
                launch.join(2)
        assert len(launches) == 1 and not launches[0].is_alive()
        right.shutdown(socket.SHUT_WR)
        assert left.recv(1) == b""  # no late action_result


def test_live_worker_reports_an_open_choice_question_as_input_state():
    events = EventHub()
    worker = Worker.__new__(Worker)
    worker.runtime_id = "runtime"
    worker.record = {"workspace": "/tmp", "created_at": 0}
    worker.terminal_attached = False
    worker.attachment_owner = ""
    worker.events = events
    worker.inputs = SimpleNamespace(submission=None)
    worker.prompts = PromptBroker(events)
    worker.cancellation = SimpleNamespace(operation_id="op")
    worker.agent = None
    thread = threading.Thread(target=lambda: worker.prompts.ask(
        "choice", "Which?", options=[{"label": "A"}, {"label": "B"}], allow_other=True,
    ))
    thread.start()
    deadline = time.monotonic() + 1
    while worker.prompts.active is None and time.monotonic() < deadline:
        time.sleep(0.01)
    try:
        status = worker._status()
        assert status["awaiting_input"] is True
        assert status["needs_attention"] is True
        assert status["active_prompt"]["options"] == [{"label": "A"}, {"label": "B"}]
        assert status["active_prompt"]["allow_other"] is True
        assert Worker._derive_state(True, False, False, 0, prompt=True) == "input"
        assert live_cli._live_state({"busy": True, "awaiting_input": True}) == "input"
    finally:
        worker.prompts.cancel(worker.prompts.active.id)
        thread.join(timeout=1)


def test_live_terminal_answers_a_choice_prompt_and_shows_the_plan():
    from ene.utils.io import encode_choice_answer

    client = LiveTerminal({})
    client.terminal = _Terminal()
    asked = []

    def ask_choice(prompt):
        asked.append(prompt)
        return encode_choice_answer(["B"])

    plans = []
    client.terminal.set_plan = plans.append
    client.console = SimpleNamespace(ask_choice_terminal=ask_choice, plan_update=lambda *a, **k: None)
    sent = []
    client._send = sent.append
    prompt = {
        "id": "c1", "kind": "choice", "message": "Which?", "choices": [], "default": "",
        "options": [{"label": "A"}, {"label": "B"}, "junk"], "multiple": False,
    }
    client.prompt = prompt
    client._answer_prompt(prompt)
    assert [option["label"] for option in asked[0].options] == ["A", "B"]
    assert sent == [{"type": "prompt_response", "id": "c1", "answer": encode_choice_answer(["B"])}]

    plan = [{"step": "Fix", "status": "in_progress"}]
    client._event({"type": "plan_update", "data": {"plan": plan}})
    client._event({"type": "plan_update", "data": {"plan": "junk"}})
    assert plans == [plan, []]


def test_live_terminal_does_not_reprint_a_replayed_plan():
    client = LiveTerminal({})
    client.terminal = _Terminal()
    client.terminal.set_plan = lambda plan: None
    rendered = []
    client.console = SimpleNamespace(
        plan_update=lambda plan, explanation=None, *, replay=False: rendered.append(replay)
    )
    plan = [{"step": "Fix", "status": "in_progress"}]
    client._event({"type": "plan_update", "data": {"plan": plan, "replay": True}})
    client._event({"type": "plan_update", "data": {"plan": plan}})
    assert rendered == [True, False]
