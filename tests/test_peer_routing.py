"""Addressed peer protocol with a private registry and socketpair workers only."""

import itertools
import os
import shutil
import socket
import subprocess
import threading
import uuid
from pathlib import Path
from types import SimpleNamespace

import pytest

from ene import live, peers
from ene.live_worker import Worker
from ene.messages import Message
from ene.session_store import SessionStore
from ene.tools import ToolExecutor


@pytest.fixture
def registry(tmp_path, monkeypatch):
    home = tmp_path / "home"
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setattr(live, "LIVE_DIR", home / ".ene" / "live")
    monkeypatch.setattr(live, "REGISTRY_LOCK", live.LIVE_DIR / ".lock")
    handlers = {}
    threads = []
    calls = []
    ports = itertools.count(41000)

    def connect(address, timeout):
        host, port = address
        assert host == "127.0.0.1"
        calls.append(port)
        if port not in handlers:
            raise ConnectionRefusedError
        client, server = socket.socketpair()
        thread = threading.Thread(target=handlers[port], args=(server,), daemon=True)
        thread.start()
        threads.append(thread)
        return client

    monkeypatch.setattr(socket, "create_connection", connect)
    monkeypatch.setattr(live, "list_records", lambda **_: pytest.fail("global status lookup"))
    monkeypatch.setattr(Worker, "_status", lambda self: pytest.fail("full status requested"))

    def publish(record):
        live._atomic_write(live.LIVE_DIR / f"{record['runtime_id']}.json", record)

    def make(workspace, **fields):
        workspace.mkdir(parents=True, exist_ok=True)
        record = dict(runtime_id=uuid.uuid4().hex, token=uuid.uuid4().hex,
                      pid=os.getpid(), port=next(ports), status="ready", name="",
                      workspace=str(workspace.resolve()), conversation_id="current", peer_inbox=True, peer_api=2)
        record.update(fields)
        worker = Worker(record)
        worker.agent = SimpleNamespace(_session_id=record["conversation_id"], _session_store=None,
                                       _session_revision_id=None)
        handlers[record["port"]] = worker._handle
        publish(record)
        return worker

    yield SimpleNamespace(make=make, publish=publish, calls=calls, handlers=handlers)
    for thread in threads:
        thread.join(timeout=2)
        assert not thread.is_alive()


def git_init(path):
    if not shutil.which("git"):
        pytest.skip("requires git")
    path.mkdir(parents=True, exist_ok=True)
    env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
    subprocess.run(["git", "init", "-q", str(path)], env=env, check=True)


def test_git_scope_nested_directory_linked_worktree_and_non_git(tmp_path, monkeypatch):
    main = tmp_path / "main tree"
    git_init(main)
    sub = main / "src"
    sub.mkdir()
    # Git's linked-worktree layout, without requiring a branch or commit.
    linked = tmp_path / "linked"
    linked.mkdir()
    metadata = main / ".git" / "worktrees" / "linked"
    metadata.mkdir(parents=True)
    (metadata / "commondir").write_text("../..\n")
    (metadata / "HEAD").write_text("ref: refs/heads/linked\n")
    (metadata / "gitdir").write_text(str(linked / ".git"))
    (linked / ".git").write_text(f"gitdir: {metadata}\n")
    (linked / "src").mkdir()
    plain = tmp_path / "plain"
    (plain / "src").mkdir(parents=True)
    monkeypatch.setenv("GIT_WORK_TREE", str(main))
    monkeypatch.setenv("GIT_DIR", str(main / ".git"))
    assert peers.worktree_scope(sub) == str(main)
    assert peers.worktree_scope(linked / "src") == str(linked)
    assert peers.worktree_scope(plain / "src") == str(plain / "src")
    git_init(sub / "nested")
    assert peers.worktree_scope(sub / "nested") == str(sub / "nested")


