"""Worker-side share protocol, exercised with local framed sockets and no provider."""

import queue
import socket
import threading
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from types import SimpleNamespace

import pytest

from ene import live, live_worker
from ene.utils.io import encode_choice_answer


@pytest.fixture
def worker(tmp_path, monkeypatch):
    w = live_worker.Worker({
        "runtime_id": "runtime", "token": "test", "workspace": str(tmp_path),
        "conversation_id": "first", "name": "First",
    })
    # Test the stop decision, not the registry, process watchdog or shutdown.
    monkeypatch.setattr(w, "_request_stop", w.stop_event.set)
    return w


@contextmanager
def channel(w, kind, **fields):
    client, server = socket.socketpair()
    with client:
        client.settimeout(3)
        thread = threading.Thread(target=w._handle, args=(server,), daemon=True)
        thread.start()
        try:
            live.send_frame(client, {"type": kind, "token": w.token, **fields})
            yield client, live.recv_frame(client)
        finally:
            client.close()
            thread.join(3)
            assert not thread.is_alive()


@contextmanager
def hub_channel(w):
    with channel(w, "share_attach", share_epoch=w._share_epoch, client="web") as (sock, reply):
        assert reply["ok"]
        status = live.recv_frame(sock)["session"]
        assert status["share_mutations_v1"] is True and status["share_epoch"] == w._share_epoch
        yield sock


def action(sock, epoch, kind, **fields):
    live.send_frame(sock, {
        "type": "share_action", "share_epoch": epoch, "request_id": "test-request",
        "action": {"type": kind, **fields},
    })
    while True:
        message = live.recv_frame(sock)
        if message["type"] == "action_result":
            assert message["request_id"] == "test-request"
            assert message["ok"] or message["error"]
            return message["ok"]


def test_lifecycle_requires_current_epoch_and_preserves_owner_slot(worker):
    epoch = worker._share_epoch
    with channel(worker, "status") as (sock, reply):
        assert reply["ok"] and live.recv_frame(sock)["session"]["share_mutations_v1"] is True
    for kind in ("share_attach", "share_end"):
        for fields in ({}, {"share_epoch": ""}, {"share_epoch": "retired"}):
            with channel(worker, kind, **fields) as (_, reply):
                assert not reply["ok"]
            assert not worker.terminal_attached and not worker.stop_event.is_set()
    with channel(worker, "attach", client="terminal") as (terminal, reply):
        assert reply["ok"] and live.recv_frame(terminal)["type"] == "attached"
        for kind in ("share_end", "share_attach"):
            with channel(worker, kind, share_epoch=epoch) as (_, rejected):
                assert not rejected["ok"]
        assert not action(terminal, epoch, "detach")
        assert worker.attachment_owner == "terminal" and not worker.stop_event.is_set()
    with channel(worker, "share_end", share_epoch=epoch) as (sock, reply):
        assert reply["ok"] and live.recv_frame(sock)["type"] == "stopping"
    assert worker.stop_event.is_set()


def test_shared_channel_acknowledges_only_current_actions(worker):
    old = worker._share_epoch
    with hub_channel(worker) as sock:
        for kind in ("fork_reply", "share_action", "kill", "custom"):
            assert not action(sock, old, kind)
        assert not action(sock, old, "submit", text="/exit")
        assert action(sock, old, "submit", text="first message", action_id="editor")
        pending = worker.inputs.submission
        assert (pending.text, pending.action_id, pending.share_epoch) == ("first message", "editor", old)
        assert not action(sock, "retired", "withdraw_pending", id=pending.id)
        assert worker.inputs.submission is pending
        assert action(sock, old, "withdraw_pending", id=pending.id)
        assert not action(sock, old, "withdraw_pending", id=pending.id)
        with worker._session_picker_guard():
            assert not action(sock, old, "submit", text="during picker")
        assert not action(sock, old, "detach") and worker.terminal_attached
        assert action(sock, worker._share_epoch, "detach")
        assert not worker.terminal_attached


