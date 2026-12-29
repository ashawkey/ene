"""Sharing protocol, exercised through the in-process browser endpoints only."""

import asyncio
from unittest.mock import Mock

import pytest
from fastapi.testclient import TestClient
from starlette.websockets import WebSocketDisconnect

from ene import starred
from ene.hub import server, sharing


ORIGIN = {"origin": "http://testserver"}
SHARES = "/api/sessions/shared/shares"
TERMINAL_WS = "/api/sessions/{sid}/terminals/t1/ws"
DENIED = {401, 403, 404}


@pytest.fixture
def session_ids():
    return ("shared", "private")


@pytest.fixture
def hub(tmp_path, monkeypatch, session_ids):
    monkeypatch.setattr(server, "_local_ipv4", lambda: "127.0.0.1")
    monkeypatch.setattr(server.socket, "getfqdn", lambda: "testserver")
    monkeypatch.setattr(server, "HUB_ORDER_PATH", tmp_path / "order.json")
    monkeypatch.setattr(starred, "STARRED_PATH", tmp_path / "starred.json")
    hub = server.Hub(token="fixture-owner")
    monkeypatch.setattr(hub, "_start_poller", lambda: None)
    # A finished fixture terminal in each session; never launch a PTY.
    terminal = Mock(exit_code=0)
    terminal.subscribe.return_value = (b"", False)
    monkeypatch.setattr(hub.terminals, "get", lambda sid, tid: terminal)
    for sid in session_ids:
        cwd = tmp_path / sid
        cwd.mkdir()
        (cwd / "note.txt").write_text(sid, encoding="utf-8")
        session = server.RemoteSession(sid, {"cwd": str(cwd), "title": sid})
        session.attach_status({"share_epoch": "generation-" + sid, "share_mutations_v1": True})
        session._identity_lock = hub._registry_lock
        session.link = Mock()
        session.link.request.side_effect = lambda message: {"ok": True}
        hub._sessions[sid] = session
    return hub


@pytest.fixture
def client(hub):
    # TestClient has no WS read timeout. A broken idle-socket watchdog should
    # fail the test, not hang CI. 1011 is never an expected authorization close.
    async def bounded_app(scope, receive, send):
        if scope["type"] != "websocket":
            return await hub.app(scope, receive, send)
        try:
            await asyncio.wait_for(hub.app(scope, receive, send), timeout=8)
        except asyncio.TimeoutError:
            await send({"type": "websocket.close", "code": 1011, "reason": "test timeout"})

    with TestClient(bounded_app) as client:
        yield client


@pytest.fixture
def owner(client):
    response = client.post("/api/login", json={"token": "fixture-owner"})
    assert response.status_code == 200
    # Save the credentials so the owner can revoke while a guest is connected
    # to the *same* application loop, without sharing the owner's cookie jar.
    return {
        "cookie": f"ene_web_session={response.cookies['ene_web_session']}",
        "x-csrf-token": response.json()["csrf"],
    }


def create(client, owner, mode):
    response = client.post(SHARES, headers=owner, json={"mode": mode})
    assert response.status_code in (200, 201), response.text
    grant = response.json()
    assert grant["mode"] == mode and grant["token"] and grant["id"]
    return grant


def exchange(client, grant):
    base = f"/s/{grant['id']}"
    response = client.post(base + "/api/exchange", json={"token": grant["token"]}, headers=ORIGIN)
    assert response.status_code == 200, response.text
    assert grant["token"] not in response.text
    cookie, = response.cookies.jar
    assert cookie.path.rstrip("/") == base
    assert cookie.value and cookie.value != grant["token"]
    assert cookie.has_nonstandard_attr("HttpOnly")
    return base


def guest(client, owner, mode):
    grant = create(client, owner, mode)
    client.cookies.clear()
    return exchange(client, grant)


def socket(client, path):
    return client.websocket_connect(path, headers=ORIGIN)


def assert_socket_denied(client, path):
    with pytest.raises(WebSocketDisconnect) as exc:
        with socket(client, path) as ws:
            frame = ws.receive_json()
            pytest.fail(f"Unexpected frame on {path}: {frame['type']}")
    assert exc.value.code in (4403, 4404, 1008)