def test_on_demand_list_only_probes_scoped_excluding_self(tmp_path, registry, monkeypatch):
    repo = tmp_path / "repo"
    git_init(repo)
    me = registry.make(repo / "nested")
    target = registry.make(repo, name="review", conversation_id="private",
                           last_user_message="do not disclose", options={"draft": "private"})
    shared = repo / "shared"
    hidden_name = registry.make(shared, name="hidden\u202elabel")
    registry.make(tmp_path / "other")
    registry.make(repo, status="starting")
    registry.make(repo, status="stopping")
    registry.make(repo, peer_inbox=False)  # older worker without this protocol
    registry.make(repo / "legacy", peer_api=None)
    stale = registry.make(shared)
    del registry.handlers[stale.record["port"]]
    # Advisory presence, including one-shot and child agents, is not an address.
    presence = repo / ".ene" / "agents"
    presence.mkdir(parents=True)
    (presence / (uuid.uuid4().hex + ".json")).write_text('{"pid": 1}')
    target.cancellation.begin("model call")
    executor = ToolExecutor(work_dir=me.record["workspace"])
    executor.peer_runtime_id = me.runtime_id
    scope = peers.worktree_scope

    lookups = []
    connect = live.connect

    def scoped_lookup(workspace, *, timeout):
        lookups.append(Path(workspace))
        return scope(workspace, timeout=timeout)

    def state_probe(record, kind, **fields):
        assert kind == "peer" and fields["scope"] == "user" and fields["action"] == "state"
        assert "deliver" not in fields
        return connect(record, kind, **fields)

    monkeypatch.setattr(peers, "worktree_scope", scoped_lookup)
    monkeypatch.setattr(live, "connect", state_probe)
    result = executor.execute("list_peers", {}, log_call=False)
    assert result["success"]
    assert sorted(result["peers"], key=lambda row: row["name"]) == [
        {"peer_id": hidden_name.runtime_id, "name": "", "cwd": str(shared), "state": "done"},
        {"peer_id": target.runtime_id, "name": "review", "cwd": str(repo), "state": "working"},
    ]
    assert sorted(registry.calls) == sorted(w.record["port"] for w in (target, hidden_name, stale))
    assert lookups == [repo / "nested", shared]
    assert not target.inputs.inbox_size


def test_notify_queues_only_at_requested_address_with_self_reported_return_address(tmp_path, registry):
    repo = tmp_path / "repo"
    git_init(repo)
    me = registry.make(repo, name="misleading: source")
    other = registry.make(repo)
    target = registry.make(repo / "nested")
    executor = ToolExecutor(work_dir=str(repo))
    executor.peer_runtime_id = me.runtime_id
    result = executor.execute("notify_peer", {"peer_id": target.runtime_id, "message": "Coordinate the rename."})
    assert result == {"success": True, "peer_id": target.runtime_id, "status": "queued"}
    events, _ = target.inputs.drain_events()
    assert [(e.text, e.source) for e in events] == [("Coordinate the rename.", f"peer (self-reported):#{me.runtime_id}")]
    assert not other.inputs.inbox_size and not me.inputs.inbox_size
    assert registry.calls == [target.record["port"]]


def test_invalid_inputs_never_open_socket(tmp_path, registry):
    me = registry.make(tmp_path, name="source")
    remote = registry.make(tmp_path / "different", name="review")
    stopped = registry.make(tmp_path, status="stopping")
    for target in [None, "../escape", "rev", "REVIEW", "", "source", me.runtime_id, me.runtime_id[:8],
                   "@peer:" + me.runtime_id, "@peer:" + remote.runtime_id[:8],
                   "@peer:review", stopped.runtime_id, uuid.uuid4().hex]:
        with pytest.raises(live.LiveError):
            peers.notify_peer(tmp_path, me.runtime_id, target, "sample")
    for text in [None, "", "\n ", "*" * (peers.PEER_MESSAGE_LIMIT + 1)]:
        with pytest.raises(live.LiveError):
            peers.notify_peer(tmp_path, me.runtime_id, stopped.runtime_id, text)
    # The sender's scope is host-owned; even an explicit different cwd or a
    # fabricated sender ID must not allow forwarding as another live worker.
    for cwd, source in [(remote.record["workspace"], me.runtime_id),
                        (tmp_path, uuid.uuid4().hex)]:
        with pytest.raises(live.LiveError):
            peers.notify_peer(cwd, source, remote.runtime_id, "sample")
    assert not registry.calls


