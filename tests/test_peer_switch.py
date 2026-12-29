"""In-process peer frames and an isolated registry; no listener or model calls."""

import os
import threading
from concurrent.futures import ThreadPoolExecutor
from types import SimpleNamespace

import pytest

from ene import backend, live, live_worker
from ene.messages import Message
from ene.ui import AgentConsole
from ene.utils.presence import WorkspacePresence


@pytest.fixture
def worker(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setattr("ene.utils.io.INBOX_BATCH_SECONDS", 0)
    monkeypatch.setattr(live_worker, "accepts_peer", lambda record, hello: True)
    monkeypatch.setattr(live_worker, "send_frame", lambda sock, frame: sock.replies.append(frame))
    monkeypatch.setattr(live_worker, "recv_frame", lambda sock: sock.body())
    monkeypatch.setattr(live_worker, "_wait_readable", lambda sock, timeout: True)
    monkeypatch.setattr(live, "LIVE_DIR", tmp_path / "live")
    monkeypatch.setattr(live, "REGISTRY_LOCK", live.LIVE_DIR / ".lock")
    worker = live_worker.Worker(live.create_record(name="", workspace=str(tmp_path), options={}))
    monkeypatch.setattr(live_worker, "sync_starred_metadata", lambda *a, **kw: None)
    provider = SimpleNamespace(context_length=lambda _: None, close=lambda: None, cancel=lambda: None)
    monkeypatch.setattr(backend, "create_provider", lambda *a, **kw: provider)
    agent = backend.LLMAgent(
        model="test", api_key="", provider_name="openai", base_url="", work_dir=str(tmp_path),
        console=AgentConsole(events=worker.events, render_terminal=False), events=worker.events,
        input_broker=worker.inputs, terminal_prompts=False,
    )
    try:
        agent._initialize_chat_session()
        worker.agent = agent
        agent._validate_session_name = live.validate_name
        agent._session_name_changed = worker._session_name_changed
        agent._session_switch_guard = worker._session_switch_guard
        worker.record = live.update_record(worker.runtime_id, conversation_id=agent._session_id,
                                           status="ready", pid=os.getpid())
        yield worker
    finally:
        agent.close()


def notify(worker, text, *, before_body=lambda: None):
    def body():
        before_body()
        return {"type": "peer_message", "text": text}

    sock = SimpleNamespace(body=body, replies=[], settimeout=lambda _: None)
    worker._handle_peer(sock, {"action": "notify", "sender_id": "b" * 32})
    return sock.replies[-1]["ok"]


def cli_notify(worker, text):
    class Frame:
        replies = []

        def body(self):
            return {"type": "notify", "token": worker.token, "text": text, "source": "ci"}

        def close(self):
            pass

    sock = Frame()
    worker._handle(sock)
    return sock.replies[-1]["ok"]


@pytest.mark.parametrize("command", ["restart", "resume"])
def test_switch_invalidates_open_hello_and_only_accepts_after_cleanup(worker, monkeypatch, command):
    agent = worker.agent
    old = agent._session_id
    if command == "restart":
        switch = agent._restart_session
    else:
        agent._restart_session()

        def switch():
            agent._cmd_resume(f"/resume {old}")
    outgoing = agent._session_id
    clear = worker.inputs.clear_events
    shutdown = agent.tool_executor.shutdown_processes

    def stop_producers(**kwargs):
        worker.inputs.post_event("last outgoing process event", "process:old")
        shutdown(**kwargs)

    def clear_during_switch():
        assert worker.record["conversation_id"] == outgoing != agent._session_id
        assert not notify(worker, "before clear")
        assert not cli_notify(worker, "before clear")
        assert clear() == 2
        assert worker._state == "done"
        assert not notify(worker, "after clear")
        assert not cli_notify(worker, "after clear")

    monkeypatch.setattr(agent.tool_executor, "shutdown_processes", stop_producers)
    monkeypatch.setattr(worker.inputs, "clear_events", clear_during_switch)
    assert notify(worker, "queued for outgoing session")
    assert worker._state == "waiting"
    assert not notify(worker, "late body for outgoing hello", before_body=switch)
    assert worker.record["conversation_id"] == agent._session_id != outgoing
    assert live.find_conversation(agent.work_dir, outgoing) is None
    assert live.find_conversation(agent.work_dir, agent._session_id)["runtime_id"] == worker.runtime_id
    assert notify(worker, "fresh hello")
    assert cli_notify(worker, "new CLI event")
    events, dropped = worker.inputs.drain_events()
    assert [e.text for e in events] == ["fresh hello", "new CLI event"] and not dropped
    assert events[-1].source == "notify:ci"


def test_resume_rollback_keeps_old_inbox_but_rejects_new_and_inflight_messages(worker, monkeypatch):
    agent = worker.agent
    target = agent._session_id
    agent._restart_session()
    original = agent._session_id
    assert notify(worker, "already queued")

    def fail_to_load(name, **kw):
        assert name == target
        assert worker.record["conversation_id"] == agent._session_id == original
        assert not notify(worker, "for the uncommitted target")
        return False

    monkeypatch.setattr(agent, "load_session", fail_to_load)
    assert not notify(worker, "pre-rollback hello", before_body=lambda: agent._cmd_resume(f"/resume {target}"))
    assert worker.record["conversation_id"] == agent._session_id == original
    assert notify(worker, "after rollback")
    assert [e.text for e in worker.inputs.drain_events()[0]] == ["already queued", "after rollback"]


@pytest.mark.parametrize("failure", ["claim", "shutdown"])
def test_restart_failure_preserves_outgoing_inbox_and_save_destination(worker, monkeypatch, failure):
    agent = worker.agent
    original = agent._session_id
    agent.context.add(Message.user("outgoing body"))
    assert notify(worker, "for the old session")

    def fail(*a, **kw):
        assert not notify(worker, "during failed switch")
        raise RuntimeError("restart failed")

    with monkeypatch.context() as patch:
        if failure == "shutdown":
            patch.setattr(agent.tool_executor, "shutdown_processes", fail)
        else:
            patch.setattr(live_worker, "reserve_switch", fail)
            patch.setattr(agent.tool_executor, "shutdown_processes", lambda **kw: pytest.fail("stopped old jobs"))
        with pytest.raises(RuntimeError, match="restart failed"):
            agent._restart_session()
    assert worker.inputs.inbox_size == 1 and worker._state == "waiting"
    assert notify(worker, "still in the original session")
    assert [e.text for e in worker.inputs.drain_events()[0]] == ["for the old session", "still in the original session"]
    assert worker.record["conversation_id"] == agent._session_id == agent._session_store.session_id == original
    assert_saved_body(agent, original, "outgoing body")
    assert list(agent._sessions_dir().glob("*/history.jsonl")) == [agent._session_store.history_path]


@pytest.mark.parametrize("command", ["resume", "restart"])
def test_handover_blocks_both_claims_and_attach_lookups_until_rollback(worker, monkeypatch, command):
    agent = worker.agent
    if command == "resume":
        target = agent._session_id
        agent._restart_session()
    else:
        target = "new-conversation"
        monkeypatch.setattr(agent, "_reserve_session_id", lambda: target)
    original = agent._session_id
    entered, release = threading.Event(), threading.Event()

    def fail(*args, **kwargs):
        entered.set()
        assert release.wait(5), "registry access blocked across the switch"
        raise RuntimeError("switch failed")

    lock = live.FileLock
    monkeypatch.setattr(live, "FileLock", lambda path: lock(path, timeout=1))
    monkeypatch.setattr(live, "launch_worker", lambda *a, **kw: pytest.fail("started a second writer"))
    contender = live.create_record(workspace=agent.work_dir, name="", options={})
    if command == "resume":
        monkeypatch.setattr(agent, "load_session", fail)
        args = (agent._cmd_resume, f"/resume {target}")
    else:
        shutdown = agent.tool_executor.shutdown_processes
        monkeypatch.setattr(agent.tool_executor, "shutdown_processes", lambda clear=False: fail() if clear else shutdown())
        args = (agent._restart_session,)
    with ThreadPoolExecutor(1) as executor:
        switch = executor.submit(*args)
        assert entered.wait(3)
        try:
            # Even a legacy *.json scanner sees both claims, but the destination
            # claim exposes neither a usable endpoint nor a worker credential.
            legacy = {r["conversation_id"]: r for r in map(live.read_record, live.LIVE_DIR.glob("*.json"))}
            assert legacy[original]["runtime_id"] == worker.runtime_id
            assert not legacy[target].get("port") and not legacy[target].get("token")
            assert len(list(live.record_paths())) == 2  # Only the two workers.
            for cid in (original, target):
                with pytest.raises(live.LiveError, match="switching"):
                    live.find_conversation(agent.work_dir, cid)
                with pytest.raises(live.LiveError, match="switching"):
                    live.start_session(name="", workspace=agent.work_dir, options={"resume": cid})
                with pytest.raises(live.LiveError, match="already live"):
                    live.create_record(name="", workspace=agent.work_dir, options={"resume": cid})
                with pytest.raises(live.LiveError, match="already live"):
                    live.update_identity(contender["runtime_id"], name="", workspace=agent.work_dir, conversation_id=cid)
        finally:
            release.set()
        with pytest.raises(RuntimeError, match="switch failed"):
            switch.result()
    assert agent._session_store.session_id == agent._session_id == original
    assert live.find_conversation(agent.work_dir, original)["runtime_id"] == worker.runtime_id
    assert live.find_conversation(agent.work_dir, target) is None


@pytest.mark.parametrize("pid", [True, "1", 1.5])
def test_malformed_pid_does_not_reserve_a_conversation(worker, monkeypatch, pid):
    workspace = worker.record["workspace"]
    stale = live.create_record(workspace=workspace, name="", options={"resume": "abandoned"})
    live.update_record(stale["runtime_id"], status="ready", pid=pid)
    monkeypatch.setattr(live, "process_exited", lambda _: pytest.fail("malformed PID reached the OS probe"))
    live.create_record(workspace=workspace, name="", options={"resume": "abandoned"})
    assert not live.record_path(stale["runtime_id"]).exists()


def assert_saved_body(agent, session_id, expected):
    parent = agent._session_revision_id
    agent.context.add(Message.user("after failure"))
    path = agent.save_session(agent._session_id)
    stored = agent._session_store_for(session_id)
    assert path == stored.history_path
    assert stored.head_id == agent._session_revision_id
    assert stored.revisions[stored.head_id]["parentId"] == parent
    assert [m.text for m in stored.materialize()["messages"]] == [expected, "after failure"]


@pytest.mark.parametrize("failure", ["reset_skill_tools", "_sync_plan", "shutdown_processes"])
def test_resume_failure_does_not_save_messages_to_the_other_store(worker, monkeypatch, failure):
    agent = worker.agent
    target = agent._session_id
    agent.context.add(Message.user("target history"))
    agent._restart_session()
    original = agent._session_id
    agent.context.add(Message.user("outgoing history"))
    assert notify(worker, "outgoing inbox")

    def fail(*a, **kw):
        raise RuntimeError("restore failed")

    with monkeypatch.context() as patch:
        patch.setattr(agent if failure == "_sync_plan" else agent.tool_executor, failure, fail)
        with pytest.raises(RuntimeError, match="restore failed"):
            agent._cmd_resume(f"/resume {target}")
    # Teardown failure precedes adoption; later errors keep the target's body
    # and store together rather than rolling back just the advertised ID.
    session_id = original if failure == "reset_skill_tools" else target
    assert worker.record["conversation_id"] == agent._session_id == agent._session_store.session_id == session_id
    assert agent.changes.session_id == session_id
    assert [e.text for e in worker.inputs.drain_events()[0]] == (["outgoing inbox"] if session_id == original else [])
    assert notify(worker, "after failure") == (session_id == original)
    bodies = {original: "outgoing history", target: "target history"}
    assert_saved_body(agent, session_id, bodies.pop(session_id))
    for sid, body in bodies.items():
        assert [m.text for m in agent._session_store_for(sid).materialize()["messages"]] == [body]


def test_load_installs_materialized_revision_and_restores_presence(worker, monkeypatch):
    agent = worker.agent
    target = agent._session_store_for("target")
    state = agent._session_data() | {
        "messages": [Message.user("materialized body")], "session_name": "Saved name",
        "persona": "reviewer", "persona_digest": agent.personas["reviewer"].digest,
    }
    # This synthetic reviewer revision predates prompt snapshots; do not pair
    # its persona with the outgoing worker's unrelated prompt and catalog.
    del state["system_prompt"], state["prompt_skills"]
    revision, _, _ = target.commit(state, parent_id=None, code_parent_id=None, changes=[],
                                   reason="initial", session_name="Saved name")
    summary = target.summary

    def refresh_head():
        writer = agent._session_store_for("target")
        writer.commit(state | {"messages": [Message.user("later head")]}, parent_id=revision,
                      code_parent_id=None, changes=[], reason="round")
        return summary()

    monkeypatch.setattr(target, "summary", refresh_head)
    assert agent.load_session("target", store=target)
    assert target.head_id != revision == agent._session_revision_id
    assert [m.text for m in agent.context.messages] == ["materialized body"]
    assert agent.presence.session == agent.session_name == "Saved name"
    assert agent.presence.persona == agent.persona.name == "reviewer"
    agent.context.add(Message.user("branch"))
    agent.save_session(agent._session_id)
    assert target.revisions[target.head_id]["parentId"] == revision


def test_resume_while_rename_is_persisting_does_not_switch_under_it(worker, monkeypatch):
    agent = worker.agent
    target = agent._session_id
    agent._restart_session()
    original = agent._session_id
    entered, release = threading.Event(), threading.Event()
    rename = agent._session_store.rename

    def persist(name):
        entered.set()
        assert release.wait(3), "resume blocked on the in-flight rename"
        rename(name)

    monkeypatch.setattr(agent._session_store, "rename", persist)
    with ThreadPoolExecutor(1) as executor:
        inflight = executor.submit(agent._cmd_name, "/name outgoing")
        assert entered.wait(3)
        try:
            agent._cmd_resume(f"/resume {target}")
            assert worker.record["conversation_id"] == agent._session_id == original
        finally:
            release.set()
        inflight.result()
    assert agent._session_store_for(original).summary()["session_name"] == "outgoing"
    agent._cmd_resume(f"/resume {target}")
    assert worker.record["conversation_id"] == agent._session_id == target
    assert worker.record["name"] == agent.session_name == ""


def test_instant_rename_during_resume_cannot_change_either_session(worker, monkeypatch):
    agent = worker.agent
    agent._cmd_name("/name target")
    target = agent._session_id
    agent._restart_session()
    original = agent._session_id
    agent._cmd_name("/name outgoing")
    entered, release = threading.Event(), threading.Event()
    load = agent.load_session

    def paused(*args, **kwargs):
        entered.set()
        assert release.wait(3), "instant command blocked on resume"
        return load(*args, **kwargs)

    monkeypatch.setattr(agent, "load_session", paused)
    with ThreadPoolExecutor(1) as executor:
        switch = executor.submit(agent._cmd_resume, f"/resume {target}")
        assert entered.wait(3)
        try:
            worker.inputs.submit("/name unexpected", "terminal")
            assert agent._run_instant_command()
            assert worker.record["conversation_id"] == original
            assert worker.record["name"] == "outgoing"
        finally:
            release.set()
        switch.result()
    assert worker.record["name"] == agent.session_name == "target"
    assert agent._session_store_for(original).summary()["session_name"] == "outgoing"
    assert agent._session_store_for(target).summary()["session_name"] == "target"
    assert notify(worker, "after coherent switch")


def test_resume_picker_can_rename_and_rollback_restores_that_name(worker, monkeypatch):
    agent = worker.agent
    target = agent._session_id
    agent._restart_session()

    def pick():
        agent._cmd_name("/name while picking")
        assert notify(worker, "while picking")
        return target

    monkeypatch.setattr(agent, "_pick_session", pick)
    monkeypatch.setattr(agent, "load_session", lambda *a, **kw: False)
    agent._cmd_resume("/resume")
    assert agent.session_name == worker.record["name"] == "while picking"
    assert worker.inputs.inbox_size == 1


def test_resume_branches_from_previous_owners_final_save_before_reservation(worker, monkeypatch):
    agent = worker.agent
    target = agent._session_id
    agent._restart_session()
    prior = live.create_record(name="", workspace=agent.work_dir, options={"resume": target})
    writer = agent._session_store_for(target)
    reserve = live_worker.reserve_switch

    def prior_owner_finishes(*args):
        writer.commit(agent._session_data() | {"messages": [Message.user("final save")]},
                      parent_id=writer.head_id, code_parent_id=None, changes=[], reason="round")
        writer.rename("last name")
        live.unlink_record(live.record_path(prior["runtime_id"]))
        reserve(*args)

    monkeypatch.setattr(live_worker, "reserve_switch", prior_owner_finishes)
    agent._cmd_resume(f"/resume {target}")
    assert worker.record["name"] == agent.session_name == "last name"
    assert agent._session_revision_id == writer.head_id
    assert [m.text for m in agent.context.messages] == ["final save"]
    agent.context.add(Message.user("next round"))
    agent.save_session(target)
    assert agent._session_store.revisions[agent._session_revision_id]["parentId"] == writer.head_id
    assert notify(worker, "coherent after load")


def test_unpublishable_saved_name_releases_target_without_adopting_it(worker):
    agent = worker.agent
    target = agent._session_id
    agent._restart_session()
    original = agent._session_id
    agent._session_store_for(target).rename("x" * 81)
    agent._cmd_resume(f"/resume {target}")
    assert agent._session_store.session_id == original
    assert live.find_conversation(agent.work_dir, original)["runtime_id"] == worker.runtime_id
    assert live.find_conversation(agent.work_dir, target) is None
    assert notify(worker, "after rollback")


def test_failed_identity_rollback_leaves_admission_closed(worker, monkeypatch):
    agent = worker.agent
    target = agent._session_id
    agent._restart_session()
    original = agent._session_id
    assert notify(worker, "already acknowledged")
    update = live_worker.update_identity

    def refuse_rollback(*args, **kwargs):
        if kwargs["conversation_id"] == original:
            raise RuntimeError("reservation lost")
        return update(*args, **kwargs)

    monkeypatch.setattr(live_worker, "update_identity", refuse_rollback)
    monkeypatch.setattr(agent, "load_session", lambda *a, **kw: False)
    with pytest.raises(RuntimeError, match="reservation lost"):
        agent._cmd_resume(f"/resume {target}")
    assert worker.record["conversation_id"] == agent._session_id == original
    for cid in (target, original):
        with pytest.raises(live.LiveError, match="switching"):
            live.find_conversation(agent.work_dir, cid)
    assert worker._peer_generation is None
    assert not notify(worker, "inconsistent identity")
    assert [e.text for e in worker.inputs.drain_events()[0]] == ["already acknowledged"]


def test_observer_sees_resume_persona_and_renames_without_a_round(worker, tmp_path):
    agent = worker.agent
    observer = WorkspacePresence(tmp_path)
    agent.presence.update(runtime_id=worker.runtime_id)
    agent.presence.publish()
    agent._cmd_name("/name target")
    target, old_persona = agent._session_id, agent.persona.name
    assert agent._switch_persona(agent.personas["reviewer"])
    agent._cmd_name("/name outgoing")

    def observed():
        peer, = observer.peers()
        assert peer.runtime_id == worker.runtime_id
        return peer.session, peer.persona

    assert observed() == ("outgoing", "reviewer")
    agent._cmd_resume(f"/resume {target}")
    assert observed() == ("target", old_persona)
    agent._cmd_name("/name resumed")
    assert observed() == ("resumed", old_persona)


def test_status_does_not_write_back_stale_operation_sample(worker, monkeypatch):
    # _status sampled an idle operation just before the real event arrived.
    def submission(_):
        worker.cancellation.begin("new round")
        return None

    monkeypatch.setattr(type(worker.inputs), "submission", property(submission))
    status = worker._status()
    assert worker._state == "working" and not status["needs_attention"]
    assert status["state_changed_at"] == worker._state_changed_at


def test_peer_recent_drops_inflight_result_across_rollback(worker, monkeypatch):
    agent = worker.agent
    target = agent._session_id
    agent._restart_session()
    reading, resume = threading.Event(), threading.Event()

    def read(count, *, revision_id):
        reading.set()
        if not resume.wait(3):
            pytest.fail("history read held up the switch")
        return [{"user": "unconfirmed excerpt"}]

    monkeypatch.setattr(agent._session_store, "recent_peer_turns", read)
    monkeypatch.setattr(agent, "load_session", lambda *a, **kw: False)
    with ThreadPoolExecutor(1) as executor:
        response = executor.submit(worker._peer_recent, 1, worker.record)
        assert reading.wait(3)
        try:
            agent._cmd_resume(f"/resume {target}")
        finally:
            resume.set()
        assert response.result() == {"ok": False, "error": "Peer history unavailable"}


def test_peer_recent_pins_revision_and_rechecks_it_after_read(worker, monkeypatch):
    agent = worker.agent
    revision = agent._session_revision_id
    calls = []

    def read(count, *, revision_id):
        calls.append((count, revision_id))
        agent._session_revision_id = "another branch"
        return [{"user": "stale projection"}]

    monkeypatch.setattr(agent._session_store, "recent_peer_turns", read)
    assert worker._peer_recent(2, worker.record) == {"ok": False, "error": "Peer history unavailable"}
    assert calls == [(2, revision)]
    agent._session_revision_id = None
    assert worker._peer_recent(2, worker.record) == {"ok": True, "rounds": []}
    assert len(calls) == 1


def test_uuid_request_survives_display_rename(worker, monkeypatch):
    agent = worker.agent

    def rename(name):
        agent._cmd_name(f"/name {name}")
        assert agent.session_name == worker.record["name"] == name

    assert notify(worker, "uuid addressee", before_body=lambda: rename("after hello"))

    def read(count, *, revision_id):
        rename("during history read")
        return [{"user": "same conversation"}]

    monkeypatch.setattr(agent._session_store, "recent_peer_turns", read)
    assert worker._peer_recent(1, worker.record) == {"ok": True, "rounds": [{"user": "same conversation"}]}