def assert_scoped(listing):
    assert [s["id"] for s in listing["sessions"]] == ["shared"]
    assert not listing.get("starred")


def test_owner_share_management(client, owner):
    assert client.get(SHARES).json()["shares"] == []
    assert client.post(SHARES, json={"mode": "read"}).status_code == 403  # missing CSRF
    assert client.post(SHARES, headers=owner, json={"mode": "owner"}).status_code in (400, 422)
    read = create(client, owner, "read")
    collab = create(client, owner, "collab")
    listed = client.get(SHARES)
    assert {s["id"]: s["mode"] for s in listed.json()["shares"]} == {
        read["id"]: "read", collab["id"]: "collab",
    }
    for grant in (read, collab):
        assert grant["token"] not in listed.text
    assert all("token" not in s for s in listed.json()["shares"])
    other = "/api/sessions/private/shares"
    assert client.get(other).json()["shares"] == []
    revoke_path = f"/{read['id']}/revoke"
    assert client.post(other + revoke_path, headers=owner).status_code in DENIED
    assert client.post(SHARES + revoke_path).status_code == 403
    revoked = client.post(SHARES + revoke_path, headers=owner)
    assert revoked.is_success and read["token"] not in revoked.text
    assert [s["id"] for s in client.get(SHARES).json()["shares"]] == [collab["id"]]


@pytest.mark.parametrize("mode", ["read", "collab"])
def test_guest_sees_one_session_and_no_owner_routes(hub, client, owner, mode):
    hub._starred = [{"workspace": "private", "conversation_id": "stopped"}]
    base = guest(client, owner, mode)
    assert_scoped(client.get(base + "/api/sessions").json())
    with socket(client, base + "/api/ws") as control:
        initial = control.receive_json()
        assert initial["type"] == "sessions" and initial["share_mode"] == mode
        assert initial["host"] == hub.hostname
        assert_scoped(initial)
        # Owner control sockets get a focus hint after this list update;
        # guests must not get the private session's identifier in a later frame.
        hub._control.publish("session_focus", id="private", source="shared", reason="fork")
        hub._notify_control()
        assert_scoped(control.receive_json())
        control.send_json({"type": "ping"})
        assert control.receive_json()["type"] == "pong"
    assert_socket_denied(client, base + "/api/ws?session=private")
    assert_socket_denied(client, base + TERMINAL_WS.format(sid="private"))
    if mode == "read":
        assert_socket_denied(client, base + TERMINAL_WS.format(sid="shared"))
    assert client.get(base + "/api/sessions/private/file?path=note.txt").status_code in DENIED
    assert client.get(base + SHARES).status_code in DENIED
    assert client.get(SHARES).status_code in DENIED
    assert client.get("/api/sessions").status_code in DENIED
    assert_socket_denied(client, "/api/ws?session=private")


def test_read_share_replay_history_and_actions(hub, client, owner, monkeypatch):
    monkeypatch.setattr(server, "HISTORY_PAGE_EVENTS", 2)
    session = hub.get_session("shared")
    for turn in ("older", "latest"):
        session.ingest({"type": "user_message", "data": {"text": turn}})
        session.ingest({"type": "pending_set", "data": {"id": "draft", "text": "unsent draft"}})
        session.ingest({"type": "assistant_message", "data": {"text": "reply"}})
    base = guest(client, owner, "read")
    with socket(client, base + "/api/ws?session=shared") as ws:
        state = ws.receive_json()
        assert state["type"] == "state" and state["session"] == "shared"
        assert "unsent draft" not in str(state)
        assert ws.receive_json()["data"]["text"] == "latest"
        assert ws.receive_json()["type"] == "assistant_message"
        ws.send_json({"type": "history", "before": state["history_before"]})
        page = ws.receive_json()
        assert page["type"] == "history" and page["session"] == "shared"
        assert [e["data"]["text"] for e in page["events"]] == ["older", "reply"]
        for action in (
            {"type": "submit", "text": "fixture message"},
            {"type": "cancel"},
            {"type": "withdraw_pending", "id": "draft"},
            {"type": "prompt_response", "id": "p1", "answer": "yes"},
            {"type": "prompt_cancel", "id": "p1"},
        ):
            ws.send_json(action)
            assert ws.receive_json()["type"] == "rejected", action
        ws.send_json({"type": "ping"})
        assert ws.receive_json()["type"] == "pong"
    assert client.get(base + "/api/sessions/shared/file?path=note.txt").status_code in DENIED
    # Valid share CSRF: the access mode, not a missing token, denies the POST.
    response = client.post(
        base + "/api/sessions/shared/processes/p1/stop", headers={"x-csrf-token": state["csrf"]}
    )
    assert response.status_code in DENIED
    assert session.link.mock_calls == []