def test_receiver_rejects_misdirected_address_or_token(tmp_path, registry):
    me = registry.make(tmp_path)
    target = registry.make(tmp_path)
    wrong = registry.make(tmp_path)
    # Even if a stale record points to a different worker and has its token,
    # the receiver checks its own address before accepting a body.
    for replacement in [target.record | {"port": wrong.record["port"], "token": wrong.token},
                        target.record | {"token": "bad-token"}]:
        registry.publish(replacement)
        with pytest.raises(live.LiveError, match="not available"):
            peers.notify_peer(tmp_path, me.runtime_id, replacement["runtime_id"], "private")
    assert all(not w.inputs.inbox_size for w in (me, target, wrong))


@pytest.mark.parametrize("ack_change", [
    {"action": None}, {"peer_id": "wrong"}, {"ok": "false"}, {"ok": 1},
])
def test_unconfirmed_handshake_never_receives_message_body(tmp_path, registry, ack_change):
    me, target = registry.make(tmp_path), registry.make(tmp_path)
    bodies = []
    closed = threading.Event()

    def stale_listener(sock):
        with sock:
            hello = live.recv_frame(sock)
            assert "text" not in hello
            ack = {"ok": True, "peer_id": target.runtime_id, "action": "notify"} | ack_change
            if ack["action"] is None:
                del ack["action"]  # A legacy acknowledgement without a confirmed action.
            live.send_frame(sock, ack)
            bodies.append(sock.recv(1))
            closed.set()

    registry.handlers[target.record["port"]] = stale_listener
    with pytest.raises(live.LiveError, match="not available"):
        peers.notify_peer(tmp_path, me.runtime_id, target.runtime_id, "private")
    assert not target.inputs.inbox_size
    assert closed.wait(timeout=2)
    assert bodies == [b""]  # EOF, not a message body.


def test_lost_queue_ack_is_not_success_or_an_automatic_retry(tmp_path, registry):
    me, target = registry.make(tmp_path), registry.make(tmp_path)
    messages = []

    def disconnect_before_ack(sock):
        with sock:
            hello = live.recv_frame(sock)
            live.send_frame(sock, {"ok": True, "peer_id": target.runtime_id, "action": hello["action"]})
            messages.append(live.recv_frame(sock))

    registry.handlers[target.record["port"]] = disconnect_before_ack
    with pytest.raises(live.LiveError, match="could not be confirmed"):
        peers.notify_peer(tmp_path, me.runtime_id, target.runtime_id, "sample")
    assert messages == [{"type": "peer_message", "text": "sample"}]
    assert registry.calls == [target.record["port"]]


def test_running_workers_follow_git_init_and_nested_checkout_split(tmp_path, registry):
    outer = registry.make(tmp_path)
    nested = tmp_path / "nested"
    target = registry.make(nested)
    sibling = registry.make(nested / "src")

    def visible(worker):
        return {r["peer_id"] for r in peers.list_peers(worker.record["workspace"], worker.runtime_id)}

    assert visible(target) == set()  # Three independent non-Git directories.
    git_init(tmp_path)
    assert visible(target) == {outer.runtime_id, sibling.runtime_id}
    git_init(nested)  # Same workers and records, now in two distinct worktrees.
    assert visible(outer) == set()
    assert visible(target) == {sibling.runtime_id}
    # Discovery is narrow by default, but explicit addressing is user-wide.
    peers.notify_peer(tmp_path, outer.runtime_id, target.runtime_id, "explicit")
    assert target.inputs.inbox_size == 1
    peers.notify_peer(nested, target.runtime_id, sibling.runtime_id, "new scope")
    events, _ = sibling.inputs.drain_events()
    assert [event.text for event in events] == ["new scope"]


