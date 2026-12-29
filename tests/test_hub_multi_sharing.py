"""One guest link authorizes an ordered subset of live session identities."""

import pytest
from starlette.websockets import WebSocketDisconnect

from ene.hub import server, sharing
from test_hub_sharing import (
    DENIED, ORIGIN, SHARES, TERMINAL_WS, assert_socket_denied, client, create, exchange,
    hub, owner, scoped, socket,
)

GLOBAL = "/api/shares"
SELECTED = ["shared", "second"]


@pytest.fixture
def session_ids():
    return ("shared", "private", "second")


def issue(client, owner, ids, mode):
    response = client.post(GLOBAL, headers=owner, json={"session_ids": ids, "mode": mode})
    assert response.status_code in (200, 201), response.text
    grant = response.json()
    assert grant["session_ids"] == ids and grant["mode"] == mode
    return grant


def open_guest(client, owner, mode):
    grant = issue(client, owner, SELECTED, mode)
    client.cookies.clear()
    return grant, exchange(client, grant)


def session_ws(base, sid):
    return f"{base}/api/ws?session={sid}"


def preview(client, base, sid):
    return client.get(f"{base}/api/sessions/{sid}/file", params={"path": "note.txt"})


def assert_listing(listing, ids, mode):
    assert [entry["id"] for entry in listing["sessions"]] == ids
    assert all("share_epoch" not in entry for entry in listing["sessions"])
    assert listing["share_mode"] == mode
    assert not listing.get("starred")


def assert_closed(ws):
    with pytest.raises(WebSocketDisconnect) as exc:
        ws.receive_json()
    assert exc.value.code in (4403, 4404, 1008)


def assert_ended(client, base, grant, owner):
    assert client.get(base + "/api/sessions").status_code in DENIED
    assert_socket_denied(client, base + "/api/ws")
    retry = client.post(base + "/api/exchange", json={"token": grant["token"]}, headers=ORIGIN)
    assert retry.status_code in DENIED
    assert client.get(GLOBAL, headers=owner).json()["shares"] == []


@pytest.mark.parametrize("session_ids", [[f"session-{i}" for i in range(17)]])
def test_owner_selection_is_ordered_bounded_and_atomic(client, owner, session_ids):
    # All seventeen exist: failure for the over-limit request is not a lookup failure.
    valid = list(reversed(session_ids[:16]))
    for ids in ([], [valid[0], valid[0]], session_ids):
        result = client.post(GLOBAL, headers=owner, json={"mode": "read", "session_ids": ids})
        assert result.status_code in (400, 422), ids
    missing = {"mode": "read", "session_ids": [valid[0], "missing"]}
    assert client.post(GLOBAL, headers=owner, json=missing).status_code == 404
    body = {"mode": "collab", "session_ids": valid}
    assert client.post(GLOBAL, json=body).status_code == 403  # missing owner CSRF
    assert client.post(GLOBAL, headers=owner, json={**body, "mode": "owner"}).status_code in (400, 422)
    assert client.get(GLOBAL).json()["shares"] == []
    grant = issue(client, owner, valid, "collab")
    listed = client.get(GLOBAL)
    item, = listed.json()["shares"]
    assert (item["id"], item["mode"], item["session_ids"]) == (grant["id"], "collab", valid)
    assert "token" not in item and grant["token"] not in listed.text
    revoke = f"{GLOBAL}/{grant['id']}/revoke"
    assert client.post(revoke).status_code == 403
    assert client.post(revoke, headers=owner).is_success
    assert client.get(GLOBAL).json()["shares"] == []


def listing_epochs(listing):
    return {row["id"]: row["share_epoch"] for row in listing["sessions"]}