def scoped(session, action):
    return {"type": "share_action", "share_epoch": session.share_epoch, "action": action}


def test_trusted_collab_can_act_only_on_its_session(hub, client, owner):
    base = guest(client, owner, "collab")
    preview = client.get(base + "/api/sessions/shared/file?path=note.txt")
    assert preview.status_code == 200 and preview.json()["text"] == "shared"
    with socket(client, base + "/api/ws?session=shared") as ws:
        state = ws.receive_json()
        assert state["session"] == "shared"
        ws.send_json({"type": "submit", "action_id": "a1", "text": "fixture message"})
        accepted = ws.receive_json()
        assert accepted["type"] == "accepted" and accepted["action_id"] == "a1"
    link = hub.get_session("shared").link
    session = hub.get_session("shared")
    link.request.assert_called_with(scoped(session, {
        "type": "submit", "action_id": "a1", "text": "fixture message", "source": "web",
    }))
    headers = {"x-csrf-token": state["csrf"]}
    stop = "/api/sessions/shared/processes/p1/stop"
    assert client.post(base + stop).status_code == 403
    assert client.post(base + stop, headers=headers).status_code == 200
    link.request.assert_called_with(scoped(session, {"type": "process_stop", "process_id": "p1"}))
    assert client.post(base + stop.replace("shared", "private"), headers=headers).status_code in DENIED
    assert hub.get_session("private").link.mock_calls == []
    assert client.post(base + SHARES, headers=headers, json={"mode": "collab"}).status_code in DENIED


@pytest.mark.parametrize("command", ["/resume", "/agents"])
def test_collab_rejects_owner_command_without_forwarding(hub, client, owner, command):
    base = guest(client, owner, "collab")
    with socket(client, base + "/api/ws?session=shared") as ws:
        assert ws.receive_json()["session"] == "shared"
        ws.send_json({"type": "submit", "text": command, "action_id": "command-1"})
        reply = ws.receive_json()
        assert reply["type"] == "rejected" and reply["action_id"] == "command-1"
    assert hub.get_session("shared").link.mock_calls == []


def test_submit_dedup_does_not_cross_member_epoch_or_owner(hub, client, owner):
    session = hub.get_session("shared")
    message = {"type": "submit", "text": "hello", "action_id": "same-id"}

    def submit(base):
        with socket(client, base + "/api/ws?session=shared") as ws:
            assert ws.receive_json()["type"] == "state"
            ws.send_json(message)
            return ws.receive_json()

    for generation in ("first", "second"):
        session.ingest({"type": "share_boundary"})
        session.attach_status({"share_epoch": generation, "share_mutations_v1": True})
        base = exchange(client, create(client, owner, "collab"))
        assert submit(base) == {"type": "accepted", "action_id": "same-id"}
        assert submit(base) == {"type": "accepted", "action_id": "same-id", "duplicate": True}
    assert submit("") == {"type": "accepted", "action_id": "same-id"}
    assert [call.args[0].get("share_epoch") for call in session.link.request.call_args_list] == ["first", "second", None]


def test_collab_command_policy_uses_worker_input_parsing(monkeypatch):
    # Exercise parsing with a fixture command, independent of the real policy list.
    monkeypatch.setattr(server, "_OWNER_ONLY_COMMANDS", {"/fixture"})
    for text in (" /Fixture arg ", "/wait 1s /fixture", "@/fixture"):
        assert server._collab_submit_error(text)
    for text in ("discuss /fixture", "/wait 1s read @note.txt", "@/fixture/note.txt", "/help"):
        assert server._collab_submit_error(text) is None


