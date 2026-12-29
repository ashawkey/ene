"""A share authorizes a conversation generation, not a reusable runtime address."""

import asyncio
import socket
import threading
from concurrent.futures import ThreadPoolExecutor
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
from fastapi.testclient import TestClient
from starlette.websockets import WebSocketDisconnect

from ene import live, live_worker, starred
from ene.hub import server
from test_hub import FakeWorker, receive_type, wait_until


SID = "runtime"
SESSION = f"/api/sessions/{SID}"
ORIGIN = {"origin": "http://testserver"}


@pytest.fixture
def setup(tmp_path, monkeypatch):
    # Exercise the actual worker handshake, replay sender and Hub link reader.
    monkeypatch.setattr(live, "LIVE_DIR", tmp_path / "live")
    monkeypatch.setattr(live, "REGISTRY_LOCK", tmp_path / "live" / ".lock")
    fake = FakeWorker(runtime_id=SID, workspace=str(tmp_path))
    worker = fake.worker
    worker._share_epoch = "epoch-A"
    worker.record.update(name="w1", conversation_id="saved")
    status = worker._status
    worker._status = lambda: {**status(), **worker.record}
    monkeypatch.setattr(server, "list_records", lambda: [{**fake.record, **worker._status()}])
    monkeypatch.setattr(server, "HUB_ORDER_PATH", tmp_path / "order.json")
    monkeypatch.setattr(starred, "STARRED_PATH", tmp_path / "starred.json")
    hub = server.Hub(token="owner")
    monkeypatch.setattr(hub, "_start_poller", lambda: None)
    monkeypatch.setattr(hub, "warm_path_index", lambda session: None)

    async def bounded(scope, receive, send):
        if scope["type"] == "websocket":
            await asyncio.wait_for(hub.app(scope, receive, send), 5)
        else:
            await hub.app(scope, receive, send)

    try:
        with TestClient(bounded) as client:
            hub.attach_session(SID)
            login = client.post("/api/login", json={"token": "owner"})
            assert login.is_success
            yield hub, worker, client, {"x-csrf-token": login.json()["csrf"]}
    finally:
        hub.stop()
        fake.close()


def share(client, owner, mode):
    created = client.post(SESSION + "/shares", json={"mode": mode}, headers=owner)
    assert created.is_success, created.text
    grant = created.json()
    base = "/s/" + grant["id"]
    exchanged = client.post(base + "/api/exchange", json={"token": grant["token"]})
    assert exchanged.is_success
    return base, {"x-csrf-token": exchanged.json()["csrf"]}, grant["token"]


def assert_closed(ws):
    with pytest.raises(WebSocketDisconnect) as exc:
        ws.receive_json()
    assert exc.value.code == 4403


@pytest.mark.parametrize("mode", ["read", "collab"])
def test_switch_retires_live_and_reconnect_before_replacement_events(setup, mode):
    hub, worker, client, owner = setup
    base, _, token = share(client, owner, mode)
    with client.websocket_connect(base + "/api/ws?session=" + SID, headers=ORIGIN) as ws:
        assert ws.receive_json()["type"] == "state"
        with client.websocket_connect(base + "/api/ws", headers=ORIGIN) as control:
            assert control.receive_json()["type"] == "sessions"
            worker._invalidate_shares()
            worker.events.publish("assistant_message", text="private replacement")
            worker.events.publish("session_meta", title="private name", conversation_id="other")
            assert_closed(ws)
            assert_closed(control)
    assert client.post(base + "/api/exchange", json={"token": token}).status_code == 403
    assert client.get(base + "/api/sessions").status_code == 403
    with client.websocket_connect(base + "/api/ws?session=" + SID + "&after=1", headers=ORIGIN) as replay:
        assert_closed(replay)
    assert not client.get(SESSION + "/shares").json()["shares"]


def test_detach_reattach_checks_handshake_even_if_probe_is_stale(setup):
    hub, worker, client, owner = setup
    base, guest, _ = share(client, owner, "collab")
    for action in ("detach", "attach", "detach"):
        assert client.post(base + SESSION + "/" + action, headers=guest).is_success
    # A terminal switched away and back without the hub observing any event or
    # status update. Even an identical saved id and runtime id are insufficient.
    worker._share_epoch = "epoch-C"
    worker.events.publish("assistant_message", text="private replay")
    response = client.post(base + SESSION + "/attach", headers=guest)
    assert response.status_code == 403 and "session" not in response.json()
    assert client.get(base + "/api/sessions").status_code == 403
    assert hub.get_session(SID) is None and not worker.terminal_attached
    assert hub.attach_session(SID).share_epoch == "epoch-C"  # owner can still use it
    assert client.get(SESSION + "/shares").json() == {"shares": []}