def test_prompt_and_operation_verdicts_are_worker_authoritative(worker):
    epoch = worker._share_epoch
    with hub_channel(worker) as sock, ThreadPoolExecutor(1) as pool:
        for kind, resolution in [("select", "owner"), ("choice", "answer"), ("choice", "dismiss"), ("choice", "cancel")]:
            with worker.cancellation.operation("question") as op:
                opened = threading.Event()

                def observe(event):
                    if event.type == "prompt_open":
                        opened.set()

                worker.events.add_listener(observe)
                asked = pool.submit(worker.prompts.ask, kind, "Pick", choices=["A"], options=[{"label": "A"}])
                try:
                    assert opened.wait(2)
                    pid = worker.prompts.active.id
                    assert not action(sock, epoch, "prompt_cancel", id="previous")
                    if kind == "select":
                        assert not action(sock, epoch, "prompt_response", id=pid, answer="A")
                        assert not action(sock, epoch, "prompt_cancel", id=pid)
                        assert not action(sock, epoch, "cancel", operation_id=op)
                        assert not worker.cancellation.cancelled and worker.prompts.active.id == pid
                        assert worker.prompts.resolve(pid, "A")
                        assert asked.result(2) == "A"
                    elif resolution == "answer":
                        assert not action(sock, epoch, "prompt_response", id=pid, answer="invalid")
                        answer = encode_choice_answer(["A"])
                        assert action(sock, epoch, "prompt_response", id=pid, answer=answer)
                        assert asked.result(2) == answer
                    elif resolution == "dismiss":
                        assert action(sock, epoch, "prompt_cancel", id=pid)
                        assert asked.result(2) is None and not worker.cancellation.cancelled
                    else:
                        assert action(sock, epoch, "cancel", operation_id=op)
                        assert asked.result(2) is None and worker.cancellation.cancelled
                finally:
                    worker.events.remove_listener(observe)
                    if worker.prompts.active:
                        worker.prompts.cancel(worker.prompts.active.id)
        assert not action(sock, epoch, "cancel")  # idle


def test_generation_retirement_drops_input_before_adoption_and_preserves_owner_input(worker, monkeypatch):
    old = worker._share_epoch
    with hub_channel(worker) as sock:
        assert action(sock, old, "submit", text="/wait 1h later")
        previous = worker.inputs.submission
        with pytest.raises(ValueError):
            worker.inputs.submit("new owner message")
        worker._initial_draft, worker._draft_conversation = "fork point", "first"
        worker.agent = SimpleNamespace(_session_id="first", _session_store=SimpleNamespace(session_id="first"),
                                       session_name="First")
        monkeypatch.setattr(live_worker, "reserve_switch", lambda *a: None)
        monkeypatch.setattr(live_worker, "update_identity", lambda _, **kw: {**worker.record, **kw})
        with worker._session_switch_guard("second") as acquired:
            assert acquired and worker.inputs.submission is None
            assert not worker._share_epoch
            with pytest.raises(queue.Empty):
                worker.inputs.get_nowait(previous.id)
            worker.agent._session_id = worker.agent._session_store.session_id = "second"
            worker.agent.session_name = "Second"
            worker.events.publish("timeline_reset")
            worker.events.publish("user_message", text="restored")
        assert worker._initial_draft is None
        history = worker.events.snapshot()
        assert [e.type for e in history[-5:]] == ["share_boundary", "timeline_reset", "user_message", "session_meta", "share_ready"]
        assert history[-1].data == {"share_epoch": worker._share_epoch, "conversation_id": "second", "name": "Second"}
        assert old != worker._share_epoch
        worker.agent = None
        item = worker.inputs.submit("owner")
        assert not action(sock, old, "submit", text="old followup")
        assert not action(sock, worker._share_epoch, "submit", text="different binding")
        with worker._session_redraw_guard():
            worker.events.publish("timeline_reset")
            worker.events.publish("assistant_message", text="same conversation")
        assert worker.events.snapshot()[-1].type == "share_ready"
        assert worker.inputs.get_nowait().id == item.id