def test_collab_event_projection_omits_owner_picker_contents_and_answers():
    def event(event_type, **data):
        return server.AgentEvent(7, event_type, data, 0.0)

    assert server._browser_event(event("prompt_open", kind="select"), "collab") is None
    closed = server._browser_event(event("prompt_resolved", id="p1", answer="typed answer"), "collab")
    assert closed["data"] == {"id": "p1"}
    for command in (None, "/login", "/agents"):
        assert server._browser_event(event("output", command=True, command_name=command), "collab") is None
    assert server._browser_event(event("output", command=True, command_name="/help"), "collab")


@pytest.mark.parametrize("kind", ["text", "select", "choice"])
def test_collab_prompt_actions_use_active_kind_and_id(hub, client, owner, kind):
    session = hub.get_session("shared")
    session.attach_status({
        "share_epoch": "fixture-conversation", "share_mutations_v1": True, "operation_id": "op",
        "active_prompt": {"id": "p1", "kind": kind, "options": [{"label": "ok"}], "allow_other": True},
    })
    base = guest(client, owner, "collab")
    with socket(client, base + "/api/ws?session=shared") as ws:
        prompt = ws.receive_json()["prompt"]
        if kind == "choice":
            assert prompt["kind"] == kind
        else:
            assert prompt is None
        for prompt_id in ("stale", "p1"):
            allowed = kind == "choice" and prompt_id == "p1"
            for action in (
                {"type": "prompt_response", "answer": '{"selected": [], "other": "ok"}'},
                {"type": "prompt_cancel"},
            ):
                payload = {**action, "id": prompt_id}
                ws.send_json(payload)
                ack = ws.receive_json()
                assert ack["type"] == "prompt_ack" and ack["ok"] is allowed
                if allowed:
                    session.link.request.assert_called_once_with(scoped(session, {**payload, "source": "web"}))
                else:
                    assert session.link.mock_calls == []
                session.link.reset_mock()
        # Operation cancellation may dismiss a question too.
        ws.send_json({"type": "cancel", "operation_id": "op"})
        ack = ws.receive_json()
        assert ack["type"] == "cancel_ack" and ack["ok"] is (kind == "choice")
        if kind != "choice":
            assert ack["error"] == "Only the owner can dismiss this prompt."
            assert session.link.mock_calls == []


def test_dispatched_guest_attachment_survives_revocation_before_worker_ack(hub, client, owner, monkeypatch):
    issued = create(client, owner, "collab")
    grant = hub._shares.get(issued["id"], "shared")
    session = hub.get_session("shared")
    sent, unsent = ("workspace", "sent.txt"), ("workspace", "unused.txt")
    hub._attachments["shared"] = {sent, unsent}
    deleted = Mock()
    monkeypatch.setattr(server.hubtransfers, "delete_attachment", deleted)

    def accept(_message):
        # The worker has accepted the text. Neither closing its socket nor
        # ending the session before the reply makes its attachments 'unsent'.
        hub._shares.revoke(issued["id"])
        hub._discard_attachments("shared")
        return {"ok": True}

    session.link.request.side_effect = accept
    assert hub._member_request(grant, "shared", session.link, {"type": "submit", "text": "See @sent.txt"})["ok"]
    deleted.assert_called_once_with(*unsent)


