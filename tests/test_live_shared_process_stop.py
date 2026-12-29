"""Scoped stop outcomes over a real worker attachment; no provider or subprocess needed."""

import threading
from concurrent.futures import ThreadPoolExecutor, TimeoutError
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from ene.backend.commands import AgentCommandsMixin
from ene.backend.subagents import SubagentManager, _SubagentRecord
from ene.hub import link as link_module
from ene.live import LiveError
from test_hub import FakeWorker


@pytest.fixture
def attached(tmp_path):
    fake = FakeWorker(workspace=str(tmp_path))
    worker = fake.worker
    agent = AgentCommandsMixin()
    agent.console = Mock()
    worker.agent = agent
    link = link_module.WorkerLink(fake.record, on_status=lambda _: None,
                                 on_event=lambda _: None, on_closed=lambda: None)
    epoch = worker._share_epoch
    try:
        link.attach(epoch)

        def request(kind, **fields):
            return link.request({"type": "share_action", "share_epoch": epoch,
                                 "action": {"type": kind, **fields}})

        yield worker, agent, request
    finally:
        link.detach()
        fake.close()


def test_delayed_stop_leaves_reader_free_and_replies_to_original_request(attached, monkeypatch):
    worker, agent, request = attached
    entered, release = threading.Event(), threading.Event()

    def stop(name, args, *, user_command):
        assert name == "stop_process" and args == {"process_id": "7"} and user_command
        entered.set()
        assert release.wait(5)
        return {"success": True, "status": "exited"}

    agent.tool_executor = SimpleNamespace(process_activity=lambda: [{"process_id": "7", "status": "running"}],
                                          execute=stop)
    monkeypatch.setattr(link_module, "REQUEST_TIMEOUT", 0.3)
    with ThreadPoolExecutor(1) as pool:
        finished = pool.submit(request, "process_stop", process_id="7")
        try:
            assert entered.wait(2)
            assert request("submit", text="next message")["ok"]
            assert worker.inputs.get_nowait().text == "next message"
            second = request("process_stop", process_id="7")
            assert not second["ok"] and "in progress" in second["error"]
            with pytest.raises(TimeoutError):
                finished.result(timeout=0.4)  # the ordinary RPC deadline elapsed, not the stop deadline
        finally:
            release.set()
        assert finished.result(2)["ok"]


def test_stop_timeout_does_not_release_the_identity_pin(attached, monkeypatch):
    worker, agent, request = attached
    release, entered, retired = threading.Event(), threading.Event(), threading.Event()

    def stop(*args, **kwargs):
        entered.set()
        assert release.wait(5)
        return {"success": True, "status": "exited"}

    agent.tool_executor = SimpleNamespace(process_activity=lambda: [{"process_id": "1", "status": "running"}],
                                          execute=stop)
    monkeypatch.setattr(link_module, "STOP_TIMEOUT", 0.15)
    worker.events.add_listener(lambda e: retired.set() if e.type == "share_boundary" else None)
    with ThreadPoolExecutor(1) as pool:
        try:
            with pytest.raises(LiveError, match="exit is not confirmed"):
                request("process_stop", process_id="1")
            assert entered.wait(1)
            transition = pool.submit(worker._invalidate_shares)
            assert retired.wait(1) and not transition.done()
        finally:
            release.set()
        transition.result(2)


@pytest.mark.parametrize("resume", [False, True], ids=["still-running", "successor-turn"])
def test_subagent_exit_and_turn_are_checked_at_effect(attached, monkeypatch, resume):
    worker, agent, request = attached
    manager = SubagentManager(agent)
    record = _SubagentRecord("a1", "child", "coder", "/", "", "", 1, running=True, turns=1)
    manager._records[record.agent_id] = record
    agent.tool_executor = SimpleNamespace(process_activity=manager.activity, subagents=manager,
                                          has_subagent=manager.has_agent, stop_subagent=manager.stop)
    original = worker._finish_process_stop
    entered, release = threading.Event(), threading.Event()

    def delayed(*args):
        entered.set()
        assert release.wait(5)
        original(*args)

    monkeypatch.setattr(worker, "_finish_process_stop", delayed)
    with ThreadPoolExecutor(1) as pool:
        finished = pool.submit(request, "process_stop", process_id="a1")
        try:
            assert entered.wait(2)
            if resume:
                # The same live subagent has moved on since the stop was admitted.
                with record.notify_lock, manager._lock:
                    record.turns += 1
        finally:
            release.set()
        verdict = finished.result(2)
    assert not verdict["ok"] and record.running
    if resume:
        assert "turn is no longer running" in verdict["error"] and not record.stop_requested
    else:
        assert "exit is not confirmed" in verdict["error"] and record.stop_requested
        agent.console.warn.assert_called_once_with(verdict["error"])
    agent.console.system.assert_not_called()
