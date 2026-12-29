"""Guest control recovery, ordered registry publication, and metadata projection."""

import threading
from concurrent.futures import ThreadPoolExecutor
from types import SimpleNamespace

import pytest
from starlette.websockets import WebSocketDisconnect

from ene.hub import server, sharing
from test_hub_sharing import assert_socket_denied, client, create, exchange, hub, owner, session_ids, socket

SID = "shared"
MEMBER = f"/api/sessions/{SID}"


def record(session):
    return {"runtime_id": SID, "name": "original", "workspace": session.meta["cwd"],
            "share_epoch": session.share_epoch, "share_mutations_v1": True, "last_user_message": "old preview"}


def until_members(control, ids):
    # One publication can wake the channel twice (membership and worker list).
    for _ in range(8):
        listing = control.receive_json()
        assert listing["type"] == "sessions"
        if [row["id"] for row in listing["sessions"]] == ids:
            return listing
    pytest.fail(f"control did not publish membership {ids}")


@pytest.mark.parametrize("end", ["recover", "replace", "revoke", "expire"])
def test_last_probe_suspended_on_open_control(hub, client, owner, monkeypatch, end):
    current = record(hub.get_session(SID))
    monkeypatch.setattr(server, "list_records", lambda: [dict(current)])
    now = sharing.time.time()
    monkeypatch.setattr(sharing, "time", SimpleNamespace(time=lambda: now))
    hub.refresh_records()
    grant = create(client, owner, "collab")
    base = exchange(client, grant)
    member_ws = f"{base}/api/ws?session={SID}"
    with socket(client, base + "/api/ws") as control, socket(client, member_ws) as pane:
        until_members(control, [SID])
        assert pane.receive_json()["type"] == "state"
        epoch = current.pop("share_epoch")
        hub.refresh_records()
        empty = until_members(control, [])
        assert empty["share_mode"] == "collab"
        with pytest.raises(WebSocketDisconnect) as closed:
            pane.receive_json()
        assert closed.value.code == 4403
        assert_socket_denied(client, member_ws)
        assert client.get(base + MEMBER + "/file?path=note.txt").status_code == 403
        assert client.get(base + "/api/sessions").json()["sessions"] == []
        exchanged = client.post(base + "/api/exchange", json={"token": grant["token"]})
        assert exchanged.json()["session_ids"] == []

        if end == "recover":
            current["share_epoch"] = epoch
            hub.refresh_records()
            until_members(control, [SID])  # same socket, no explicit retry
            with socket(client, member_ws) as recovered:
                assert recovered.receive_json()["type"] == "state"
            return
        if end == "replace":
            current["share_epoch"] = "replacement"
            hub.refresh_records()
        elif end == "revoke":
            assert client.post(f"/api/shares/{grant['id']}/revoke", headers=owner).is_success
        else:
            now = grant["expires_at"] + 1
            hub._shares.prune()
        with pytest.raises(WebSocketDisconnect) as closed:
            while True:
                assert control.receive_json()["sessions"] == []
        assert closed.value.code == 4403
        current["share_epoch"] = epoch
        hub.refresh_records()
        assert client.get(base + "/api/sessions").status_code == 403


@pytest.mark.parametrize("stale_row", [True, False], ids=["old-epoch", "absent"])
def test_overtaken_probe_does_not_replace_or_retire_newly_detached_identity(hub, client, owner, monkeypatch, stale_row):
    session = hub.get_session(SID)
    session.on_share_ready = hub._share_ready
    current = record(session)
    monkeypatch.setattr(server, "list_records", lambda: [dict(current)])
    hub.refresh_records()
    create(client, owner, "read")  # installs the production boundary callback
    sampled, publish, detached = threading.Event(), threading.Event(), threading.Event()

    def sample():
        if sampled.is_set():  # fresh post-detach probe
            return [dict(current)]
        old = [dict(current)] if stale_row else []
        sampled.set()
        assert publish.wait(5)
        return old + [{"runtime_id": "new-worker"}]

    monkeypatch.setattr(server, "list_records", sample)
    session.link.detach.side_effect = detached.set
    with ThreadPoolExecutor(max_workers=2) as pool:
        poll = pool.submit(hub.refresh_records)
        try:
            assert sampled.wait(5)
            session.ingest({"type": "share_boundary"})
            current.update(name="replacement", conversation_id="next", share_epoch="next-epoch", last_user_message="")
            session.ingest({"type": "share_ready", "data": dict(current)})
            grant = create(client, owner, "read")
            detach = pool.submit(hub.detach_session, SID)
            assert detached.wait(5)  # the link is unpublished before the old sample returns
        finally:
            publish.set()
        rows = {r["runtime_id"]: r for r in poll.result(timeout=5)}
        assert "new-worker" in rows  # only the overtaken row is discarded
        assert (rows[SID]["share_epoch"], rows[SID]["name"], rows[SID]["last_user_message"]) == ("next-epoch", "replacement", "")
        assert detach.result(timeout=5)
    base = exchange(client, grant)
    assert client.get(base + "/api/sessions").json()["sessions"][0]["name"] == "replacement"


@pytest.mark.parametrize("mode", ["read", "collab"])
def test_withdrawn_opener_not_projected_in_guest_metadata(hub, client, owner, monkeypatch, mode):
    session = hub.get_session(SID)
    session.on_timeline_reset = hub._reset_record_preview
    session.on_share_ready = hub._share_ready
    monkeypatch.setattr(hub, "warm_path_index", lambda _: None)
    monkeypatch.setattr(server, "list_records", lambda: [record(session)])
    hub.refresh_records()
    opener = "withdrawn opener"
    stats = {"id": "completed", "prompt": opener, "tool_calls": 4}
    def emit(kind, **data):
        session.ingest({"type": kind, "data": data})

    emit("user_message", text=opener)
    emit("timeline_reset")
    assert session.summary()["preview"] == hub._records[0]["last_user_message"] == ""
    emit("round_stats", **stats)
    emit("round_history", rounds=[stats])
    emit("round_progress", **{**stats, "id": "running"})
    # A fresh status or late statistics record may still contain old text.
    session.hydrate({"last_user_message": opener, "rounds": [stats], "active_round": stats})
    base = exchange(client, create(client, owner, mode))
    listing = client.get(base + "/api/sessions").json()["sessions"][0]
    assert listing["preview"] == ""
    if mode == "collab":
        with socket(client, base + "/api/ws") as control:
            csrf = control.receive_json()["csrf"]
        attached = client.post(base + MEMBER + "/attach", headers={"x-csrf-token": csrf})
        assert attached.json()["session"]["preview"] == ""
    with socket(client, f"{base}/api/ws?session={SID}") as ws:
        state = ws.receive_json()
        assert opener not in str(state)
        assert state["rounds"][0]["tool_calls"] == state["active_round"]["tool_calls"] == 4
        expected = ["round_stats", "round_history"] + (["round_progress"] if mode == "collab" else [])
        for kind in expected:
            frame = ws.receive_json()
            assert frame["type"] == kind and opener not in str(frame)
            data = frame["data"]
            assert (data["rounds"][0] if kind == "round_history" else data)["tool_calls"] == 4
        ws.send_json({"type": "history", "before": session.events.latest_seq + 1})
        page = ws.receive_json()
        assert page["type"] == "history" and opener not in str(page)
    assert session.rounds[0]["prompt"] == session.active_round["prompt"] == session.summary()["preview"] == opener
    emit("share_ready", share_epoch="new", name="new", conversation_id="new")
    assert session.summary()["preview"] == hub._records[0]["last_user_message"] == ""