def test_registry_picker_and_user_scope_list_are_metadata_only(tmp_path, registry, monkeypatch):
    me = registry.make(tmp_path)
    other = registry.make(tmp_path / "other", name="peer", options={"draft": "secret"},
                          last_user_message="secret", conversation_id="secret")
    registry.make(tmp_path, status="stopping")
    registry.make(tmp_path, peer_inbox=False)
    registry.make(tmp_path, peer_api=None)  # v1 cannot service a cross-workspace picker
    registry.make(tmp_path, pid=0)
    stale = registry.make(tmp_path, pid=951123)
    monkeypatch.setattr(live, "process_exited", lambda pid: pid == stale.record["pid"])
    monkeypatch.setattr(peers, "worktree_scope", lambda _: pytest.fail("unnecessary Git lookup"))
    row = {"peer_id": other.runtime_id, "name": "peer", "cwd": str(tmp_path / "other")}
    # The picker caller need not own *any* worker; exclusion is only a filter.
    assert {r['peer_id'] for r in peers.peer_choices("")} == {me.runtime_id, other.runtime_id}
    assert peers.peer_choices(me.runtime_id) == [row | {"state": "ready"}]
    assert registry.calls == []
    with pytest.raises(live.LiveError, match="scope"):
        peers.list_peers(tmp_path, me.runtime_id, scope="nearby")
    other.cancellation.begin("operation")
    assert peers.list_peers(tmp_path, me.runtime_id, scope="user") == [row | {"state": "working"}]
    assert registry.calls == [other.record["port"]]


def test_discovery_skips_malformed_pids_without_hiding_valid_peers(tmp_path, registry):
    me = registry.make(tmp_path)
    for pid in (True, -1, "123", (1 << 80) + os.getpid()):
        registry.make(tmp_path, pid=pid)
    other = registry.make(tmp_path)
    assert [r["peer_id"] for r in peers.peer_choices(me.runtime_id)] == [other.runtime_id]
    assert [r["peer_id"] for r in peers.list_peers(tmp_path, me.runtime_id, "user")] == [other.runtime_id]
    assert registry.calls == [other.record["port"]]


def test_peer_discovery_propagates_registry_enumeration_failure(tmp_path, registry, monkeypatch):
    me = registry.make(tmp_path)
    assert peers.peer_choices(me.runtime_id) == []  # A successfully read, empty peer list.

    def denied(_):
        raise PermissionError("registry unreadable")

    monkeypatch.setattr(os, "scandir", denied)
    with pytest.raises(PermissionError, match="registry unreadable"):
        peers.peer_choices(me.runtime_id)
    with pytest.raises(PermissionError, match="registry unreadable"):
        peers.list_peers(tmp_path, me.runtime_id, "user")
    assert not registry.calls


def test_discovery_obeys_one_budget_across_git_and_slow_candidates(tmp_path, registry, monkeypatch):
    me = registry.make(tmp_path)
    for _ in range(5):
        registry.make(tmp_path)
    now = [100.0]
    clock = SimpleNamespace(monotonic=lambda: now[0])
    monkeypatch.setattr(peers, "time", clock)
    monkeypatch.setattr(live, "time", clock)
    monkeypatch.setattr(peers, "_DISCOVERY_SECONDS", 1.0)
    monkeypatch.setattr(peers, "_PROBE_SECONDS", 0.5)
    waits = []

    def root(cwd, *, timeout):
        assert timeout == 1.0
        now[0] += 0.25
        return cwd

    def unavailable(address, timeout):
        waits.append(timeout)
        now[0] += timeout
        raise TimeoutError

    monkeypatch.setattr(peers, "worktree_scope", root)
    monkeypatch.setattr(socket, "create_connection", unavailable)
    assert peers.list_peers(tmp_path, me.runtime_id) == []
    assert waits == [0.5, 0.25]