def test_terminal_ws_requires_matching_collab_grant_until_revoked(hub, client, owner, monkeypatch):
    # Model a live but idle terminal. Both target IDs resolve, so a denial
    # cannot pass just because the requested terminal does not exist.
    terminal = Mock(cols=80, rows=24)
    terminal.subscribe.return_value = (b"", True)
    terminal.foreground_busy.return_value = False
    monkeypatch.setattr(hub.terminals, "get", lambda sid, tid: terminal)

    read = create(client, owner, "read")
    collab = create(client, owner, "collab")
    client.cookies.clear()
    read_base = exchange(client, read)
    collab_base = exchange(client, collab)
    shared_terminal = TERMINAL_WS.format(sid="shared")
    assert_socket_denied(client, read_base + shared_terminal)
    assert_socket_denied(client, collab_base + TERMINAL_WS.format(sid="private"))
    terminal.subscribe.assert_not_called()

    with socket(client, collab_base + shared_terminal) as ws:
        assert ws.receive_json()["type"] == "replayed"
        ws.send_json({"type": "ping"})
        while (frame := ws.receive_json())["type"] != "pong":
            assert frame["type"] in ("foreground", "size")
        terminal.subscribe.assert_called_once()
        assert client.post(f"{SHARES}/{collab['id']}/revoke", headers=owner).is_success
        # No client input or terminal output to trigger the authorization check.
        with pytest.raises(WebSocketDisconnect) as exc:
            ws.receive_json()
        assert exc.value.code == 4403
    terminal.unsubscribe.assert_called_once_with(*terminal.subscribe.call_args.args)
    assert_socket_denied(client, collab_base + shared_terminal)
    assert_scoped(client.get(read_base + "/api/sessions").json())


def test_owner_cookie_never_substitutes_for_share_access(client, owner):
    grant = create(client, owner, "read")
    base = f"/s/{grant['id']}"
    for prefix in (base, "/s/unknown-grant"):
        assert client.get(prefix + "/api/sessions").status_code in DENIED
        assert_socket_denied(client, prefix + "/api/ws")
    for body in ({}, {"token": "incorrect"}):
        response = client.post(base + "/api/exchange", json=body, headers=ORIGIN)
        assert response.status_code in {400, 401, 403, 404, 422}
        assert client.get(base + "/api/sessions").status_code in DENIED
    exchange(client, grant)  # both cookies in the same browser
    assert_scoped(client.get(base + "/api/sessions").json())
    assert_socket_denied(client, base + "/api/ws?session=private")
    assert {s["id"] for s in client.get("/api/sessions").json()["sessions"]} == {"shared", "private"}
    share_cookie, = [c for c in client.cookies.jar if c.path.rstrip("/") == base]
    client.cookies.set(share_cookie.name, "invalid", domain=share_cookie.domain, path=share_cookie.path)
    assert client.get(base + "/api/sessions").status_code in DENIED
    assert_socket_denied(client, base + "/api/ws?session=shared")


def test_share_reconnect_stays_after_reset_and_omits_command_output(hub, client, owner):
    session = hub.get_session("shared")
    for kind, data in [
        ("user_message", {"text": "superseded"}),
        ("assistant_message", {"text": "superseded reply"}),
        ("timeline_reset", {}),
        ("output", {"command": True, "text": "account command output"}),
        ("assistant_message", {"text": "current reply"}),
    ]:
        session.ingest({"type": kind, "data": data})
    # The owner has authorized a fresh share for the current generation.
    session.attach_status({"share_epoch": "new-fixture-conversation", "share_mutations_v1": True})
    base = guest(client, owner, "read")
    listing = client.get(base + "/api/sessions").json()["sessions"][0]
    assert not listing["cwd"] and not listing.get("background")
    with socket(client, base + "/api/ws?session=shared&after=1") as ws:
        assert ws.receive_json()["type"] == "state"
        assert ws.receive_json()["data"]["text"] == "current reply"
        ws.send_json({"type": "history", "before": 6})
        assert [item["type"] for item in ws.receive_json()["events"]] == ["assistant_message"]