@pytest.mark.parametrize("changed_sid", SELECTED)
def test_expected_epochs_reject_stale_selection_then_accept_refresh(hub, client, owner, session_ids, changed_sid):
    epochs = listing_epochs(client.get("/api/sessions", headers=owner).json())
    assert epochs == {sid: hub.get_session(sid).share_epoch for sid in session_ids}
    with socket(client, "/api/ws") as control:
        assert listing_epochs(control.receive_json()) == epochs

    # Capture the picker values, then switch one worker generation without
    # changing the runtime ID. Both selected sessions are still shareable.
    selected = {sid: epochs[sid] for sid in reversed(SELECTED)}
    body = {"mode": "collab", "session_ids": SELECTED, "expected_epochs": selected}
    member = hub.get_session(changed_sid)
    member.ingest({"type": "share_boundary"})
    member.attach_status({"share_epoch": "replacement-epoch", "share_mutations_v1": True})
    assert client.post(GLOBAL, headers=owner, json=body).status_code == 409
    assert client.get(GLOBAL, headers=owner).json()["shares"] == []

    fresh = listing_epochs(client.get("/api/sessions", headers=owner).json())
    assert fresh == {**epochs, changed_sid: "replacement-epoch"}
    body["expected_epochs"] = {sid: fresh[sid] for sid in reversed(SELECTED)}
    response = client.post(GLOBAL, headers=owner, json=body)
    assert response.status_code in (200, 201), response.text
    grant = response.json()
    client.cookies.clear()
    base = exchange(client, grant)
    assert_listing(client.get(base + "/api/sessions").json(), SELECTED, "collab")


@pytest.mark.parametrize("keys", [None, (), ("shared",), (*SELECTED, "private"), ("shared", "private")],
                         ids=["null", "empty", "missing", "extra", "wrong-member"])
def test_expected_epochs_when_present_must_cover_exact_selection(hub, client, owner, keys):
    epochs = None if keys is None else {sid: hub.get_session(sid).share_epoch for sid in keys}
    body = {"mode": "read", "session_ids": SELECTED, "expected_epochs": epochs}
    assert client.post(GLOBAL, headers=owner, json=body).status_code in (400, 422)
    assert client.get(GLOBAL, headers=owner).json()["shares"] == []


@pytest.mark.parametrize("expected,status", [({}, 400), ({"shared": "stale"}, 409), ({"shared": "generation-shared"}, 200)])
def test_legacy_singleton_checks_expected_epochs(client, owner, expected, status):
    response = client.post(SHARES, headers=owner, json={"mode": "read", "expected_epochs": expected})
    assert response.status_code == status


@pytest.mark.parametrize("recover", [True, False])
def test_missing_member_probe_suspends_then_recovers_or_retires(hub, client, owner, monkeypatch, recover):
    sid, other = SELECTED
    def record(epoch):
        return {"runtime_id": sid, "name": sid, "share_epoch": epoch, "share_mutations_v1": True}

    current = record(hub.get_session(sid).share_epoch)
    monkeypatch.setattr(server, "list_records", lambda: [dict(current)])
    hub.refresh_records()
    # A detached member is still reachable by grant, but only while status
    # confirms the selected generation. Absence of the status isn't an end.
    hub._sessions.pop(sid)
    grant, base = open_guest(client, owner, "read")
    epoch = current.pop("share_epoch")
    with socket(client, base + "/api/ws") as control:
        assert_listing(control.receive_json(), SELECTED, "read")
        hub.refresh_records()
        assert_listing(control.receive_json(), [other], "read")
        assert_socket_denied(client, session_ws(base, sid))
        listed, = client.get(GLOBAL, headers=owner).json()["shares"]
        assert listed["session_ids"] == SELECTED
        current.update(record(epoch if recover else "different"))
        hub.refresh_records()
        expected = SELECTED if recover else [other]
        assert_listing(control.receive_json(), expected, "read")
    assert_listing(client.get(base + "/api/sessions").json(), expected, "read")
    current.update(record(epoch))
    hub.refresh_records()
    listed, = client.get(GLOBAL, headers=owner).json()["shares"]
    assert listed["id"] == grant["id"] and listed["session_ids"] == expected