@pytest.mark.parametrize("action", ["detach", "end"])
def test_worker_rejection_has_no_hub_lifecycle_effects(setup, monkeypatch, action):
    hub, worker, client, owner = setup
    base, guest, _ = share(client, owner, "collab")
    attached = hub.get_session(SID)
    close = Mock()
    monkeypatch.setattr(hub.terminals, "close_session", close)
    worker._share_epoch = "worker-advanced"  # boundary still in transit
    response = client.post(base + SESSION + "/" + action, headers=guest)
    assert not response.is_success
    assert hub.get_session(SID) is attached and worker.terminal_attached
    assert not worker.stop_event.is_set()
    close.assert_not_called()


def test_link_loss_recovers_if_probe_confirms_same_worker(setup):
    hub, worker, client, owner = setup
    base, guest, _ = share(client, owner, "collab")
    old = hub.get_session(SID)
    old.link.sock.shutdown(socket.SHUT_RDWR)
    assert wait_until(lambda: hub.get_session(SID) is None and not worker.terminal_attached)
    assert wait_until(lambda: client.get(base + "/api/sessions").is_success)
    assert client.post(base + SESSION + "/attach", headers=guest).is_success
    # A callback from the unpublished reader cannot retire the new link.
    old.ingest({"type": "share_boundary"})
    assert client.get(base + "/api/sessions").is_success


@pytest.mark.parametrize("other_client", ["terminal", "web"])
def test_detached_end_respects_worker_slot_not_polled_owner(setup, other_client):
    hub, worker, client, owner = setup
    base, guest, _ = share(client, owner, "collab")
    hub.detach_session(SID)
    with live.connect(hub._records[0], "attach", client=other_client) as other:
        assert live.recv_frame(other)["type"] == "attached"
        response = client.post(base + SESSION + "/end", headers=guest)
        assert not response.is_success and not worker.stop_event.is_set()
        assert worker.attachment_owner == other_client


def test_ready_rebinds_fresh_owner_selection_on_existing_link(setup):
    hub, worker, client, owner = setup
    base, _, _ = share(client, owner, "read")
    seq = hub._control.latest_seq
    with worker._session_picker_guard():
        assert wait_until(lambda: hub.get_session(SID).share_epoch == "")
    assert wait_until(lambda: hub.get_session(SID).share_epoch == worker._share_epoch)
    assert hub._control.latest_seq > seq
    assert not client.get(base + "/api/sessions").is_success
    new_base, _, _ = share(client, owner, "read")
    worker.events.publish("timeline_reset")  # redraw without an identity boundary
    assert wait_until(lambda: hub.get_session(SID).events.reset_seq > 0)
    assert client.get(new_base + "/api/sessions").is_success
    assert not any(e.type == "share_ready" for e in hub.get_session(SID).events.snapshot())


@pytest.mark.parametrize("change", ["revoke", "worker-boundary"])
def test_queued_submit_requires_authorization_at_dispatch_and_effect(setup, monkeypatch, change):
    hub, worker, client, owner = setup
    base, _, _ = share(client, owner, "collab")
    # Hold the only action thread so the guest frame is authorized and queued,
    # but cannot have reached the worker yet.
    queued, release = threading.Event(), threading.Event()
    with ThreadPoolExecutor(max_workers=1) as pool:
        pool.submit(release.wait, 5)
        submit = pool.submit

        def enqueue(*args, **kwargs):
            task = submit(*args, **kwargs)
            queued.set()
            return task

        monkeypatch.setattr(pool, "submit", enqueue)
        monkeypatch.setattr(hub, "_action_executor", pool)
        with client.websocket_connect(base + "/api/ws?session=" + SID, headers=ORIGIN) as ws:
            assert ws.receive_json()["type"] == "state"
            ws.send_json({"type": "submit", "text": "queued", "action_id": "a", "share_epoch": "spoof"})
            assert queued.wait(3)
            if change == "revoke":
                share_id = base.rsplit("/", 1)[1]
                assert client.post(SESSION + "/shares/" + share_id + "/revoke", headers=owner).is_success
                release.set()
                assert_closed(ws)
            else:
                worker._share_epoch = "spoof"  # the client cannot substitute the new key
                release.set()
                frame = ws.receive_json()
                assert frame["type"] == "rejected" and frame["action_id"] == "a"
    assert not any(event.type == "pending_set" for event in worker.events.snapshot())