@pytest.mark.parametrize("ends_by", ["revoke", "expiry"])
def test_share_end_closes_idle_sockets_not_owner(client, owner, monkeypatch, ends_by):
    if ends_by == "expiry":
        monkeypatch.setattr(sharing, "SHARE_TTL", 2)
    grant = create(client, owner, "collab")
    with socket(client, "/api/ws?session=private") as owner_ws:
        assert owner_ws.receive_json()["session"] == "private"
        client.cookies.clear()
        base = exchange(client, grant)
        with (
            socket(client, base + "/api/ws") as control,
            socket(client, base + "/api/ws?session=shared") as session,
            socket(client, base + TERMINAL_WS.format(sid="shared")) as terminal,
        ):
            assert_scoped(control.receive_json())
            assert session.receive_json()["session"] == "shared"
            assert terminal.receive_json()["type"] == "replayed"
            assert terminal.receive_json()["type"] == "exit"
            if ends_by == "revoke":
                assert client.post(f"{SHARES}/{grant['id']}/revoke", headers=owner).is_success
            # No further guest traffic: every idle channel must close itself.
            for ws in (control, session, terminal):
                with pytest.raises(WebSocketDisconnect) as exc:
                    ws.receive_json()
                assert exc.value.code in (4403, 4404, 1008)
        assert client.get(base + "/api/sessions").status_code in DENIED
        retry = client.post(base + "/api/exchange", json={"token": grant["token"]}, headers=ORIGIN)
        assert retry.status_code in DENIED
        owner_ws.send_json({"type": "ping"})
        assert owner_ws.receive_json()["type"] == "pong"


def test_shared_viewers_counted_across_owner_and_guest_modes(hub, client, owner):
    read_grant = create(client, owner, "read")
    collab_grant = create(client, owner, "collab")
    read_base = exchange(client, read_grant)
    collab_base = exchange(client, collab_grant)

    def viewers_from(control):
        frame = control.receive_json()
        assert frame["type"] == "sessions"
        return next(item["viewers"] for item in frame["sessions"] if item["id"] == "shared")

    with (
        socket(client, "/api/ws") as owner_control,
        socket(client, read_base + "/api/ws") as read_control,
        socket(client, collab_base + "/api/ws") as collab_control,
    ):
        assert viewers_from(owner_control) == 0
        assert viewers_from(read_control) == 0
        assert viewers_from(collab_control) == 0
        with socket(client, "/api/ws?session=shared&active=1") as owner_ws:
            assert owner_ws.receive_json()["viewers"] == 1
            assert viewers_from(owner_control) == 1
            assert viewers_from(read_control) == 1
            assert viewers_from(collab_control) == 1
            with socket(client, read_base + "/api/ws?session=shared&active=1") as read_ws:
                assert read_ws.receive_json()["viewers"] == 2
                assert viewers_from(owner_control) == 2
                assert viewers_from(read_control) == 2
                assert viewers_from(collab_control) == 2
                assert client.get(read_base + "/api/sessions").json()["sessions"][0]["viewers"] == 2
                with socket(client, collab_base + "/api/ws?session=shared&active=0") as collab_ws:
                    assert collab_ws.receive_json()["viewers"] == 2
                    collab_ws.send_json({"type": "visibility", "active": True})
                    assert viewers_from(owner_control) == 3
                    assert viewers_from(read_control) == 3
                    assert viewers_from(collab_control) == 3
                    read_ws.send_json({"type": "visibility", "active": False})
                    assert viewers_from(owner_control) == 2
                    assert viewers_from(read_control) == 2
                    assert viewers_from(collab_control) == 2
                    read_ws.send_json({"type": "visibility", "active": True})
                    assert viewers_from(owner_control) == 3
                    assert viewers_from(read_control) == 3
                    assert viewers_from(collab_control) == 3
                assert viewers_from(owner_control) == 2
                assert viewers_from(read_control) == 2
                assert viewers_from(collab_control) == 2
            assert viewers_from(owner_control) == 1
            assert viewers_from(read_control) == 1
            assert viewers_from(collab_control) == 1
        assert viewers_from(owner_control) == 0
        assert viewers_from(read_control) == 0
        assert viewers_from(collab_control) == 0

    # A detached member in a read share still serializes cleanly with 0 viewers.
    hub._records.append({
        "runtime_id": "detached", "name": "detached", "workspace": "/tmp",
        "attached": False, "share_epoch": "generation-detached", "share_mutations_v1": True,
    })
    detached_grant = client.post(
        "/api/shares", headers=owner, json={"mode": "read", "session_ids": ["detached"]}
    ).json()
    detached_base = exchange(client, detached_grant)
    assert client.get(detached_base + "/api/sessions").json()["sessions"][0]["viewers"] == 0