def test_singletons_interoperate_between_owner_urls(client, owner):
    legacy = create(client, owner, "read")
    item, = client.get(GLOBAL).json()["shares"]
    assert item["id"] == legacy["id"] and item["session_ids"] == ["shared"]
    assert client.post(f"{GLOBAL}/{legacy['id']}/revoke", headers=owner).is_success
    singleton = issue(client, owner, ["shared"], "collab")
    item, = client.get(SHARES).json()["shares"]
    assert item["id"] == singleton["id"]
    assert client.post(f"{SHARES}/{singleton['id']}/revoke", headers=owner).is_success
    assert client.get(GLOBAL).json()["shares"] == []
    # The legacy URL manages singletons, not an entire group containing its session.
    group = issue(client, owner, SELECTED, "read")
    assert client.get(SHARES).json()["shares"] == []
    assert client.post(f"{SHARES}/{group['id']}/revoke", headers=owner).status_code in DENIED
    assert [share["id"] for share in client.get(GLOBAL).json()["shares"]] == [group["id"]]


@pytest.mark.parametrize("mode", ["read", "collab"])
def test_two_of_three_guest_scope(hub, client, owner, mode):
    grant, base = open_guest(client, owner, mode)
    assert_listing(client.get(base + "/api/sessions").json(), SELECTED, mode)
    with socket(client, base + "/api/ws") as control:
        listing = control.receive_json()
        assert listing["type"] == "sessions"
        assert_listing(listing, SELECTED, mode)
    csrf = {"x-csrf-token": listing["csrf"]}
    for sid in SELECTED:
        with socket(client, session_ws(base, sid)) as ws:
            state = ws.receive_json()
            assert state["type"] == "state" and state["session"] == sid
            ws.send_json({"type": "submit", "text": sid, "action_id": sid})
            ack = ws.receive_json()
            assert ack["type"] == ("accepted" if mode == "collab" else "rejected")
        link = hub.get_session(sid).link
        if mode == "collab":
            link.request.assert_called_with(scoped(hub.get_session(sid), {
                "type": "submit", "text": sid, "action_id": sid, "source": "web",
            }))
        else:
            link.request.assert_not_called()
    assert_socket_denied(client, session_ws(base, "private"))

    for sid in (*SELECTED, "private"):
        file = preview(client, base, sid)
        stop = client.post(f"{base}/api/sessions/{sid}/processes/p1/stop", headers=csrf)
        terminal = base + TERMINAL_WS.format(sid=sid)
        if mode == "collab" and sid in SELECTED:
            assert file.status_code == 200 and file.json()["text"] == sid
            assert stop.is_success
            session = hub.get_session(sid)
            session.link.request.assert_called_with(scoped(session, {"type": "process_stop", "process_id": "p1"}))
            with socket(client, terminal) as ws:
                assert ws.receive_json()["type"] == "replayed"
        else:
            assert file.status_code in DENIED and stop.status_code in DENIED
            assert_socket_denied(client, terminal)
            hub.get_session(sid).link.request.assert_not_called()
    assert client.get(GLOBAL).status_code in DENIED
    body = {"mode": "collab", "session_ids": ["private"]}
    assert client.post(GLOBAL, headers=csrf, json=body).status_code in DENIED
    assert client.post(f"{GLOBAL}/{grant['id']}/revoke", headers=csrf).status_code in DENIED


@pytest.mark.parametrize("transport", ["http", "websocket"])
def test_listing_rebuilt_if_one_member_retires_during_snapshot(hub, client, owner, monkeypatch, transport):
    _, base = open_guest(client, owner, "read")
    listing = hub._control_listing

    def racing_listing(grant):
        frame = listing(grant)
        if SELECTED[0] in grant.members:
            hub.get_session(SELECTED[0]).ingest({"type": "share_boundary"})
        return frame

    monkeypatch.setattr(hub, "_control_listing", racing_listing)
    if transport == "http":
        assert_listing(client.get(base + "/api/sessions").json(), SELECTED[1:], "read")
    else:
        with socket(client, base + "/api/ws") as control:
            assert_listing(control.receive_json(), SELECTED[1:], "read")