@pytest.mark.parametrize("action", ["attach", "detach", "end"])
def test_lifecycle_rechecks_revocation_after_waiting_for_attachment_lock(setup, monkeypatch, action):
    hub, worker, client, owner = setup
    base, guest, _ = share(client, owner, "collab")
    if action == "attach":
        hub.detach_session(SID)
    original = hub.get_session(SID)
    close = Mock()
    monkeypatch.setattr(hub.terminals, "close_session", close)
    entered = threading.Event()
    perform = getattr(hub, action + "_session")

    def queued(*args):
        entered.set()
        return perform(*args)

    monkeypatch.setattr(hub, action + "_session", queued)
    with ThreadPoolExecutor(max_workers=1) as pool:
        with hub._attach_lock:
            response = pool.submit(client.post, base + SESSION + "/" + action, headers=guest)
            assert entered.wait(3)
            share_id = base.rsplit("/", 1)[1]
            assert client.post(SESSION + "/shares/" + share_id + "/revoke", headers=owner).is_success
        assert response.result(timeout=5).status_code == 403
    close.assert_not_called()
    assert hub.get_session(SID) is original
    assert worker.terminal_attached == (original is not None) and not worker.stop_event.is_set()


def test_outbound_frame_rechecked_after_control_snapshot(setup, monkeypatch):
    hub, _, client, owner = setup
    base, _, _ = share(client, owner, "collab")
    listing = hub._control_listing

    def racing_listing(grant):
        frame = listing(grant)
        hub.get_session(SID).ingest({"type": "share_boundary"})
        frame["sessions"][0]["title"] = "replacement during snapshot"
        return frame

    monkeypatch.setattr(hub, "_control_listing", racing_listing)
    with client.websocket_connect(base + "/api/ws", headers=ORIGIN) as control:
        assert_closed(control)


@pytest.mark.parametrize("legacy", ["empty-epoch", "no-capability"])
def test_legacy_worker_cannot_issue_shares(setup, monkeypatch, legacy):
    hub, worker, client, owner = setup
    hub.detach_session(SID)
    if legacy == "empty-epoch":
        worker._share_epoch = ""
    else:
        status = worker._status
        monkeypatch.setattr(worker, "_status", lambda: {k: v for k, v in status().items() if k != "share_mutations_v1"})
    hub.attach_session(SID)
    assert client.post(SESSION + "/shares", json={"mode": "read"}, headers=owner).status_code == 409
    assert client.get("/api/sessions").is_success
    with client.websocket_connect("/api/ws?session=" + SID, headers=ORIGIN) as ws:
        assert ws.receive_json()["type"] == "state"
        ws.send_json({"type": "submit", "text": "owner input", "action_id": "owner"})
        assert receive_type(ws, "accepted")["action_id"] == "owner"


def test_picker_cancellation_never_restores_previous_epoch():
    w = live_worker.Worker({"runtime_id": SID, "token": "unused", "workspace": "/tmp"})
    original = w._share_epoch
    with w._session_picker_guard():
        assert not w._share_epoch
        assert w.events.snapshot()[-1].type == "share_boundary"
    assert w._share_epoch and w._share_epoch != original


@pytest.mark.parametrize("attached", [True, False])
def test_end_reclaims_quota_even_before_registry_disappearance(setup, monkeypatch, attached):
    hub, worker, client, owner = setup
    base, guest, _ = share(client, owner, "collab")
    # A successful kill handshake may precede disappearance from list_records.
    if not attached:
        hub.detach_session(SID)
    monkeypatch.setattr(server if attached else live, "wait_session_stopped", lambda record: None)
    response = client.post(base + SESSION + "/end", headers=guest)
    assert response.is_success and response.json() == {"ok": True}
    assert wait_until(worker.stop_event.is_set) and hub.get_session(SID) is None
    assert not client.get(SESSION + "/shares").json()["shares"]
    assert client.get(base + "/api/sessions").status_code == 403


def test_worker_boundary_precedes_restore_and_rekeys_even_same_runtime(monkeypatch):
    w = live_worker.Worker({"runtime_id": SID, "token": "unused", "workspace": "/tmp"})
    w.agent = SimpleNamespace(_session_id="a", session_name="", _session_store=SimpleNamespace(session_id="a"))
    monkeypatch.setattr(live_worker, "reserve_switch", lambda *args: None)
    monkeypatch.setattr(live_worker, "update_identity", lambda *args, **kw: {**w.record, **kw})
    epochs = {w._share_epoch}
    for target in ("b", "a"):
        with w._session_switch_guard(target) as acquired:
            assert acquired and not w._share_epoch
            assert w.events.snapshot()[-1].type == "share_boundary"
            w.events.publish("assistant_message", text="restore before registry commit")
            w.agent._session_id = w.agent._session_store.session_id = target
        assert w._share_epoch and w._share_epoch not in epochs
        epochs.add(w._share_epoch)