def test_shared_commands_only_consumed_by_serial_round_and_plain_steering_retires(worker):
    with hub_channel(worker) as sock:
        epoch = worker._share_epoch
        assert action(sock, epoch, "submit", text="/help")
        command = worker.inputs.submission
        with pytest.raises(queue.Empty):  # concurrent instant-command consumer
            worker.inputs.get_nowait(command.id)
        assert worker.inputs.get_nowait() is command
        assert action(sock, epoch, "submit", text="note")
        assert action(sock, epoch, "submit", text="followup")
        merged = worker.inputs.submission
        assert merged.text == "note\n\nfollowup" and merged.share_epoch == epoch
        with worker._session_picker_guard():
            with pytest.raises(queue.Empty):  # mid-round steering consumer
                worker.inputs.get_nowait(merged.id)
            assert not worker.inputs.pending
        assert worker._share_epoch not in ("", epoch)
        assert worker.events.snapshot()[-1].data["share_epoch"] == worker._share_epoch


def test_incomplete_redraw_leaves_sharing_closed(worker):
    with pytest.raises(RuntimeError, match="redraw interrupted"):
        with worker._session_redraw_guard():
            worker.events.publish("timeline_reset")
            raise RuntimeError("redraw interrupted")
    assert not worker._status()["share_epoch"]
    assert all(e.type != "share_ready" for e in worker.events.snapshot())


def test_end_reserves_stop_before_writing_acknowledgement(worker, monkeypatch):
    writing, release = threading.Event(), threading.Event()
    send = live_worker.send_frame

    def hold_end_ack(sock, frame):
        if frame == {"ok": True} and not writing.is_set():
            writing.set()
            assert release.wait(3)
        send(sock, frame)

    def end():
        with channel(worker, "share_end", share_epoch=worker._share_epoch) as (sock, reply):
            assert reply["ok"] and live.recv_frame(sock)["type"] == "stopping"

    monkeypatch.setattr(live_worker, "send_frame", hold_end_ack)
    with ThreadPoolExecutor(1) as pool:
        request = pool.submit(end)
        try:
            assert writing.wait(2)
            with channel(worker, "attach", client="terminal") as (_, reply):
                assert not reply["ok"] and not worker.terminal_attached
            worker.agent = SimpleNamespace(_session_id="first")
            with worker._session_switch_guard("second") as acquired:
                assert not acquired
        finally:
            release.set()
        request.result(3)
    assert worker.stop_event.is_set()


def test_shared_process_stop_reports_outcome_and_pins_transition(worker):
    epoch = worker._share_epoch
    entered, release, boundary = threading.Event(), threading.Event(), threading.Event()

    def stop(process_id, label):
        entered.set()
        assert release.wait(3)
        return {"ok": False, "error": "Process disappeared."}

    def observe(event):
        if event.type == "share_boundary":
            boundary.set()

    def redraw():
        with worker._session_redraw_guard():
            worker.events.publish("timeline_reset")

    with hub_channel(worker) as sock, ThreadPoolExecutor(2) as pool:
        worker.agent = SimpleNamespace(stop_managed_process=stop, tool_executor=SimpleNamespace(
            process_activity=lambda: [{"process_id": "p", "status": "running"}],
        ))
        worker.events.add_listener(observe)
        result = pool.submit(action, sock, epoch, "process_stop", process_id="p")
        try:
            assert entered.wait(2)
            transition = pool.submit(redraw)
            assert boundary.wait(2)  # slow stop never holds the generation lock
            assert not transition.done() and not worker._share_epoch
        finally:
            release.set()
        assert not result.result(2)
        transition.result(2)
        assert not action(sock, epoch, "process_stop", process_id="p")