def test_discovery_bounds_rows_and_display_metadata(tmp_path, registry, monkeypatch):
    me = registry.make(tmp_path)
    names = {}
    for index in range(65):
        name = f"worker-{index}-" + "r" * 80
        remote = registry.make(tmp_path, workspace_label="private", name=name)
        names[remote.runtime_id] = name[:80]
    monkeypatch.setattr(peers, "_MAX_ROWS", 2)
    monkeypatch.setattr(peers, "_MAX_CWD", 10)
    choices = peers.peer_choices(me.runtime_id)
    assert {row["peer_id"]: row["name"] for row in choices} == names
    assert not registry.calls
    rows = peers.list_peers(tmp_path, me.runtime_id, "user")
    assert len(rows) == len(registry.calls) == 2
    for row in rows + choices:
        assert row.keys() == {"peer_id", "name", "cwd", "state"}
        assert row["cwd"].endswith("…") and len(row["cwd"]) == 10
        assert row["name"] == names[row["peer_id"]]


def test_picker_stops_at_discovery_deadline(tmp_path, registry, monkeypatch):
    for _ in range(5):
        registry.make(tmp_path)
    ticks = itertools.count()
    monkeypatch.setattr(peers, "time", SimpleNamespace(monotonic=lambda: next(ticks)))
    monkeypatch.setattr(peers, "_DISCOVERY_SECONDS", 3)
    assert len(peers.peer_choices("")) == 2  # Scan at t=1,2; stop at t=3.
    assert not registry.calls


def test_only_full_addresses_route_even_when_names_collide(tmp_path, registry):
    me = registry.make(tmp_path)
    remote = registry.make(tmp_path / "elsewhere", name="review This")
    stale_id = uuid.uuid4().hex
    trap = registry.make(tmp_path, name=stale_id)
    registry.make(tmp_path, name=remote.runtime_id)
    same_name = registry.make(tmp_path, name=remote.record["name"])
    for target in (remote.runtime_id, "#" + remote.runtime_id.upper()):
        assert peers.notify_peer(tmp_path, me.runtime_id, target, "test") == remote.runtime_id
    assert remote.inputs.inbox_size == 2
    assert not same_name.inputs.inbox_size
    for target in (stale_id, "#" + stale_id):
        with pytest.raises(live.LiveError, match="not available"):
            peers.notify_peer(tmp_path, me.runtime_id, target, "stale address")
    assert trap.inputs.inbox_size == 0
    assert registry.calls == [remote.record["port"]] * 2


def test_display_names_prefixes_and_old_tokens_are_not_addresses(tmp_path, registry):
    me = registry.make(tmp_path)
    remote = registry.make(tmp_path, name="unique")
    for target in ("unique", remote.runtime_id[:8], "#" + remote.runtime_id[:8],
                   "@peer:" + remote.runtime_id, "peer:" + remote.runtime_id,
                   " " + remote.runtime_id, remote.runtime_id + "\n", "##" + remote.runtime_id):
        with pytest.raises(live.LiveError, match="full 32-hex"):
            peers.notify_peer(tmp_path, me.runtime_id, target, "test")
        with pytest.raises(live.LiveError, match="full 32-hex"):
            peers.peer_recent(tmp_path, me.runtime_id, target)
    assert not registry.calls


def test_legacy_worktree_inbox_still_accepts_addressed_messages(tmp_path, registry):
    me, target = registry.make(tmp_path, peer_api=None), registry.make(tmp_path)
    with live.connect(target.record, "peer", peer_id=target.runtime_id, sender_id=me.runtime_id,
                      scope=str(tmp_path), deliver=True) as sock:
        live.send_frame(sock, {"type": "peer_message", "text": "from legacy worker"})
        assert live.recv_frame(sock) == {"ok": True}
    events, _ = target.inputs.drain_events()
    assert [(e.source, e.text) for e in events] == [(f"peer (self-reported):#{me.runtime_id}", "from legacy worker")]


@pytest.mark.parametrize("disabled", [{"peer_api": None}, {"peer_inbox": False}, {"status": "starting"}])
def test_v2_required_for_both_participants(tmp_path, registry, disabled):
    me = registry.make(tmp_path)
    target = registry.make(tmp_path, **disabled)
    with pytest.raises(live.LiveError, match="not available"):
        peers.peer_recent(tmp_path, me.runtime_id, target.runtime_id)
    with pytest.raises(live.LiveError, match="own ready live worker"):
        peers.list_peers(tmp_path, target.runtime_id)
    assert not registry.calls
    for sender, recipient in ((me, target), (target, me)):
        with pytest.raises(live.LiveError, match="unavailable"):
            live.connect(recipient.record, "peer", scope="user", action="state",
                         peer_id=recipient.runtime_id, sender_id=sender.runtime_id)