@pytest.mark.parametrize("end", ["revoke", "expiry"])
def test_whole_grant_end_closes_idle_members(client, owner, monkeypatch, end):
    if end == "expiry":
        monkeypatch.setattr(sharing, "SHARE_TTL", 2)
    grant, base = open_guest(client, owner, "collab")
    with (
        socket(client, base + "/api/ws") as control,
        socket(client, session_ws(base, "shared")) as first,
        socket(client, session_ws(base, "second")) as second,
        socket(client, base + TERMINAL_WS.format(sid="shared")) as terminal,
    ):
        assert_listing(control.receive_json(), SELECTED, "collab")
        assert first.receive_json()["session"] == "shared"
        assert second.receive_json()["session"] == "second"
        assert terminal.receive_json()["type"] == "replayed"
        assert terminal.receive_json()["type"] == "exit"
        if end == "revoke":
            assert client.post(f"{GLOBAL}/{grant['id']}/revoke", headers=owner).is_success
        for ws in (first, second, terminal, control):
            assert_closed(ws)
    for sid in SELECTED:
        assert preview(client, base, sid).status_code in DENIED
        assert_socket_denied(client, session_ws(base, sid))
    assert_ended(client, base, grant, owner)


@pytest.mark.parametrize("loss", ["identity-change", "termination"])
def test_lost_member_never_rejoins_but_other_member_stays_live(hub, client, owner, monkeypatch, loss):
    monkeypatch.setattr(server, "list_records", lambda: [])  # no live worker probes
    lost, kept = SELECTED
    member = hub.get_session(lost)
    epoch = member.share_epoch
    grant, base = open_guest(client, owner, "collab")
    with (
        socket(client, session_ws(base, lost)) as removed,
        socket(client, session_ws(base, kept)) as survivor,
        socket(client, base + TERMINAL_WS.format(sid=lost)) as removed_terminal,
        socket(client, base + TERMINAL_WS.format(sid=kept)) as kept_terminal,
    ):
        assert removed.receive_json()["session"] == lost
        assert survivor.receive_json()["session"] == kept
        for terminal in (removed_terminal, kept_terminal):
            assert terminal.receive_json()["type"] == "replayed"
            assert terminal.receive_json()["type"] == "exit"

        with socket(client, base + "/api/ws") as control:
            assert_listing(control.receive_json(), SELECTED, "collab")
            if loss == "identity-change":
                member.ingest({"type": "share_boundary"})
                member.ingest({"type": "assistant_message", "data": {"text": "replacement"}})
            else:
                hub._on_link_closed(lost)  # worker exit; refresh sees no surviving record
            assert_closed(removed)
            assert_closed(removed_terminal)
            assert_listing(control.receive_json(), [kept], "collab")
        assert preview(client, base, lost).status_code in DENIED
        assert preview(client, base, kept).json()["text"] == kept
        item, = client.get(GLOBAL, headers=owner).json()["shares"]
        assert item["id"] == grant["id"] and item["session_ids"] == [kept]
        for ws in (survivor, kept_terminal):
            ws.send_json({"type": "ping"})
            assert ws.receive_json()["type"] == "pong"

        # Even the original runtime AND epoch appearing again must not re-add
        # this identity. Both backends resolve normally for the owner.
        member.attach_status({"share_epoch": epoch, "share_mutations_v1": True})
        if loss == "termination":
            with hub._registry_lock:
                hub._sessions[lost] = member
        assert client.get(f"/api/sessions/{lost}/file?path=note.txt", headers=owner).is_success
        exchange(client, grant)  # reopening the same link cannot restore the member
        assert_listing(client.get(base + "/api/sessions").json(), [kept], "collab")
        assert preview(client, base, lost).status_code in DENIED
        assert_socket_denied(client, session_ws(base, lost))
        assert_socket_denied(client, base + TERMINAL_WS.format(sid=lost))

        # A fresh control stream has no pre-boundary list updates queued.
        with socket(client, base + "/api/ws") as control:
            assert_listing(control.receive_json(), [kept], "collab")
            hub.get_session(kept).ingest({"type": "share_boundary"})
            for ws in (survivor, kept_terminal, control):
                assert_closed(ws)
    assert_ended(client, base, grant, owner)