def test_recipient_rejects_unknown_actions_and_invalid_senders(tmp_path, registry):
    me = registry.make(tmp_path)
    target = registry.make(tmp_path / "other")
    for fields in ({"action": "history"}, {"deliver": True}, {"action": "recent", "deliver": True},
                   {"action": "recent", "sender_id": target.runtime_id},
                   {"action": "recent", "sender_id": uuid.uuid4().hex},
                   {"scope": str(tmp_path), "deliver": True}):  # legacy cross-worktree send
        hello = {"scope": "user", "sender_id": me.runtime_id, "peer_id": target.runtime_id} | fields
        with pytest.raises(live.LiveError, match="unavailable"):
            live.connect(target.record, "peer", **hello)
    assert not target.inputs.inbox_size


def test_peer_recent_reads_committed_bounded_turns_without_waking_recipient(tmp_path, registry):
    me = registry.make(tmp_path / "source")
    target = registry.make(tmp_path / "unrelated", name="peer", conversation_id="recipient")
    store = SessionStore(tmp_path / "fixture-store", "recipient")
    messages = []
    for index in range(1, 4):
        messages.extend([Message.user(f"q{index}"), Message.assistant(str(index) * 3000)])
        store.commit({"messages": messages, "round_id": index,
                      "last_round": {"index": index, "outcome": "completed", "kind": "user"}},
                     parent_id=store.head_id, code_parent_id=None, changes=[], reason="round")
    target.agent._session_store = store
    target.agent._session_revision_id = store.head_id
    executor = ToolExecutor(work_dir=me.record["workspace"])
    executor.peer_runtime_id = me.runtime_id
    result = executor.execute("peer_recent", {"peer_id": "#" + target.runtime_id}, log_call=False)
    assert result["success"]
    rows = result["rounds"]
    assert [r["user"] for r in rows] == ["q2", "q3"]
    assert all(r["assistant_truncated"] and 0 < len(r["assistant"]) < 3000 for r in rows)
    assert registry.calls == [target.record["port"]]
    assert not target.events.snapshot() and not target.inputs.inbox_size and not target.terminal_attached


def test_peer_recent_validates_count_and_fails_closed_on_session_switch(tmp_path, registry):
    me, target = registry.make(tmp_path), registry.make(tmp_path, name="peer")
    for turns in (True, 0, 6, "2", 1.5):
        with pytest.raises(live.LiveError, match="turns"):
            peers.peer_recent(tmp_path, me.runtime_id, target.runtime_id, turns)
    assert registry.calls == []
    assert peers.peer_recent(tmp_path, me.runtime_id, target.runtime_id) == []

    def switch(turns, *, revision_id):
        assert revision_id == "revision" and turns == 1
        target.agent._session_store = None
        return [{"user": "from switched-away session"}]

    target.agent._session_store = SimpleNamespace(recent_peer_turns=switch, session_id=target.agent._session_id)
    target.agent._session_revision_id = "revision"
    with pytest.raises(live.LiveError, match="Could not read recent peer history"):
        peers.peer_recent(tmp_path, me.runtime_id, target.runtime_id, turns=1)
    assert target.agent._session_store is None  # The switch occurred during the read.
    # A /new reservation is visible before the active store is replaced.
    target.record = target.record | {"conversation_id": "next"}
    registry.publish(target.record)
    target.agent = SimpleNamespace(_session_id="old", _session_store=SimpleNamespace(
        session_id="old", recent_peer_turns=lambda *a, **kw: pytest.fail("accessed outgoing store"),
    ))
    with pytest.raises(live.LiveError, match="Could not read recent peer history"):
        peers.peer_recent(tmp_path, me.runtime_id, target.runtime_id)
    assert not target.events.snapshot() and not target.inputs.inbox_size
