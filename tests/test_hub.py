import inspect
import json
import os
import socket
import threading
import time
from types import SimpleNamespace

import pytest

pytest.importorskip("fastapi")
pytest.importorskip("uvicorn")

from fastapi.testclient import TestClient
from starlette.websockets import WebSocketDisconnect

from ene.hub import server as hub_module
from ene import live
from ene.hub.server import Hub, RemoteSession
from ene.live_worker import Worker
from ene.utils.io import EventHub


def make_hub():
    return Hub(token="correct-token")


@pytest.fixture(autouse=True)
def isolated_order(tmp_path, monkeypatch):
    """Keep the saved sidebar order and starred index away from the developer's real ones."""
    from ene import starred as starred_module

    path = tmp_path / "hub-order.json"
    monkeypatch.setattr(hub_module, "HUB_ORDER_PATH", path)
    monkeypatch.setattr(starred_module, "STARRED_PATH", tmp_path / "starred.json")
    return path


class FakeWorker:
    """A real worker control listener with a stubbed agent.

    Exercises the actual attach/detach/action protocol the hub speaks, without
    starting a provider-backed agent process.
    """

    def __init__(self, runtime_id="runtime-1", name="w1", workspace="/tmp/ws"):
        worker = Worker({"runtime_id": runtime_id, "workspace": workspace, "token": "worker-token"})
        # This is an in-process test double, never exit pytest on its behalf.
        worker._force_exit_after_timeout = lambda: None
        worker._status = lambda: {
            "runtime_id": runtime_id,
            "name": name,
            "workspace": workspace,
            "attached": worker.terminal_attached,
            "attached_by": worker.attachment_owner,
            "share_epoch": worker._share_epoch,
            "share_mutations_v1": True,
            "process_status": self.process_status,
        }
        self.process_status = ""
        self.worker = worker
        self.events = worker.events
        self.inputs = worker.inputs
        self._server = socket.socket()
        self._server.bind(("127.0.0.1", 0))
        self._server.listen()
        self.record = {
            "runtime_id": runtime_id,
            "name": name,
            "workspace": workspace,
            "model": "m",
            "conversation_id": "conv",
            "status": "ready",
            "port": self._server.getsockname()[1],
            "token": "worker-token",
            "created_at": time.time(),
        }
        threading.Thread(target=self._accept, daemon=True).start()

    def _accept(self):
        while not self.worker.stop_event.is_set():
            try:
                conn, _ = self._server.accept()
            except OSError:
                return
            threading.Thread(
                target=self.worker._handle, args=(conn,), daemon=True
            ).start()

    @property
    def attached_by(self):
        return self.worker.attachment_owner

    def attach_terminal(self):
        """Take the slot as a terminal would, and return the open socket."""
        sock = live.connect(self.record, "attach", client="terminal")
        live.recv_frame(sock)
        return sock

    def stop_serving(self):
        """Close client connections the way a shutting-down worker does."""
        self.worker.stop_event.set()
        for connection in list(self.worker.connections):
            try:
                connection.shutdown(socket.SHUT_RDWR)
            except OSError:
                pass
            connection.close()

    def close(self):
        self.stop_serving()
        self._server.close()


def wait_until(predicate, timeout=5):
    deadline = time.time() + timeout
    while time.time() < deadline:
        if predicate():
            return True
        time.sleep(0.02)
    return False


def receive_type(sock, event_type, limit=10):
    for _ in range(limit):
        message = sock.receive_json()
        if message.get("type") == event_type:
            return message
    raise AssertionError(f"Did not receive {event_type!r}")


def add_session(hub, session_id="s1", **meta):
    """Register an attached session directly, without a worker behind it."""
    meta.setdefault("title", "proj · model")
    meta.setdefault("cwd", "/proj")
    meta.setdefault("model", "model")
    meta.setdefault("host", "box")
    session = RemoteSession(session_id, meta)
    hub._sessions[session_id] = session
    return session


def free_port():
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def ws_header_kwargs(websockets, headers):
    params = inspect.signature(websockets.connect).parameters
    if "additional_headers" in params:
        return {"additional_headers": headers}
    return {"extra_headers": headers}


# -- static / auth (browser surface) ---------------------------------------

def test_hub_binds_all_interfaces_and_builds_network_urls(monkeypatch):
    monkeypatch.setattr("ene.hub.server._local_ipv4", lambda: "192.168.1.25")
    monkeypatch.setattr(socket, "getfqdn", lambda: "ene.example.com")
    hub = make_hub()
    assert hub.host == "0.0.0.0"
    assert hub.ipv4_url == "http://192.168.1.25:8765"
    assert hub.fqdn_url == "http://ene.example.com:8765"


def test_login_rejects_bad_tokens():
    hub = make_hub()
    with TestClient(hub.app) as client:
        assert client.post("/api/login", json={"token": "wrong"}).status_code == 401
        # Non-ASCII tokens must be a clean 401, not a compare_digest TypeError.
        assert client.post("/api/login", json={"token": "秘密"}).status_code == 401
        response = client.post("/api/login", json={"token": "correct-token"})
        assert response.status_code == 200
        assert response.cookies.get("ene_web_session")
        assert "Secure" not in response.headers["set-cookie"]


def test_sessions_endpoint_requires_auth_and_lists():
    hub = make_hub()
    add_session(hub, "s1")
    with TestClient(hub.app) as client:
        assert client.get("/api/sessions").status_code == 403
        client.post("/api/login", json={"token": "correct-token"})
        listed = client.get("/api/sessions").json()["sessions"]
        assert [s["id"] for s in listed] == ["s1"]


# -- browser websockets ----------------------------------------------------

def test_per_session_state_and_event_replay():
    hub = make_hub()
    session = add_session(hub, "s1")
    # The authoritative state must retain status even after its event falls out
    # of the bounded replay window.
    session.events = EventHub(max_events=1)
    session.ingest({
        "type": "process_status",
        "data": {
            "running": 1, "finished": 0, "text": "1/1 running processes",
            "processes": [{
                "process_id": "1", "label": "tests",
                "elapsed_seconds": 4, "last_line": "collecting",
            }],
        },
    })
    session.commands = {"help": "Show help"}
    session.events.publish("system", text="ready")
    with TestClient(hub.app) as client:
        response = client.post("/api/login", json={"token": "correct-token"})
        csrf = response.json()["csrf"]
        with client.websocket_connect(
            "/api/ws?session=s1&after=0", headers={"origin": "http://testserver"}
        ) as sock:
            state = receive_type(sock, "state")
            assert state["csrf"] == csrf
            assert state["session"] == "s1"
            assert state["process_status"] == "1/1 running processes"
            assert state["processes"]["processes"][0]["label"] == "tests"
            assert state["commands"] == {"help": "Show help"}
            assert state["detail_from"] == session.events.oldest_seq
            assert state["history_before"] is None
            assert receive_type(sock, "system")["data"]["text"] == "ready"


def test_browser_replays_newest_page_and_pages_back(monkeypatch):
    monkeypatch.setattr("ene.hub.server.HISTORY_PAGE_EVENTS", 3)
    hub = make_hub()
    session = add_session(hub, "s1")
    for turn in range(3):
        session.events.publish("user_message", text=f"q{turn}", source="web")
        session.events.publish("tool_start", name="read_file")
        session.events.publish("tool_result", text="ok")
        session.events.publish("assistant_message", text=f"a{turn}")
    with TestClient(hub.app) as client:
        login(client)
        with client.websocket_connect(
            "/api/ws?session=s1&after=0", headers={"origin": "http://testserver"}
        ) as sock:
            state = receive_type(sock, "state")
            # The newest page is extended back to its turn's user message.
            assert state["replay_from"] == 9
            assert state["history_before"] == 9
            assert state["detail_from"] is None
            assert receive_type(sock, "user_message")["data"]["text"] == "q2"
            sock.send_json({"type": "history", "before": 9})
            page = receive_type(sock, "history")
            assert page["stream_id"] == session.events.stream_id
            assert [event["seq"] for event in page["events"]] == [5, 6, 7, 8]
            assert page["history_before"] == 5
            sock.send_json({"type": "history", "before": 5})
            page = receive_type(sock, "history")
            assert [event["seq"] for event in page["events"]] == [1, 2, 3, 4]
            assert page["history_before"] is None


def test_browser_pages_back_into_the_transcript(monkeypatch):
    monkeypatch.setattr("ene.hub.server.HISTORY_PAGE_EVENTS", 2)
    hub = make_hub()
    session = add_session(hub, "s1")
    session.events = EventHub(max_events=3, keep_transcript=True)
    for turn in range(3):
        session.events.publish("user_message", text=f"q{turn}", source="web")
        session.events.publish("tool_result", text="ok")
    with TestClient(hub.app) as client:
        login(client)
        with client.websocket_connect(
            "/api/ws?session=s1&after=0", headers={"origin": "http://testserver"}
        ) as sock:
            state = receive_type(sock, "state")
            assert state["replay_from"] == 5
            assert state["history_before"] == 5
            assert state["detail_from"] == 4
            sock.send_json({"type": "history", "before": 5})
            page = receive_type(sock, "history")
            assert [event["data"]["text"] for event in page["events"]] == ["q1", "ok"]
            assert page["history_before"] == 3
            sock.send_json({"type": "history", "before": 3})
            page = receive_type(sock, "history")
            # The evicted tool result is gone; the question remains.
            assert [event["data"]["text"] for event in page["events"]] == ["q0"]
            assert page["history_before"] is None
            assert page["detail_from"] == 4


def test_browser_websockets_answer_heartbeats():
    hub = make_hub()
    add_session(hub, "s1")
    with TestClient(hub.app) as client:
        client.post("/api/login", json={"token": "correct-token"})
        headers = {"origin": "http://testserver"}
        with client.websocket_connect("/api/ws", headers=headers) as control:
            listing = receive_type(control, "sessions")
            assert listing["host"] == hub.hostname
            control.send_json({"type": "ping"})
            assert receive_type(control, "pong")["type"] == "pong"
            # A malformed frame must not tear down the control channel.
            control.send_text("not json")
            control.send_json({"type": "ping"})
            assert receive_type(control, "pong")["type"] == "pong"
        with client.websocket_connect("/api/ws?session=s1", headers=headers) as session:
            assert receive_type(session, "state")["type"] == "state"
            session.send_json({"type": "ping"})
            assert receive_type(session, "pong")["type"] == "pong"


def test_websocket_requires_same_origin():
    hub = make_hub()
    add_session(hub, "s1")
    with TestClient(hub.app) as client:
        client.post("/api/login", json={"token": "correct-token"})
        with client.websocket_connect(
            "/api/ws?session=s1", headers={"origin": "https://attacker.example"}
        ) as sock:
            with pytest.raises(WebSocketDisconnect) as exc:
                sock.receive_json()
        assert exc.value.code == 4400


def test_logout_closes_all_sockets_for_only_that_login(monkeypatch):
    hub = make_hub()
    add_session(hub, "s1")
    monkeypatch.setattr(hub, "_start_poller", lambda: None)
    forwarded = []

    async def forward(session_id, payload):
        forwarded.append(payload)
        return True

    monkeypatch.setattr(hub, "_forward_to_worker", forward)
    origin = {"origin": "http://testserver"}
    with TestClient(hub.app) as client:
        csrf = login(client)
        first_cookie = client.cookies.get("ene_web_session")
        with client.websocket_connect("/api/ws", headers=origin) as control:
            receive_type(control, "sessions")
            with client.websocket_connect("/api/ws?session=s1", headers=origin) as session:
                receive_type(session, "state")
                login(client)
                with client.websocket_connect("/api/ws", headers=origin) as other_login:
                    receive_type(other_login, "sessions")
                    response = client.post("/api/logout", headers={
                        "cookie": f"ene_web_session={first_cookie}",
                        "x-csrf-token": csrf,
                    })
                    assert response.status_code == 200
                    assert client.get("/api/sessions", headers={
                        "cookie": f"ene_web_session={first_cookie}",
                    }).status_code == 403
                    # An idle control socket closes without another heartbeat.
                    with pytest.raises(WebSocketDisconnect) as exc:
                        control.receive_json()
                    assert exc.value.code == 4403
                    with pytest.raises(WebSocketDisconnect) as exc:
                        session.send_json({"type": "submit", "text": "after logout"})
                        session.receive_json()
                    assert exc.value.code == 4403
                    assert forwarded == []
                    other_login.send_json({"type": "ping"})
                    assert receive_type(other_login, "pong")["type"] == "pong"


@pytest.mark.parametrize("channel", ["", "?session=s1"])
def test_expired_login_closes_idle_browser_sockets(monkeypatch, channel):
    monkeypatch.setattr("ene.hub.server.SESSION_TTL", 1)
    hub = make_hub()
    add_session(hub, "s1")
    monkeypatch.setattr(hub, "_start_poller", lambda: None)
    with TestClient(hub.app) as client:
        login(client)
        with client.websocket_connect("/api/ws" + channel, headers={"origin": "http://testserver"}) as sock:
            receive_type(sock, "state" if channel else "sessions")
            with pytest.raises(WebSocketDisconnect) as exc:
                sock.receive_json()
            assert exc.value.code == 4403


def test_evicted_login_closes_existing_socket(monkeypatch):
    monkeypatch.setattr("ene.hub.server.MAX_SESSIONS", 1)
    hub = make_hub()
    monkeypatch.setattr(hub, "_start_poller", lambda: None)
    with TestClient(hub.app) as client:
        login(client)
        with client.websocket_connect("/api/ws", headers={"origin": "http://testserver"}) as sock:
            receive_type(sock, "sessions")
            login(client)
            with pytest.raises(WebSocketDisconnect) as exc:
                sock.receive_json()
            assert exc.value.code == 4403
            assert client.get("/api/sessions").status_code == 200


def test_expired_socket_cannot_forward_actions_while_watcher_is_waiting(monkeypatch):
    hub = make_hub()
    add_session(hub, "s1")
    monkeypatch.setattr(hub, "_start_poller", lambda: None)
    forwarded = []

    async def forward(session_id, payload):
        forwarded.append(payload)
        return True

    monkeypatch.setattr(hub, "_forward_to_worker", forward)
    with TestClient(hub.app) as client:
        login(client)
        login_id = client.cookies.get("ene_web_session")
        with client.websocket_connect("/api/ws?session=s1", headers={"origin": "http://testserver"}) as sock:
            receive_type(sock, "state")
            # Advance expiry without waking the watchdog: the action handler
            # must independently check authorization before forwarding input.
            with hub._login_lock:
                _, csrf = hub._logins[login_id]
                hub._logins[login_id] = (time.time() - 1, csrf)
            sock.send_json({"type": "submit", "text": "expired"})
            with pytest.raises(WebSocketDisconnect) as exc:
                sock.receive_json()
            assert exc.value.code == 4403
            assert forwarded == []


def test_browser_can_cancel_a_prompt(monkeypatch):
    hub = make_hub()
    add_session(hub, "s1")
    monkeypatch.setattr(hub, "_start_poller", lambda: None)
    forwarded = []

    async def forward(session_id, payload):
        forwarded.append(payload)
        return True

    monkeypatch.setattr(hub, "_forward_to_worker", forward)
    with TestClient(hub.app) as client:
        login(client)
        with client.websocket_connect("/api/ws?session=s1", headers={"origin": "http://testserver"}) as sock:
            receive_type(sock, "state")
            sock.send_json({"type": "prompt_cancel", "id": "p1"})
            assert receive_type(sock, "prompt_ack")["ok"] is True
    assert forwarded == [{"type": "prompt_cancel", "id": "p1"}]


# -- RemoteSession derived-state unit --------------------------------------

def test_remote_session_tracks_context_status_for_authoritative_state():
    session = RemoteSession("s1", {})
    session.ingest({
        "type": "context_status",
        "data": {
            "context_tokens": 96_000,
            "context_limit": 128_000,
            "input_tokens": 200_000,
            "output_tokens": 4_000,
            "cached_tokens": 150_000,
        },
    })

    assert session.context_status == {
        "context_tokens": 96_000,
        "context_limit": 128_000,
        "input_tokens": 200_000,
        "output_tokens": 4_000,
        "cached_tokens": 150_000,
    }


def test_remote_session_summary_follows_model_switches():
    session = RemoteSession("s1", {"model": "fast"})
    session.ingest({"type": "model_changed", "data": {"model": "smart"}})
    assert session.summary()["model"] == "smart"
    session.hydrate({"model": "deep"})
    assert session.summary()["model"] == "deep"


def test_remote_session_preserves_model_marker_on_hydration_and_events():
    session = RemoteSession("s1", {})
    context = {"context_tokens": 0, "model": "gpt-6-sol", "model_icon": "🔷"}
    session.hydrate({"context_status": context})
    assert session.context_status["model_icon"] == "🔷"
    assert session.context_status["model"] == "gpt-6-sol"

    context.update(model="deepseek-v4", model_icon="🐋")
    session.ingest({"type": "context_status", "data": context})
    assert session.context_status["model_icon"] == "🐋"
    session.ingest({"type": "thinking_start", "data": context})
    session.ingest({"type": "thinking_stop", "data": {}})
    assert session.context_status["model"] == "deepseek-v4"
    assert session.context_status["model_icon"] == "🐋"

    session.ingest({
        "type": "context_status",
        "data": {**context, "reasoning_effort": "low", "reasoning_efforts": ["low", "high", "max"]},
    })
    assert session.context_status["reasoning_effort"] == "low"
    assert session.context_status["reasoning_efforts"] == ["low", "high", "max"]


def test_remote_session_tracks_latest_indicator_for_authoritative_state():
    session = RemoteSession("s1", {})
    session.ingest({
        "type": "thinking_start",
        "data": {"label": "Batch", "suffix": "0/4 completed"},
    })
    session.ingest({
        "type": "thinking_update",
        "data": {"suffix": "2/4 completed\n├ 3 · c\n└ 4 · d"},
    })
    assert session.active_indicator == {
        "label": "Batch", "suffix": "2/4 completed\n├ 3 · c\n└ 4 · d"
    }

    session.ingest({"type": "thinking_stop", "data": {}})
    assert session.active_indicator is None


def test_remote_session_tracks_commands_for_authoritative_state():
    session = RemoteSession("s1", {})
    session.ingest({
        "type": "commands",
        "data": {"commands": {"help": "Show help", "review": "Skill — Review code"}},
    })
    assert session.commands == {
        "help": "Show help",
        "review": "Skill — Review code",
        **hub_module.HUB_COMMANDS,
    }


def test_remote_session_tracks_process_status_for_authoritative_state():
    session = RemoteSession("s1", {})
    session.ingest({
        "type": "process_status",
        "data": {
            "running": 1,
            "finished": 2,
            "text": "1/3 running processes",
            "processes": [{
                "process_id": "1", "label": "tests",
                "elapsed_seconds": 4, "last_line": "collecting",
            }],
        },
    })
    assert session.process_status == "1/3 running processes"
    assert session.processes["processes"][0]["label"] == "tests"

    session.ingest({
        "type": "process_status",
        "data": {"running": 0, "finished": 3, "text": ""},
    })
    assert session.process_status == ""
    assert session.processes == {"running": 0, "finished": 3, "processes": []}


def test_remote_session_hydrates_state_from_attach_payload():
    """A browser attaching mid-round must see live state before any new event."""
    session = RemoteSession("s1", {})
    session.hydrate({
        "name": "review",
        "conversation_id": "conv-1",
        "operation_id": "op-1",
        "process_status": "1/2 running processes",
        "processes": {
            "running": 1, "finished": 1,
            "processes": [{
                "process_id": "1", "label": "tests",
                "elapsed_seconds": 4, "last_line": "collecting",
            }],
        },
        "context_status": {"context_tokens": 10, "context_limit": 100},
        "active_indicator": {"label": "Executing", "started_at": 5.0},
        "commands": {"help": "Show help", "review": "Skill — Review code"},
        "active_prompt": {
            "id": "p1", "kind": "select", "message": "Pick",
            "choices": ["a", "b"], "default": "a",
        },
        "pending": {"id": "s1", "text": "queued", "source": "terminal"},
    })

    assert session.operation_id == "op-1"
    assert session.process_status == "1/2 running processes"
    assert session.processes["processes"][0]["last_line"] == "collecting"
    assert session.context_status["context_tokens"] == 10
    assert session.active_indicator == {"label": "Executing", "started_at": 5.0}
    assert session.commands == {
        "help": "Show help",
        "review": "Skill — Review code",
        **hub_module.HUB_COMMANDS,
    }
    assert session.prompt["choices"] == ["a", "b"]
    assert session.pending["text"] == "queued"
    assert session.summary()["name"] == "review"
    assert session.summary()["conversation_id"] == "conv-1"
    # An open question outranks the running round: the user must answer.
    assert session.summary()["state"] == "input"
    session.ingest({"type": "prompt_resolved", "data": {"id": "p1"}})
    assert session.summary()["state"] == "working"


# -- live worker attachment (real loopback protocol) -----------------------

def test_hub_attaches_streams_and_detaches_a_worker():
    worker = FakeWorker()
    worker.process_status = "1/1 running processes"
    worker.events.publish("system", text="worker online")
    hub = make_hub()
    hub._records = [worker.record]
    try:
        session = hub.attach_session("runtime-1")

        # Attach payload hydrates derived state, and replay reaches browsers.
        assert session.process_status == "1/1 running processes"
        assert worker.attached_by == "web"
        assert wait_until(lambda: session.events.latest_seq >= 1)
        assert [event.type for event in session.events.snapshot()] == ["system"]

        # Live events keep flowing to the hub-local stream.
        worker.events.publish("assistant_message", text="hello")
        assert wait_until(
            lambda: any(
                event.type == "assistant_message"
                for event in session.events.snapshot()
            )
        )

        # A browser action reaches the worker's broker, tagged as web input.
        import asyncio

        forwarded = asyncio.new_event_loop().run_until_complete(
            hub._forward_to_worker(
                "runtime-1", {"type": "submit", "text": "yo", "action_id": "a1"}
            )
        )
        assert forwarded is True
        assert wait_until(lambda: worker.inputs.pending)
        item = worker.inputs.get_nowait()
        assert (item.text, item.source, item.action_id) == ("yo", "web", "a1")

        # Detaching releases the slot without stopping the worker.
        assert hub.detach_session("runtime-1") is True
        assert wait_until(lambda: worker.attached_by == "")
        assert hub.get_session("runtime-1") is None
        assert not worker.worker.stop_event.is_set()
    finally:
        hub.stop()
        worker.close()


def test_hub_rejects_attaching_a_terminal_owned_session():
    worker = FakeWorker()
    terminal = worker.attach_terminal()
    hub = make_hub()
    hub._records = [worker.record]
    try:
        with pytest.raises(live.LiveBusyError) as exc:
            hub.attach_session("runtime-1")
        assert exc.value.owner == "terminal"
        assert hub.get_session("runtime-1") is None
    finally:
        terminal.close()
        hub.stop()
        worker.close()


def test_terminal_cannot_attach_a_hub_owned_session():
    """The single attachment slot is exclusive in both directions."""
    worker = FakeWorker()
    hub = make_hub()
    hub._records = [worker.record]
    try:
        hub.attach_session("runtime-1")

        with pytest.raises(live.LiveBusyError) as exc:
            live.connect(worker.record, "attach", client="terminal")
        assert exc.value.owner == "web"

        # After the hub detaches, the terminal can take the session over.
        hub.detach_session("runtime-1")
        assert wait_until(lambda: worker.attached_by == "")
        terminal = worker.attach_terminal()
        assert wait_until(lambda: worker.attached_by == "terminal")
        terminal.close()
    finally:
        hub.stop()
        worker.close()


def test_hub_drops_a_session_whose_worker_exits():
    """`/exit` in the browser ends the worker; its tab must disappear."""
    worker = FakeWorker()
    hub = make_hub()
    hub._records = [worker.record]
    try:
        hub.attach_session("runtime-1")
        assert hub.get_session("runtime-1") is not None

        # A stopping worker closes its client connections. `_request_stop` is
        # not called here: its watchdog would terminate the test process.
        worker.stop_serving()

        assert wait_until(lambda: hub.get_session("runtime-1") is None)
    finally:
        hub.stop()
        worker.close()


def test_hub_stop_releases_attached_worker_slots():
    """Ctrl+C on the hub must not reserve sessions until the idle timeout."""
    worker = FakeWorker()
    hub = make_hub()
    hub._records = [worker.record]
    try:
        hub.attach_session("runtime-1")
        assert worker.attached_by == "web"

        hub.stop()

        assert wait_until(lambda: worker.attached_by == "")
    finally:
        worker.close()


def test_rejected_submission_is_reported_to_every_browser():
    """A message the worker refuses must not be acknowledged optimistically."""
    import asyncio

    worker = FakeWorker()
    hub = make_hub()
    hub._records = [worker.record]
    try:
        session = hub.attach_session("runtime-1")
        worker.inputs.submit("already queued", "terminal")

        forwarded = asyncio.new_event_loop().run_until_complete(
            hub._forward_to_worker(
                "runtime-1", {"type": "submit", "text": "!second", "action_id": "a2"}
            )
        )

        assert forwarded is True
        published = [event.type for event in session.events.snapshot()]
        assert "submission_rejected" in published
        assert "warning" not in published
        rejection = next(
            event for event in session.events.snapshot()
            if event.type == "submission_rejected"
        )
        assert rejection.data["action_id"] == "a2"
        assert "already pending" in rejection.data["error"]
    finally:
        hub.stop()
        worker.close()


def test_session_list_merges_attached_and_unattached_records():
    hub = make_hub()
    hub._records = [
        {
            "runtime_id": "detached-1", "name": "other", "workspace": "/w",
            "model": "m", "conversation_id": "c1", "status": "ready",
            "attached": False, "busy": False, "needs_attention": True,
        },
        {
            "runtime_id": "terminal-1", "name": "shell", "workspace": "/w2",
            "model": "m", "conversation_id": "c2", "status": "ready",
            "attached": True, "attached_by": "terminal", "busy": True,
        },
    ]

    listed = {item["id"]: item for item in hub._session_list()}

    assert listed["detached-1"]["attached_by"] == ""
    assert listed["detached-1"]["state"] == "done"
    assert listed["terminal-1"]["attached_by"] == "terminal"
    assert listed["terminal-1"]["state"] == "working"


# -- session management API ------------------------------------------------

def login(client):
    return client.post("/api/login", json={"token": "correct-token"}).json()["csrf"]


def test_session_list_follows_the_saved_order():
    hub = make_hub()
    hub._records = [
        {"runtime_id": rid, "status": "ready", "attached": False}
        for rid in ("old", "mid", "new")
    ]
    add_session(hub, "mine")
    hub._order = ["new", "gone", "mine"]

    # Arranged sessions first; the rest keep registry order after them.
    assert [s["id"] for s in hub._session_list()] == ["new", "mine", "old", "mid"]


def test_reorder_endpoint_saves_and_publishes_the_order(isolated_order, monkeypatch):
    hub = make_hub()
    monkeypatch.setattr(hub_module, "list_records", lambda: [])
    for name in ("a", "b", "c"):
        add_session(hub, name)
    with TestClient(hub.app) as client:
        csrf = login(client)
        hub._order = ["c", "gone"]
        seq = hub._control.latest_seq
        reply = client.post(
            "/api/sessions/order", json={"ids": ["b", "b", "a"]},
            headers={"x-csrf-token": csrf},
        )
        assert reply.status_code == 200
        # Given ids first, earlier order after them, ended sessions dropped.
        assert [s["id"] for s in reply.json()["sessions"]] == ["b", "a", "c"]
        assert json.loads(isolated_order.read_text()) == {"order": ["b", "a", "c"]}
        assert hub._control.latest_seq > seq


def test_reorder_endpoint_validates_requests():
    hub = make_hub()
    with TestClient(hub.app) as client:
        assert client.post("/api/sessions/order", json={"ids": []}).status_code == 403
        csrf = login(client)
        headers = {"x-csrf-token": csrf}
        assert client.post(
            "/api/sessions/order", json={"ids": []}, headers={"x-csrf-token": "wrong"}
        ).status_code == 403
        for body in ({}, {"ids": "a"}, {"ids": ["a", 1]}, {"ids": ["x"] * 1001}):
            assert client.post(
                "/api/sessions/order", json=body, headers=headers
            ).status_code == 400
        assert client.post(
            "/api/sessions/order", content="x" * (64 * 1024 + 1), headers=headers
        ).status_code == 413


def test_reorder_reports_a_failed_save(monkeypatch):
    hub = make_hub()
    add_session(hub, "a")
    add_session(hub, "b")

    def fail(*_args):
        raise OSError("read-only")

    monkeypatch.setattr(hub_module, "atomic_write_json", fail)
    with TestClient(hub.app) as client:
        csrf = login(client)
        reply = client.post(
            "/api/sessions/order", json={"ids": ["b", "a"]},
            headers={"x-csrf-token": csrf},
        )
        assert reply.status_code == 500
        # The order still applies until the hub stops.
        assert [s["id"] for s in client.get("/api/sessions").json()["sessions"]] == ["b", "a"]


def test_saved_order_is_restored_at_startup(isolated_order):
    isolated_order.write_text(json.dumps({"order": ["b", 3, "a", "b"]}))
    hub = make_hub()
    with TestClient(hub.app):
        assert hub._order == ["b", "a"]
    for content in ("not json", "[]", '{"order": "a"}'):
        isolated_order.write_text(content)
        hub = make_hub()
        with TestClient(hub.app):
            assert hub._order == []


def test_mutating_endpoints_require_a_csrf_token():
    hub = make_hub()
    with TestClient(hub.app) as client:
        csrf = login(client)
        for path in (
            "/api/sessions",
            "/api/sessions/x/attach",
            "/api/sessions/x/detach",
        ):
            assert client.post(path, json={}).status_code == 403
            assert client.post(
                path, json={}, headers={"x-csrf-token": "wrong"}
            ).status_code == 403
        # The real token gets past authentication (and fails on its merits).
        assert client.post(
            "/api/sessions", json={}, headers={"x-csrf-token": csrf}
        ).status_code == 400


def test_forbidden_responses_explain_the_cause():
    from ene.hub.server import CSRF_MISMATCH, LOGIN_EXPIRED

    hub = make_hub()
    with TestClient(hub.app) as client:
        assert client.get("/api/sessions").json()["detail"] == LOGIN_EXPIRED
        assert client.post("/api/sessions", json={}).json()["detail"] == LOGIN_EXPIRED
        login(client)
        reply = client.post("/api/sessions", json={}, headers={"x-csrf-token": "stale"})
        assert reply.status_code == 403
        assert reply.json()["detail"] == CSRF_MISMATCH


def test_create_session_validates_the_working_directory(tmp_path):
    hub = make_hub()
    with TestClient(hub.app) as client:
        csrf = login(client)
        headers = {"x-csrf-token": csrf}

        missing = client.post("/api/sessions", json={"cwd": ""}, headers=headers)
        assert missing.status_code == 400
        assert "working directory" in missing.json()["detail"]

        relative = client.post(
            "/api/sessions", json={"cwd": "relative/path"}, headers=headers
        )
        assert relative.status_code == 400
        assert "absolute" in relative.json()["detail"]

        file_path = tmp_path / "a-file"
        file_path.write_text("x", encoding="utf-8")
        not_dir = client.post(
            "/api/sessions", json={"cwd": str(file_path)}, headers=headers
        )
        assert not_dir.status_code == 400
        assert "directory" in not_dir.json()["detail"]


def test_create_session_reports_worker_failures(monkeypatch, tmp_path):
    hub = make_hub()
    monkeypatch.setattr(
        "ene.hub.server.start_session",
        lambda **_kwargs: (_ for _ in ()).throw(
            live.LiveError("A live session named 'dup' already exists")
        ),
    )
    with TestClient(hub.app) as client:
        response = client.post(
            "/api/sessions",
            json={"cwd": str(tmp_path), "name": "dup"},
            headers={"x-csrf-token": login(client)},
        )

    assert response.status_code == 400
    assert "already exists" in response.json()["detail"]


def test_create_session_starts_and_attaches_a_worker(monkeypatch, tmp_path):
    worker = FakeWorker(workspace=str(tmp_path))
    hub = make_hub()
    started = {}

    def fake_start_session(*, name, workspace, options):
        started.update(name=name, workspace=workspace, options=options)
        hub._records = [worker.record]
        return worker.record

    monkeypatch.setattr("ene.hub.server.start_session", fake_start_session)
    monkeypatch.setattr("ene.hub.server.list_records", lambda: [worker.record])
    try:
        with TestClient(hub.app) as client:
            response = client.post(
                "/api/sessions",
                json={
                    "cwd": str(tmp_path), "name": "review", "model": "gpt",
                    "persona": "coder", "reasoning_effort": "high",
                    "resume": "conv-7",
                },
                headers={"x-csrf-token": login(client)},
            )

        assert response.status_code == 200
        assert response.json()["session"]["attached_by"] == "web"
        assert started["name"] == "review"
        assert started["workspace"] == str(tmp_path)
        assert started["options"]["model"] == "gpt"
        assert started["options"]["persona"] == "coder"
        assert started["options"]["reasoning_effort"] == "high"
        assert started["options"]["resume"] == "conv-7"
        assert worker.attached_by == "web"
    finally:
        hub.stop()
        worker.close()


def test_attach_endpoint_conflicts_with_a_terminal_owner(monkeypatch):
    worker = FakeWorker()
    terminal = worker.attach_terminal()
    hub = make_hub()
    monkeypatch.setattr("ene.hub.server.list_records", lambda: [worker.record])
    try:
        with TestClient(hub.app) as client:
            headers = {"x-csrf-token": login(client)}
            conflict = client.post("/api/sessions/runtime-1/attach", headers=headers)
            missing = client.post("/api/sessions/nope/attach", headers=headers)

        assert conflict.status_code == 409
        assert "attached" in conflict.json()["detail"]
        assert missing.status_code == 404
    finally:
        terminal.close()
        hub.stop()
        worker.close()


def test_attach_and_detach_endpoints_round_trip(monkeypatch):
    worker = FakeWorker()
    hub = make_hub()
    monkeypatch.setattr("ene.hub.server.list_records", lambda: [worker.record])
    try:
        with TestClient(hub.app) as client:
            headers = {"x-csrf-token": login(client)}
            attached = client.post("/api/sessions/runtime-1/attach", headers=headers)
            assert attached.status_code == 200
            assert worker.attached_by == "web"

            detached = client.post("/api/sessions/runtime-1/detach", headers=headers)
            assert detached.status_code == 200
            assert wait_until(lambda: worker.attached_by == "")

            # Detaching twice is a clean 404, not a crash.
            again = client.post("/api/sessions/runtime-1/detach", headers=headers)
            assert again.status_code == 404
    finally:
        hub.stop()
        worker.close()


def test_fs_endpoint_lists_only_directories(tmp_path):
    (tmp_path / "project").mkdir()
    (tmp_path / ".hidden").mkdir()
    (tmp_path / "notes.txt").write_text("x", encoding="utf-8")
    hub = make_hub()
    with TestClient(hub.app) as client:
        assert client.get("/api/fs").status_code == 403
        login(client)
        listing = client.get("/api/fs", params={"path": str(tmp_path)}).json()

        assert listing["path"] == str(tmp_path)
        assert listing["parent"] == str(tmp_path.parent)
        names = {entry["name"]: entry for entry in listing["entries"]}
        assert set(names) == {"project", ".hidden"}
        assert names[".hidden"]["hidden"] is True
        assert names["project"]["path"] == str(tmp_path / "project")

        assert client.get("/api/fs", params={"path": "relative"}).status_code == 400
        assert client.get(
            "/api/fs", params={"path": str(tmp_path / "notes.txt")}
        ).status_code == 400


def test_fs_mkdir_endpoint_creates_one_folder(tmp_path):
    (tmp_path / "taken").mkdir()
    hub = make_hub()
    with TestClient(hub.app) as client:
        body = {"path": str(tmp_path), "name": "fresh"}
        assert client.post("/api/fs/mkdir", json=body).status_code == 403
        headers = {"x-csrf-token": login(client)}
        created = client.post("/api/fs/mkdir", json=body, headers=headers)

        assert created.status_code == 200
        assert created.json()["path"] == str(tmp_path / "fresh")
        assert (tmp_path / "fresh").is_dir()
        for name in ("", "..", "a/b", "a\\b", "bad\nname"):
            reply = client.post(
                "/api/fs/mkdir", json={"path": str(tmp_path), "name": name}, headers=headers
            )
            assert reply.status_code == 400, name
        taken = client.post(
            "/api/fs/mkdir", json={"path": str(tmp_path), "name": "taken"}, headers=headers
        )
        assert taken.status_code == 409
        relative = client.post(
            "/api/fs/mkdir", json={"path": "rel", "name": "x"}, headers=headers
        )
        assert relative.status_code == 400
    assert sorted(path.name for path in tmp_path.iterdir()) == ["fresh", "taken"]


def test_peer_picker_requires_login_and_excludes_the_attached_session(tmp_path, monkeypatch):
    hub = make_hub()
    add_session(hub, "s1", cwd=str(tmp_path), peer_api=2)
    add_session(hub, "legacy", cwd=str(tmp_path))
    called = []
    peers = [
        {"peer_id": digit * 32, "name": "review", "cwd": str(tmp_path / digit), "state": "ready"}
        for digit in "ab"
    ]

    def choices(exclude_runtime_id):
        called.append(exclude_runtime_id)
        return peers

    monkeypatch.setattr("ene.peers.peer_choices", choices)
    with TestClient(hub.app) as client:
        assert client.get("/api/sessions/s1/peers").status_code == 403
        login(client)
        assert client.get("/api/sessions/missing/peers").status_code == 404
        assert client.get("/api/sessions/legacy/peers").status_code == 409
        assert client.get("/api/sessions/s1/peers").json() == {"peers": peers}

        def unavailable(_):
            raise OSError("unavailable")

        monkeypatch.setattr("ene.peers.peer_choices", unavailable)
        assert client.get("/api/sessions/s1/peers").status_code == 503
    assert called == ["s1"]


def test_path_completion_endpoint_uses_session_workspace(tmp_path):
    (tmp_path / "src").mkdir()
    (tmp_path / "src" / "widget.py").write_text("x", encoding="utf-8")
    hub = make_hub()
    add_session(hub, "s1", cwd=str(tmp_path))
    with TestClient(hub.app) as client:
        assert client.get(
            "/api/sessions/s1/path-completions", params={"query": "wid"}
        ).status_code == 403
        login(client)
        response = client.get(
            "/api/sessions/s1/path-completions", params={"query": "wid"}
        )

        assert response.status_code == 200
        assert "@src/widget.py" in response.json()["completions"]
        assert client.get(
            "/api/sessions/missing/path-completions", params={"query": "wid"}
        ).status_code == 404
        assert client.get(
            "/api/sessions/s1/path-completions", params={"query": "two words"}
        ).status_code == 400


@pytest.mark.skipif(os.name == "nt", reason="colon is not valid in Windows file names")
def test_web_path_completion_keeps_literal_root_peer_filename(tmp_path):
    name = "peer:" + "a" * 32
    (tmp_path / name).touch()
    hub = make_hub()
    add_session(hub, "s1", cwd=str(tmp_path))
    with TestClient(hub.app) as client:
        login(client)
        files = client.get("/api/sessions/s1/path-completions", params={"query": "peer:"}).json()
        assert files["completions"] == [f"@{name}"]


def test_conversations_endpoint_marks_live_conversations(tmp_path):
    sessions = tmp_path / ".ene" / "sessions" / "20260101_000000"
    sessions.mkdir(parents=True)
    (sessions / "history.jsonl").write_text("", encoding="utf-8")
    hub = make_hub()
    hub._records = [{
        "runtime_id": "r1", "name": "live one", "workspace": str(tmp_path),
        "model": "m", "conversation_id": "20260101_000000", "status": "ready",
        "attached": False,
    }]
    with TestClient(hub.app) as client:
        login(client)
        listed = client.get(
            "/api/conversations", params={"cwd": str(tmp_path)}
        ).json()["conversations"]

    assert [item["id"] for item in listed] == ["20260101_000000"]
    assert listed[0]["live"] is True
    assert listed[0]["updated_at"] > 0


def test_options_endpoint_reports_models_and_personas(monkeypatch, tmp_path):
    from ene.config import conf

    monkeypatch.setitem(
        conf, "openai", {"gpt": {"model": "gpt-x", "reasoning_effort": "low"}, "fast": {}}
    )
    hub = make_hub()
    with TestClient(hub.app) as client:
        login(client)
        options = client.get("/api/options", params={"cwd": str(tmp_path)}).json()

    assert options["models"] == ["gpt", "fast"]
    assert options["default_model"] == "gpt"
    assert options["model_ids"] == {"gpt": "gpt-x", "fast": "fast"}
    assert "coder" in options["personas"]
    assert options["default_persona"] == "coder"
    assert "high" in options["reasoning_efforts"]
    assert options["default_reasoning_efforts"] == {"gpt": "low", "fast": "high"}
    assert options["model_reasoning_efforts"] == {"gpt": [], "fast": []}


def test_options_endpoint_reports_per_model_and_discovered_reasoning_efforts(monkeypatch, tmp_path):
    from ene.config import conf

    monkeypatch.setitem(conf, "openai", {
        "astra": {"model": "gpt-6.2-astra"},
        "custom": {"model": "my-model", "reasoning_efforts": ["low", "max"], "reasoning_effort": "medium"},
        "codex": {"model": "gpt-7-unknown", "provider": "openai-codex"},
        "live": {"model": "live-discovered"},
        "plain": {"model": "gpt-4o"},
    })
    hub = make_hub()
    session = RemoteSession("s-live", {})
    session.hydrate({
        "context_status": {
            "context_tokens": 0,
            "model": "live-discovered",
            "reasoning_effort": "ultra",
            "reasoning_efforts": ["low", "medium", "ultra"],
        },
    })
    hub._sessions["s-live"] = session

    with TestClient(hub.app) as client:
        login(client)
        options = client.get("/api/options", params={"cwd": str(tmp_path)}).json()

    assert options["model_reasoning_efforts"] == {
        "astra": ["low", "medium", "high", "xhigh", "max"],
        "custom": ["low", "max"],
        "codex": ["none", "minimal", "low", "medium", "high", "xhigh"],
        "live": ["low", "medium", "ultra"],
        "plain": [],
    }
    assert options["default_reasoning_efforts"]["astra"] == "high"
    assert options["default_reasoning_efforts"]["custom"] == "low"
    assert options["default_reasoning_efforts"]["live"] == "medium"


def test_workspaces_endpoint_lists_recent_directories():
    hub = make_hub()
    hub._records = [
        {"runtime_id": "r1", "workspace": "/older", "created_at": 1},
        {"runtime_id": "r2", "workspace": "/newer", "created_at": 2},
    ]
    with TestClient(hub.app) as client:
        login(client)
        listed = client.get("/api/workspaces").json()["workspaces"]

    assert listed[:2] == ["/newer", "/older"]


def test_session_preview_tracks_the_last_user_message():
    """Cards fall back to the last request when a session has no name."""
    session = RemoteSession("s1", {})
    session.hydrate({"last_user_message": "resumed request"})
    assert session.summary()["preview"] == "resumed request"

    session.ingest({"type": "user_message", "data": {"text": "  fix   the\nparser  "}})

    # Whitespace is collapsed so a multi-line request stays a single line.
    assert session.summary()["preview"] == "fix the parser"


def test_session_list_reports_previews_for_detached_records():
    hub = make_hub()
    hub._records = [{
        "runtime_id": "detached-1", "name": "", "workspace": "/w", "model": "m",
        "conversation_id": "c1", "status": "ready", "attached": False,
        "last_user_message": "x" * 400,
    }]

    listed = hub._session_list()

    assert len(listed[0]["preview"]) == 160


def test_attached_session_reports_done_when_idle():
    """An attached session that finished its round must be reviewable.

    The summary previously reported only working/waiting, so the "needs
    review" state was unreachable for sessions this hub owns.
    """
    session = RemoteSession("s1", {})
    assert session.summary()["state"] == "done"

    session.ingest({"type": "operation_start", "data": {"id": "op-1"}})
    assert session.summary()["state"] == "working"

    session.ingest({"type": "operation_end", "data": {"id": "op-1"}})
    assert session.summary()["state"] == "done"

    session.ingest({"type": "pending_set", "data": {"id": "p1", "text": "queued"}})
    assert session.summary()["state"] == "waiting"
    assert session.pending["steer"] is True and session.pending["ready_at"] is None
    session.ingest({
        "type": "pending_set",
        "data": {"id": "p1", "text": "queued", "steer": False, "ready_at": 123.0},
    })
    assert session.pending["steer"] is False and session.pending["ready_at"] == 123.0

    session.ingest({"type": "pending_cleared", "data": {"id": "p1"}})
    assert session.summary()["state"] == "done"

    # Any running background process means the session is not idle.
    session.ingest({"type": "background_status", "data": {"watchers": 0, "background": 1}})
    assert session.summary()["state"] == "waiting"
    session.ingest({"type": "background_status", "data": {"watchers": 2, "background": 1}})
    summary = session.summary()
    assert (summary["state"], summary["watchers"], summary["background"]) == ("waiting", 2, 1)


@pytest.mark.parametrize("channel", ["", "?session=s1"])
def test_binary_websocket_frame_closes_with_unsupported_data(channel):
    hub = make_hub()
    add_session(hub, "s1")
    with TestClient(hub.app) as client:
        client.post("/api/login", json={"token": "correct-token"})
        headers = {"origin": "http://testserver"}
        with client.websocket_connect(f"/api/ws{channel}", headers=headers) as sock:
            sock.receive_json()
            sock.send_bytes(b"\x00binary")
            with pytest.raises(WebSocketDisconnect) as exc:
                for _ in range(10):
                    sock.receive_json()
        assert exc.value.code == 1003


def test_hub_does_not_register_a_worker_that_exits_while_attaching(monkeypatch):
    worker = FakeWorker()
    hub = make_hub()
    hub._records = [worker.record]

    class RacingLink(hub_module.WorkerLink):
        def attach(self):
            status = super().attach()
            # The worker exits after the reader starts but before registration.
            worker.stop_serving()
            assert self.stopped.wait(5)
            return status

    monkeypatch.setattr(hub_module, "WorkerLink", RacingLink)
    try:
        with pytest.raises(live.LiveError):
            hub.attach_session("runtime-1")
        assert hub.get_session("runtime-1") is None
    finally:
        hub.stop()
        worker.close()


def test_hub_info_is_created_owner_only(monkeypatch, tmp_path):
    info_path = tmp_path / "hub.json"
    monkeypatch.setattr(hub_module, "HUB_INFO_PATH", info_path)
    created_modes = []
    real_open = os.open

    def recording_open(path, flags, mode=0o777, *args, **kwargs):
        created_modes.append(mode)
        return real_open(path, flags, mode, *args, **kwargs)

    monkeypatch.setattr(os, "open", recording_open)
    hub = make_hub()
    hub._write_info()

    assert json.loads(info_path.read_text())["token"] == "correct-token"
    assert created_modes == [0o600]
    if os.name == "posix":
        assert info_path.stat().st_mode & 0o777 == 0o600


def test_path_completion_endpoint_authenticates_on_the_event_loop():
    hub = make_hub()
    route = next(
        route for route in hub.app.routes
        if getattr(route, "path", "") == "/api/sessions/{session_id}/path-completions"
    )
    # Login expiry revokes asyncio events, which must happen on the app loop.
    assert inspect.iscoroutinefunction(route.endpoint)


# -- new web UI support ------------------------------------------------------

def test_resent_submit_with_the_same_action_id_reaches_the_worker_once(monkeypatch):
    """A browser re-sends unacknowledged submits after reconnecting."""
    worker = FakeWorker()
    hub = make_hub()
    monkeypatch.setattr("ene.hub.server.list_records", lambda: [worker.record])
    try:
        with TestClient(hub.app) as client:
            headers = {"x-csrf-token": login(client)}
            assert client.post("/api/sessions/runtime-1/attach", headers=headers).status_code == 200
            action = {"type": "submit", "text": "hello", "action_id": "act-1"}
            for duplicate in (False, True):
                with client.websocket_connect(
                    "/api/ws?session=runtime-1", headers={"origin": "http://testserver"}
                ) as sock:
                    receive_type(sock, "state")
                    sock.send_json(action)
                    reply = receive_type(sock, "accepted", limit=40)
                    assert reply["action_id"] == "act-1"
                    assert reply.get("duplicate", False) is duplicate
            submitted = [
                event for event in worker.events.snapshot() if event.type == "pending_set"
            ]
            assert [event.data["text"] for event in submitted] == ["hello"]
    finally:
        hub.stop()
        worker.close()


def test_failed_forward_is_not_remembered_so_a_retry_can_deliver():
    import asyncio

    hub = make_hub()
    add_session(hub, "s1")
    calls = []

    async def forward(session_id, payload):
        calls.append(payload["action_id"])
        return len(calls) > 1

    hub._forward_to_worker = forward
    loop = asyncio.new_event_loop()
    try:
        action = {"type": "submit", "text": "x", "action_id": "a"}
        assert loop.run_until_complete(hub._deduplicated_forward("s1", action)) == (False, False)
        assert loop.run_until_complete(hub._deduplicated_forward("s1", action)) == (True, False)
        assert loop.run_until_complete(hub._deduplicated_forward("s1", action)) == (True, True)
        assert calls == ["a", "a"]
    finally:
        loop.close()


def test_relayed_events_keep_worker_timestamps_and_relay_rounds():
    session = RemoteSession("s1", {"cwd": "/proj"})
    session.hydrate({"rounds": [{"id": "old", "prompt": "earlier"}], "active_round": None})
    assert [item["id"] for item in session.rounds] == ["old"]

    session.ingest({"type": "user_message", "data": {"text": "do it"}, "timestamp": 100.0})
    session.ingest({"type": "operation_start", "data": {"id": "op"}, "timestamp": 101.0})
    assert session.active_round == {"started_at": 101.0}
    session.ingest({"type": "round_progress", "data": {"id": "r1", "duration": 4.0, "ended_at": None}, "timestamp": 105.0})
    assert session.active_round == {"id": "r1", "duration": 4.0, "ended_at": None}
    session.ingest({"type": "operation_end", "data": {"id": "op"}, "timestamp": 111.0})
    session.ingest({"type": "round_stats", "data": {"id": "r1", "duration": 10.0}, "timestamp": 111.0})
    session.ingest({"type": "round_stats", "data": {"id": "r1", "duration": 10.5}, "timestamp": 112.0})

    assert session.events.snapshot()[0].timestamp == 100.0
    assert session.active_round is None
    assert [(item["id"], item.get("duration")) for item in session.rounds] == [
        ("old", None), ("r1", 10.5),
    ]
    # A rewind or resume replaces the whole list.
    session.ingest({"type": "round_history", "data": {"rounds": [{"id": "old"}]}})
    assert [item["id"] for item in session.rounds] == ["old"]


def test_state_frame_includes_rounds_and_startup_info():
    hub = make_hub()
    session = add_session(hub, "s1")
    session.hydrate({
        "startup": {"model": "openai/m"},
        "rounds": [{"id": "r1"}],
        "active_round": {"started_at": 5.0},
    })
    with TestClient(hub.app) as client:
        login(client)
        with client.websocket_connect(
            "/api/ws?session=s1", headers={"origin": "http://testserver"}
        ) as sock:
            state = receive_type(sock, "state")
            assert state["info"] == {"model": "openai/m"}
            assert state["rounds"] == [{"id": "r1"}]
            assert state["active_round"] == {"started_at": 5.0}


def test_workspace_browsing_endpoints(tmp_path):
    (tmp_path / "src").mkdir()
    (tmp_path / "src" / "app.py").write_text("print('hi')\n", encoding="utf-8")
    (tmp_path / "logo.png").write_bytes(b"\x89PNG\r\n\x1a\n" + b"\x00" * 16)
    (tmp_path / "clip.mp4").write_bytes(b"\x00\x00\x00\x18ftypmp42" + b"\x00" * 100)
    (tmp_path / "tone.mp3").write_bytes(b"ID3" + b"\x00" * 32)
    (tmp_path / "doc.pdf").write_bytes(b"%PDF-1.4\n%%EOF\n")
    outside = tmp_path.parent / f"{tmp_path.name}-outside.txt"
    outside.write_text("secret", encoding="utf-8")
    hub = make_hub()
    add_session(hub, "s1", cwd=str(tmp_path))
    try:
        with TestClient(hub.app) as client:
            assert client.get("/api/sessions/s1/files").status_code == 403
            login(client)
            root = client.get("/api/sessions/s1/files").json()
            assert [(e["name"], e["type"]) for e in root["entries"]] == [
                ("src", "dir"), ("clip.mp4", "file"), ("doc.pdf", "file"), ("logo.png", "file"), ("tone.mp3", "file"),
            ]
            assert client.get("/api/sessions/s1/files", params={"path": "src"}).json()["path"] == "src"

            text = client.get("/api/sessions/s1/file", params={"path": "src/app.py"}).json()
            assert text["kind"] == "text" and text["text"] == "print('hi')\n"
            # Absolute paths inside the workspace are accepted (tools report them).
            absolute = client.get("/api/sessions/s1/file", params={"path": str(tmp_path / "src/app.py")})
            assert absolute.json()["path"] == "src/app.py"

            # Previews may read readable files outside the workspace; listing may not.
            for escape in ("../" + outside.name, str(outside)):
                preview = client.get("/api/sessions/s1/file", params={"path": escape}).json()
                assert preview["text"] == "secret"
                assert preview["path"] == outside.resolve().as_posix()
            listing = client.get("/api/sessions/s1/files", params={"path": str(tmp_path.parent)})
            assert listing.status_code == 403
            assert client.get("/api/sessions/s1/file", params={"path": "missing"}).status_code == 404
            assert client.get("/api/sessions/unknown/files").status_code == 404

            # Reply links: only paths a preview can open count.
            checked = ["src/app.py", "app.py", "src", str(outside), "missing.py"]
            exists = client.get("/api/sessions/s1/files/exists", params={"path": checked})
            assert exists.json() == {"files": ["src/app.py", str(outside)]}
            too_many = client.get("/api/sessions/s1/files/exists", params={"path": ["a"] * 101})
            assert too_many.status_code == 400

            image = client.get("/api/sessions/s1/raw", params={"path": "logo.png"})
            assert image.status_code == 200
            assert image.headers["content-type"] == "image/png"
            assert "sandbox" in image.headers["content-security-policy"]
            assert client.get("/api/sessions/s1/raw", params={"path": "src/app.py"}).status_code == 415

            for name, kind, mime in (("clip.mp4", "video", "video/mp4"), ("tone.mp3", "audio", "audio/mpeg")):
                preview = client.get("/api/sessions/s1/file", params={"path": name}).json()
                assert (preview["kind"], preview["mime"]) == (kind, mime)
                media = client.get("/api/sessions/s1/raw", params={"path": name})
                assert media.status_code == 200
                assert media.headers["content-type"] == mime
                assert "sandbox" in media.headers["content-security-policy"]
            # Players seek with range requests.
            part = client.get("/api/sessions/s1/raw", params={"path": "clip.mp4"}, headers={"range": "bytes=4-11"})
            assert part.status_code == 206 and part.content == b"ftypmp42"

            # PDFs are served for same-origin framing with strict CSP (no sandbox, no scripts).
            pdf_preview = client.get("/api/sessions/s1/file", params={"path": "doc.pdf"}).json()
            assert (pdf_preview["kind"], pdf_preview["mime"], pdf_preview["too_large"]) == ("pdf", "application/pdf", False)
            pdf_raw = client.get("/api/sessions/s1/raw", params={"path": "doc.pdf"})
            assert pdf_raw.status_code == 200
            assert pdf_raw.headers["content-type"] == "application/pdf"
            assert pdf_raw.headers["x-frame-options"] == "SAMEORIGIN"
            assert pdf_raw.headers["content-security-policy"] == "default-src 'none'; frame-ancestors 'self'"
            assert pdf_raw.headers["x-content-type-options"] == "nosniff"
            # Non-PDF responses keep X-Frame-Options: DENY.
            assert image.headers["x-frame-options"] == "DENY"

            assert client.get("/api/sessions/s1/changes").json()["git"] in {True, False}
            assert client.get("/api/sessions/s1/branch").json()["git"] in {True, False}
    finally:
        outside.unlink()


@pytest.mark.parametrize("path_kind", ["relative", "absolute", "symlink"])
def test_shared_file_previews_stay_in_workspace(tmp_path, monkeypatch, path_kind):
    workspace = tmp_path / "workspace"
    inside = workspace / "docs"
    outside = tmp_path / "workspace-other"
    for directory in (inside, outside):
        directory.mkdir(parents=True)
        (directory / "note.txt").write_text(directory.name, encoding="utf-8")
        (directory / "doc.pdf").write_bytes(b"%PDF-1.4\n" + directory.name.encode())

    if path_kind == "symlink":
        (workspace / "in-link").symlink_to(inside, target_is_directory=True)
        (workspace / "out-link").symlink_to(outside, target_is_directory=True)
        local, other = "in-link", "out-link"
    elif path_kind == "absolute":
        local, other = str(inside), str(outside)
    else:
        local, other = "docs", "../workspace-other"

    hub = make_hub()
    session = add_session(hub, "s1", cwd=str(workspace))
    session.attach_status({"share_epoch": "fixture-epoch", "share_mutations_v1": True})
    monkeypatch.setattr(hub, "_start_poller", lambda: None)
    owner = "/api/sessions/s1"
    with TestClient(hub.app) as client:
        csrf = login(client)
        grant = client.post(owner + "/shares", json={"mode": "collab"}, headers={"x-csrf-token": csrf}).json()
        base = f"/s/{grant['id']}"
        assert client.post(base + "/api/exchange", json={"token": grant["token"]}).is_success
        # Keep both cookies: the route, not the presence of an owner login, sets the scope.
        guest = base + owner
        for endpoint, name in (("file", "note.txt"), ("raw", "doc.pdf")):
            local_path, other_path = f"{local}/{name}", f"{other}/{name}"
            allowed = client.get(f"{guest}/{endpoint}", params={"path": local_path})
            unrestricted = client.get(f"{owner}/{endpoint}", params={"path": other_path})
            assert allowed.status_code == unrestricted.status_code == 200
            if endpoint == "file":
                assert (allowed.json()["text"], unrestricted.json()["text"]) == (inside.name, outside.name)
            else:
                assert allowed.content == (inside / name).read_bytes()
                assert unrestricted.content == (outside / name).read_bytes()
            assert client.get(f"{guest}/{endpoint}", params={"path": other_path}).status_code == 403

        paths = [f"{local}/note.txt", f"{other}/note.txt"]
        assert client.get(guest + "/files/exists", params={"path": paths}).json() == {"files": paths[:1]}
        assert client.get(owner + "/files/exists", params={"path": paths}).json() == {"files": paths}


def test_symlink_out_of_the_workspace_is_refused_for_listing(tmp_path):
    from ene.hub import files as hubfiles

    secret = tmp_path / "secret"
    secret.mkdir()
    (secret / "key").write_text("k", encoding="utf-8")
    workspace = tmp_path / "ws"
    workspace.mkdir()
    (workspace / "link").symlink_to(secret)
    with pytest.raises(hubfiles.WorkspaceError) as exc:
        hubfiles.list_directory(workspace, "link")
    assert exc.value.status == 403
    # A single-file preview follows the link and reports the real path.
    assert hubfiles.read_file(workspace, "link/key")["path"] == (secret / "key").as_posix()


def test_preview_outside_the_workspace_stays_bounded(tmp_path, monkeypatch):
    from ene.hub import files as hubfiles

    workspace = tmp_path / "ws"
    workspace.mkdir()
    big = tmp_path / "big.log"
    big.write_bytes(b"x" * (hubfiles.MAX_TEXT_BYTES + 10))
    preview = hubfiles.read_file(workspace, str(big))
    assert preview["truncated"] and len(preview["text"]) == hubfiles.MAX_TEXT_BYTES
    monkeypatch.setattr(hubfiles, "MAX_PDF_BYTES", 16)
    big_pdf = workspace / "huge.pdf"
    big_pdf.write_bytes(b"%PDF-1.4\n" + b"0" * 32)
    assert hubfiles.read_file(workspace, "huge.pdf")["too_large"] is True
    with pytest.raises(hubfiles.WorkspaceError) as exc:
        hubfiles.raw_media(workspace, "huge.pdf")
    assert exc.value.status == 413
    with pytest.raises(hubfiles.WorkspaceError):
        hubfiles.read_file(workspace, str(tmp_path))  # a directory is not a file
    if os.path.exists("/dev/zero"):
        with pytest.raises(hubfiles.WorkspaceError):
            hubfiles.read_file(workspace, "/dev/zero")  # nor is a device


def test_git_changes_reports_workspace_relative_paths(tmp_path):
    import shutil
    import subprocess

    from ene.hub import files as hubfiles

    if shutil.which("git") is None:
        pytest.skip("git is not installed")
    subprocess.run(["git", "init", "-q", str(tmp_path)], check=True)
    sub = tmp_path / "pkg"
    sub.mkdir()
    (sub / "new.py").write_text("x", encoding="utf-8")
    changes = hubfiles.git_changes(sub)
    assert changes["git"] is True
    assert changes["changes"] == [{
        "path": "new.py", "status": "untracked", "staged": False, "unstaged": True, "added": 1, "removed": 0,
    }]


def test_git_changes_counts_lines_and_staging(tmp_path):
    import shutil
    import subprocess

    from ene.hub import files as hubfiles

    if shutil.which("git") is None:
        pytest.skip("git is not installed")

    def git(*args):
        subprocess.run(
            ["git", "-c", "user.name=t", "-c", "user.email=t@t", *args],
            cwd=tmp_path, check=True, capture_output=True,
        )

    git("init", "-q", "-b", "trunk")
    (tmp_path / "a.py").write_text("one\ntwo\nthree\n", encoding="utf-8")
    (tmp_path / "old.txt").write_text("x\n" * 20, encoding="utf-8")
    git("add", "-A")
    git("commit", "-qm", "init")
    (tmp_path / "a.py").write_text("one\n2\nthree\nfour\n", encoding="utf-8")
    git("add", "a.py")
    (tmp_path / "a.py").write_text("one\n2\nthree\nfour\nfive\n", encoding="utf-8")
    git("mv", "old.txt", "new.txt")
    (tmp_path / "blob.bin").write_bytes(b"\x00\x01")

    result = hubfiles.git_changes(tmp_path)
    by_path = {change["path"]: change for change in result["changes"]}
    a = by_path["a.py"]
    assert (a["staged"], a["unstaged"], a["added"], a["removed"]) == (True, True, 3, 1)
    renamed = by_path["new.txt"]
    assert (renamed["status"], renamed["added"], renamed["removed"]) == ("renamed", 0, 0)
    binary = by_path["blob.bin"]
    assert (binary["status"], binary["added"]) == ("untracked", None)
    # No upstream: nothing to be ahead of.
    assert "ahead" not in result


def test_git_changes_does_not_rewrite_git_index(tmp_path):
    """Read-only git status/diff polling must never acquire ``.git/index.lock``."""
    import shutil
    import subprocess

    from ene.hub import files as hubfiles

    if shutil.which("git") is None:
        pytest.skip("git is not installed")

    def git(*args):
        subprocess.run(
            ["git", "-c", "user.name=t", "-c", "user.email=t@t", *args],
            cwd=tmp_path, check=True, capture_output=True,
        )

    git("init", "-q", "-b", "trunk")
    tracked = tmp_path / "a.py"
    tracked.write_text("one\ntwo\n", encoding="utf-8")
    git("add", "a.py")
    git("commit", "-qm", "init")

    # Bump mtime with unchanged content so the index stat cache is stale;
    # `git diff` (even with --no-optional-locks on older Git) would lock and
    # rewrite `.git/index`.
    stat = tracked.stat()
    os.utime(tracked, (stat.st_atime + 60, stat.st_mtime + 60))
    index_path = tmp_path / ".git" / "index"
    before = (index_path.stat().st_ino, index_path.stat().st_mtime_ns, index_path.read_bytes())

    result = hubfiles.git_changes(tmp_path)

    after = (index_path.stat().st_ino, index_path.stat().st_mtime_ns, index_path.read_bytes())
    assert result["git"] is True and result["changes"] == []
    assert after == before
    assert not (tmp_path / ".git" / "index.lock").exists()


def test_git_log_and_commit_diff_follow_one_file(tmp_path):
    import shutil
    import subprocess

    from ene.hub import files as hubfiles

    if shutil.which("git") is None:
        pytest.skip("git is not installed")

    def git(*args):
        subprocess.run(
            ["git", "-c", "user.name=t", "-c", "user.email=t@t", *args],
            cwd=tmp_path, check=True, capture_output=True,
        )

    git("init", "-q", "-b", "trunk")
    (tmp_path / "pkg").mkdir()
    (tmp_path / "pkg" / "a.py").write_text("one\n", encoding="utf-8")
    git("add", "-A")
    git("commit", "-qm", "add a")
    git("mv", "pkg/a.py", "pkg/b.py")
    git("commit", "-qm", "rename to b")
    (tmp_path / "pkg" / "b.py").write_text("one\ntwo\n", encoding="utf-8")
    git("commit", "-qam", "extend b")

    log = hubfiles.git_log(tmp_path / "pkg", "b.py")
    assert [commit["subject"] for commit in log["commits"]] == ["extend b", "rename to b", "add a"]
    assert [commit["path"] for commit in log["commits"]] == ["b.py", "b.py", "a.py"]
    latest = log["commits"][0]
    diff = hubfiles.git_diff(tmp_path / "pkg", latest["path"], latest["hash"])
    assert (diff["status"], diff["old"], diff["new"]) == ("modified", "one\n", "one\ntwo\n")
    first = hubfiles.git_diff(tmp_path / "pkg", "a.py", log["commits"][-1]["short"])
    assert (first["status"], first["new"]) == ("added", "one\n")
    with pytest.raises(hubfiles.WorkspaceError):
        hubfiles.git_diff(tmp_path / "pkg", "b.py", "HEAD; rm -rf /")
    with pytest.raises(hubfiles.WorkspaceError):
        hubfiles.git_log(tmp_path / "pkg", "../outside.py")


def test_git_diff_oversized_blobs_and_worktree_reads(tmp_path, monkeypatch):
    import shutil
    import subprocess
    from pathlib import Path

    from ene.hub import files as hubfiles

    if shutil.which("git") is None:
        pytest.skip("git is not installed")

    run = subprocess.run

    def git(*args):
        return run(
            ["git", "-c", "user.name=t", "-c", "user.email=t@t", *args],
            cwd=tmp_path, check=True, capture_output=True,
        ).stdout.strip().decode()

    git("init", "-q")
    path = tmp_path / "big[1].dat"
    limit = hubfiles.MAX_TEXT_BYTES
    # Oversized sides are not sniffed, even with a leading NUL.
    path.write_bytes(b"\0" + b"a" * limit)
    expected = {
        "path": path.name, "status": "modified", "old": "", "new": "",
        "binary": False, "too_large": True,
    }

    def bounded_run(*args, **kwargs):
        result = run(*args, **kwargs)
        assert len(result.stdout) <= limit  # Never capture the oversized Git blob.
        return result

    real_open = Path.open
    reads = []

    def track_open(target, mode="r", *args, **kwargs):
        handle = real_open(target, mode, *args, **kwargs)
        if target == path and mode == "rb":
            read = handle.read

            def track_read(size=-1):
                reads.append(size)
                return read(size)

            handle.read = track_read
        return handle

    monkeypatch.setattr(subprocess, "run", bounded_run)
    monkeypatch.setattr(Path, "open", track_open)
    assert hubfiles.git_diff(tmp_path, path.name) == {**expected, "status": "added"}
    assert not reads
    git("add", "-A")
    git("commit", "-qm", "add large file")
    assert hubfiles.git_diff(tmp_path, path.name) == {**expected, "status": "unchanged"}
    with path.open("r+b") as handle:
        handle.seek(-1, os.SEEK_END)
        handle.write(b"b")
    assert hubfiles.git_diff(tmp_path, path.name) == expected
    assert reads and all(0 < size <= limit for size in reads)
    reads.clear()

    git("commit", "-qam", "change last byte")
    assert hubfiles.git_diff(tmp_path, path.name, git("rev-parse", "HEAD")) == expected
    git("commit", "--allow-empty", "-qm", "no change")
    unchanged = hubfiles.git_diff(tmp_path, path.name, git("rev-parse", "HEAD"))
    assert unchanged == {**expected, "status": "unchanged"}
    with path.open("ab") as handle:
        handle.write(b"c")
    assert hubfiles.git_diff(tmp_path, path.name) == expected
    assert not reads
    path.write_bytes(b"x" * limit)
    assert hubfiles.git_diff(tmp_path, path.name) == {**expected, "new": "x" * limit}
    path.write_bytes(b"\0")
    assert hubfiles.git_diff(tmp_path, path.name) == {**expected, "binary": True}
    path.unlink()
    assert hubfiles.git_diff(tmp_path, path.name) == {**expected, "status": "deleted"}

    path.write_bytes(b"small")
    git("commit", "-qam", "shrink file")
    path.write_bytes(b"x" * (limit + 1))
    reads.clear()
    assert hubfiles.git_diff(tmp_path, path.name) == {**expected, "old": "small"}
    assert not reads


def test_download_endpoint_serves_workspace_files_as_attachments(tmp_path):
    workspace = tmp_path / "ws"
    workspace.mkdir()
    (workspace / "page.html").write_text("<script>alert(1)</script>", encoding="utf-8")
    (tmp_path / "secret.txt").write_text("nope", encoding="utf-8")
    hub = make_hub()
    add_session(hub, "s1", cwd=str(workspace))
    with TestClient(hub.app) as client:
        assert client.get("/api/sessions/s1/download", params={"path": "page.html"}).status_code == 403
        login(client)
        response = client.get("/api/sessions/s1/download", params={"path": "page.html"})
        assert response.status_code == 200
        assert response.content == b"<script>alert(1)</script>"
        assert response.headers["content-type"] == "application/octet-stream"
        assert response.headers["content-disposition"].startswith("attachment")
        assert "sandbox" in response.headers["content-security-policy"]
        assert client.get("/api/sessions/s1/download", params={"path": "../secret.txt"}).status_code == 403
        assert client.get("/api/sessions/s1/download", params={"path": ""}).status_code == 400


def _upload_hub(tmp_path):
    workspace = tmp_path / "ws"
    (workspace / "sub").mkdir(parents=True)
    (workspace / "keep.txt").write_text("old", encoding="utf-8")
    hub = make_hub()
    add_session(hub, "s1", cwd=str(workspace), conversation_id="conv-1")
    return hub, workspace


def _upload(client, csrf, body=b"data", **params):
    return client.post(
        "/api/sessions/s1/upload", params=params, content=body, headers={"x-csrf-token": csrf}
    )


def test_upload_writes_into_workspace_folders_atomically(tmp_path):
    hub, workspace = _upload_hub(tmp_path)
    with TestClient(hub.app) as client:
        csrf = login(client)
        response = _upload(client, csrf, b"hello", dir="sub", name="nested/a.bin")
        assert response.json() == {"path": "sub/nested/a.bin", "size": 5}
        assert (workspace / "sub/nested/a.bin").read_bytes() == b"hello"
        # Existing files need an explicit overwrite, folders are never replaced.
        assert _upload(client, csrf, dir="", name="keep.txt").status_code == 409
        assert (workspace / "keep.txt").read_text(encoding="utf-8") == "old"
        assert _upload(client, csrf, b"new", dir="", name="keep.txt", overwrite="1").status_code == 200
        assert (workspace / "keep.txt").read_text(encoding="utf-8") == "new"
        assert _upload(client, csrf, dir="", name="sub", overwrite="1").status_code == 409
        check = client.post(
            "/api/sessions/s1/upload/check",
            json={"dir": "", "names": ["keep.txt", "sub/nested/a.bin", "missing"]},
            headers={"x-csrf-token": csrf},
        )
        assert check.json() == {"existing": ["keep.txt", "sub/nested/a.bin"]}
    assert not [path for path in workspace.rglob("*") if path.name.endswith(".part")]


def test_upload_refuses_escapes_bad_names_and_missing_csrf(tmp_path):
    hub, workspace = _upload_hub(tmp_path)
    (workspace / "out").symlink_to(tmp_path)
    with TestClient(hub.app) as client:
        csrf = login(client)
        assert client.post(
            "/api/sessions/s1/upload", params={"name": "x"}, content=b"x"
        ).status_code == 403
        assert _upload(client, csrf, dir="..", name="x").status_code == 403
        assert _upload(client, csrf, dir="out", name="x").status_code == 403
        assert _upload(client, csrf, dir="", name="out/x").status_code == 403
        for name in ("", "../x", "a/../../x", ".", "a\\b", "bad\x01"):
            assert _upload(client, csrf, dir="", name=name).status_code == 400, name
    assert not (tmp_path / "x").exists()


def test_create_workspace_subfolder(tmp_path):
    hub, workspace = _upload_hub(tmp_path)
    with TestClient(hub.app) as client:
        csrf = login(client)
        params = {"dir": "sub", "name": "new folder", "folder": "1"}
        assert client.post("/api/sessions/s1/upload", params=params).status_code == 403
        assert not (workspace / "sub/new folder").exists()

        response = _upload(client, csrf, b"", **params)
        assert response.status_code == 200
        assert response.json() == {"path": "sub/new folder"}
        assert (workspace / "sub/new folder").is_dir()
        assert not list((workspace / "sub/new folder").iterdir())
        listing = client.get("/api/sessions/s1/files", params={"path": "sub"})
        assert [(entry["name"], entry["type"]) for entry in listing.json()["entries"]] == [("new folder", "dir")]
        assert _upload(client, csrf, b"", **params).status_code == 409
        assert _upload(client, csrf, b"", folder="1", name="keep.txt", overwrite="1").status_code == 409
        assert (workspace / "keep.txt").read_text(encoding="utf-8") == "old"

def test_create_workspace_subfolder_requires_safe_names_and_parent(tmp_path):
    hub, workspace = _upload_hub(tmp_path)
    (workspace / "out").symlink_to(tmp_path, target_is_directory=True)
    with TestClient(hub.app) as client:
        csrf = login(client)
        for name in ("", " ", ".", "..", "inner/child", "inner\\child", "bad\x01"):
            assert _upload(client, csrf, b"", folder="1", dir="sub", name=name).status_code == 400
        for directory, status in [("..", 403), ("out", 403), ("missing", 404), ("keep.txt", 400)]:
            assert _upload(client, csrf, b"", folder="1", dir=directory, name="new").status_code == status
        assert _upload(client, csrf, b"", folder="1", name="out").status_code == 409
    assert not (tmp_path / "new").exists()
    assert not list((workspace / "sub").iterdir())

def test_upload_limits_and_incomplete_bodies_leave_nothing(tmp_path, monkeypatch):
    from ene.hub import transfers as hubtransfers

    hub, workspace = _upload_hub(tmp_path)
    monkeypatch.setattr(hubtransfers, "MAX_UPLOAD_BYTES", 4)
    with TestClient(hub.app) as client:
        csrf = login(client)
        assert _upload(client, csrf, b"12345", dir="", name="big").status_code == 413

        def short_body():
            yield b"12"

        response = client.post(
            "/api/sessions/s1/upload",
            params={"name": "short"},
            content=short_body(),
            headers={"x-csrf-token": csrf, "content-length": "4"},
        )
        assert response.status_code == 400
    assert not (workspace / "big").exists() and not (workspace / "short").exists()
    assert not [path for path in workspace.rglob("*") if path.name.endswith(".part")]


def test_upload_part_file_is_removed_on_abort(tmp_path):
    from ene.hub import transfers as hubtransfers

    upload = hubtransfers.prepare_upload(tmp_path, "", "a.txt", False)
    upload.write(b"partial")
    assert upload.part.exists()
    upload.abort()
    assert list(tmp_path.iterdir()) == []


def test_zip_download_streams_selection_within_limits(tmp_path, monkeypatch):
    import io
    import zipfile

    from ene.hub import transfers as hubtransfers

    hub, workspace = _upload_hub(tmp_path)
    (workspace / "sub/a.txt").write_text("A", encoding="utf-8")
    (tmp_path / "secret.txt").write_text("nope", encoding="utf-8")
    (workspace / "sub/leak.txt").symlink_to(tmp_path / "secret.txt")
    with TestClient(hub.app) as client:
        login(client)
        response = client.get(
            "/api/sessions/s1/download/zip", params=[("path", "sub"), ("path", "keep.txt")]
        )
        assert response.status_code == 200
        assert response.headers["content-disposition"] == 'attachment; filename="ws.zip"'
        assert "sandbox" in response.headers["content-security-policy"]
        archive = zipfile.ZipFile(io.BytesIO(response.content))
        assert sorted(archive.namelist()) == ["keep.txt", "sub/a.txt"]
        assert archive.read("sub/a.txt") == b"A"
        check = client.get(
            "/api/sessions/s1/download/zip", params={"path": "sub", "check": "1"}
        )
        assert check.json() == {"name": "sub.zip", "files": 1, "bytes": 1}
        assert client.get(
            "/api/sessions/s1/download/zip", params={"path": "../secret.txt"}
        ).status_code == 403
        monkeypatch.setattr(hubtransfers, "MAX_ZIP_FILES", 1)
        assert client.get(
            "/api/sessions/s1/download/zip", params=[("path", "sub"), ("path", "keep.txt")]
        ).status_code == 413


def test_attachments_are_kept_once_sent_and_removed_otherwise(tmp_path):
    hub, workspace = _upload_hub(tmp_path)
    with TestClient(hub.app) as client:
        csrf = login(client)
        headers = {"x-csrf-token": csrf}

        def attach(name):
            response = client.post(
                "/api/sessions/s1/attachments", params={"name": name}, content=b"img", headers=headers
            )
            assert response.status_code == 200
            return response.json()["path"]

        sent = attach("my photo.png")
        assert sent.startswith(".ene/uploads/conv-1/") and sent.endswith("/my_photo.png")
        assert (workspace / ".ene/.gitignore").exists()
        removed = attach("removed.txt")
        unsent = attach("unsent.txt")
        assert client.post(
            "/api/sessions/s1/attachments/delete", json={"path": removed}, headers=headers
        ).json() == {"ok": True}
        assert not (workspace / removed).parent.exists()
        # Only attachment folders can be deleted this way.
        assert client.post(
            "/api/sessions/s1/attachments/delete", json={"path": "keep.txt"}, headers=headers
        ).status_code == 403
        assert client.post(
            "/api/sessions/s1/attachments/delete",
            json={"path": ".ene/uploads/conv-1/../../../keep.txt"},
            headers=headers,
        ).status_code == 403
    assert (workspace / "keep.txt").exists()
    hub._keep_attachments("s1", f"Look at this\n\nAttached: @{sent}")
    hub._discard_attachments("s1")
    assert (workspace / sent).exists()
    assert not (workspace / unsent).exists()


def test_stale_attachments_are_swept(tmp_path):
    from ene.hub import transfers as hubtransfers

    old = hubtransfers.prepare_attachment(tmp_path, "conv", "old.txt")
    old.write(b"x")
    old.commit()
    stale = time.time() - hubtransfers.ATTACHMENT_TTL - 10
    os.utime(old.final.parent, (stale, stale))
    fresh = hubtransfers.prepare_attachment(tmp_path, "conv", "new.txt")
    fresh.abort()
    assert not old.final.parent.exists()
    assert not fresh.final.parent.exists()


def test_git_changes_keeps_repo_when_status_fails_or_times_out(tmp_path, monkeypatch):
    import shutil
    import subprocess

    from ene.hub import files as hubfiles

    if shutil.which("git") is None:
        pytest.skip("git is not installed")
    assert hubfiles.git_changes(tmp_path) == {"git": False, "branch": "", "changes": []}
    subprocess.run(["git", "init", "-q", "-b", "trunk", str(tmp_path)], check=True)
    real_run = subprocess.run

    def slow_status(args, *rest, **kwargs):
        if "status" in args:
            raise subprocess.TimeoutExpired(args, kwargs.get("timeout"))
        return real_run(args, *rest, **kwargs)

    monkeypatch.setattr(hubfiles.subprocess, "run", slow_status)
    slow = hubfiles.git_changes(tmp_path)
    assert slow["git"] is True and slow["branch"] == "trunk"
    assert slow["changes"] == [] and "longer than" in slow["error"]

    def failed_status(args, *rest, **kwargs):
        if "status" in args:
            return subprocess.CompletedProcess(args, 128, b"", b"fatal: detected dubious ownership\n")
        return real_run(args, *rest, **kwargs)

    monkeypatch.setattr(hubfiles.subprocess, "run", failed_status)
    failed = hubfiles.git_changes(tmp_path)
    assert failed["git"] is True
    assert failed["error"] == "fatal: detected dubious ownership"


def test_concurrent_change_requests_share_one_git_status_scan(tmp_path, monkeypatch):
    from concurrent.futures import ThreadPoolExecutor

    from ene.hub import files as hubfiles

    calls = []
    started = threading.Event()
    release = threading.Event()

    def slow_changes(root):
        calls.append(root)
        started.set()
        assert release.wait(5)
        return {"git": True, "branch": "trunk", "changes": [], "scan": len(calls)}

    monkeypatch.setattr(hubfiles, "git_changes", slow_changes)
    hub = make_hub()
    add_session(hub, "s1", cwd=str(tmp_path))
    with TestClient(hub.app) as client, ThreadPoolExecutor(3) as pool:
        login(client)
        first = pool.submit(client.get, "/api/sessions/s1/changes")
        assert started.wait(5)
        others = [pool.submit(client.get, "/api/sessions/s1/changes") for _ in range(2)]
        time.sleep(0.2)
        release.set()
        answers = [f.result(5).json() for f in (first, *others)]
        assert [a["scan"] for a in answers] == [1, 1, 1]
        assert len(calls) == 1
        # A request after the scan finished starts a fresh one.
        assert client.get("/api/sessions/s1/changes").json()["scan"] == 2


def test_git_branch_reports_branch_unborn_and_detached(tmp_path):
    import shutil
    import subprocess

    from ene.hub import files as hubfiles

    if shutil.which("git") is None:
        pytest.skip("git is not installed")
    assert hubfiles.git_branch(tmp_path)["git"] is False
    subprocess.run(["git", "init", "-q", "-b", "trunk", str(tmp_path)], check=True)
    sub = tmp_path / "pkg"
    sub.mkdir()
    assert hubfiles.git_branch(sub) == {"git": True, "branch": "trunk", "detached": False}
    git = ["git", "-C", str(tmp_path), "-c", "user.name=t", "-c", "user.email=t@t"]
    subprocess.run([*git, "commit", "-q", "--allow-empty", "-m", "init"], check=True)
    subprocess.run([*git, "checkout", "-q", "-b", "feature"], check=True)
    assert hubfiles.git_branch(sub)["branch"] == "feature"
    subprocess.run([*git, "checkout", "-q", "--detach"], check=True)
    detached = hubfiles.git_branch(sub)
    assert detached["detached"] is True and detached["branch"]


def test_end_endpoint_stops_a_session_but_not_a_terminal_owned_one(monkeypatch):
    worker = FakeWorker()
    hub = make_hub()
    monkeypatch.setattr("ene.hub.server.list_records", lambda: [worker.record])
    killed = []
    monkeypatch.setattr("ene.hub.server.kill_session", lambda record: killed.append(record["runtime_id"]))
    try:
        with TestClient(hub.app) as client:
            headers = {"x-csrf-token": login(client)}
            assert client.post("/api/sessions/runtime-1/end").status_code == 403

            terminal = worker.attach_terminal()
            worker.record["attached"] = True
            worker.record["attached_by"] = "terminal"
            hub.refresh_records()
            assert client.post("/api/sessions/runtime-1/end", headers=headers).status_code == 409
            assert killed == []
            terminal.close()
            worker.record["attached"] = False
            worker.record["attached_by"] = ""
            assert wait_until(lambda: worker.attached_by == "")
            hub.refresh_records()

            assert client.post("/api/sessions/runtime-1/attach", headers=headers).status_code == 200
            assert client.post("/api/sessions/runtime-1/end", headers=headers).status_code == 200
            assert killed == ["runtime-1"]
            assert hub.get_session("runtime-1") is None
            assert client.post("/api/sessions/missing/end", headers=headers).status_code == 404
    finally:
        hub.stop()
        worker.close()


def test_diff_endpoint_returns_both_sides_against_head(tmp_path):
    import shutil
    import subprocess

    if shutil.which("git") is None:
        pytest.skip("git is not installed")

    def git(*args):
        subprocess.run(
            ["git", "-c", "user.name=t", "-c", "user.email=t@t", *args],
            cwd=tmp_path, check=True, capture_output=True,
        )

    git("init", "-q")
    (tmp_path / "src").mkdir()
    (tmp_path / "src" / "a.py").write_text("one\ntwo\n", encoding="utf-8")
    (tmp_path / "gone.txt").write_text("bye\n", encoding="utf-8")
    git("add", "-A")
    git("commit", "-qm", "init")
    (tmp_path / "src" / "a.py").write_text("one\n2\n", encoding="utf-8")
    (tmp_path / "gone.txt").unlink()
    (tmp_path / "new.txt").write_text("hi\n", encoding="utf-8")

    hub = make_hub()
    add_session(hub, "s1", cwd=str(tmp_path / "src"))
    add_session(hub, "s2", cwd=str(tmp_path))
    with TestClient(hub.app) as client:
        login(client)
        modified = client.get("/api/sessions/s1/diff", params={"path": "a.py"}).json()
        assert (modified["status"], modified["old"], modified["new"]) == ("modified", "one\ntwo\n", "one\n2\n")
        deleted = client.get("/api/sessions/s2/diff", params={"path": "gone.txt"}).json()
        assert (deleted["status"], deleted["old"], deleted["new"]) == ("deleted", "bye\n", "")
        added = client.get("/api/sessions/s2/diff", params={"path": "new.txt"}).json()
        assert (added["status"], added["old"]) == ("added", "")
        assert client.get("/api/sessions/s1/diff", params={"path": "../gone.txt"}).status_code == 403
        assert client.get("/api/sessions/s1/diff", params={"path": "missing"}).status_code == 404


def test_session_state_counts_background_processes_and_notifies_lists():
    from ene.live_worker import Worker

    assert Worker._derive_state(True, False, False, 0, 3) == "working"
    assert Worker._derive_state(False, False, False, 0, 1) == "waiting"
    assert Worker._derive_state(False, False, False, 2, 0) == "waiting"
    assert Worker._derive_state(False, False, False, 0, 0) == "done"

    session = RemoteSession("s1", {"cwd": "/proj"})
    changes = []
    session.on_summary_change = lambda: changes.append(session.summary()["state"])
    session.ingest({"type": "operation_start", "data": {"id": "op"}})
    session.ingest({"type": "operation_end", "data": {"id": "op"}})
    session.ingest({"type": "background_status", "data": {"watchers": 0, "background": 1}})
    session.ingest({"type": "background_status", "data": {"watchers": 0, "background": 0}})
    session.ingest({"type": "assistant_delta", "data": {"text": "x"}})
    assert changes == ["working", "done", "waiting", "done"]


def test_fork_endpoints_open_child_without_focus_broadcast(monkeypatch):
    parent, child = FakeWorker(), FakeWorker("child", "fork")
    choices = [{"created_at": 1.5, "label": "Completed turn"}]
    forks = []

    def fork_reply(created_at, name):
        if created_at != 1.5:
            raise ValueError("Not a completed reply")
        forks.append((created_at, name))
        return "child"

    parent.worker.agent = SimpleNamespace(fork_choices=lambda: choices, fork_reply=fork_reply)
    hub = make_hub()
    monkeypatch.setattr(hub, "refresh_records", lambda: [parent.record, child.record])
    url = "/api/sessions/runtime-1/fork"
    try:
        with TestClient(hub.app) as client:
            headers = {"x-csrf-token": login(client)}
            assert client.get(url + "-choices").status_code == 409
            hub.attach_session("runtime-1")
            assert client.get(url + "-choices").json() == {"choices": choices}
            assert client.post(url, json={"created_at": 1.5}).status_code == 403
            assert client.post(url, headers=headers, json={"created_at": True}).status_code == 400
            assert client.post(url, headers=headers, json={"created_at": 2}).status_code == 409
            response = client.post(url, headers=headers, json={"created_at": 1.5, "name": "fork"})
            assert response.json() == {"runtime_id": "child"}
            assert forks == [(1.5, "fork")]
            assert parent.attached_by == child.attached_by == "web"
            assert not any(event.type == "session_focus" for event in hub._control.snapshot())
    finally:
        hub.stop()
        parent.close()
        child.close()


def test_attach_refreshes_stale_starting_record(monkeypatch):
    """A cached ``starting`` record from a mid-boot poll must not block attach."""
    parent, child = FakeWorker(), FakeWorker("child", "fork")
    parent.worker.agent = SimpleNamespace(fork_reply=lambda at, name: "child")
    hub = make_hub()
    stale = {**child.record, "status": "starting", "port": 0}
    hub._records = [parent.record, stale]
    live_records = [parent.record, stale]
    monkeypatch.setattr(hub, "refresh_records", lambda: list(live_records))
    try:
        with TestClient(hub.app) as client:
            headers = {"x-csrf-token": login(client)}
            hub.attach_session("runtime-1")
            with pytest.raises(live.LiveError, match="still starting"):
                hub.attach_session("child")
            live_records[1] = child.record
            response = client.post(
                "/api/sessions/runtime-1/fork",
                headers=headers,
                json={"created_at": 1.5, "name": "fork"},
            )
            assert response.status_code == 200
            assert response.json() == {"runtime_id": "child"}
            assert child.attached_by == "web"
    finally:
        hub.stop()
        parent.close()
        child.close()


def test_starting_fork_leaves_parent_controls_responsive():
    worker = FakeWorker()
    started, release = threading.Event(), threading.Event()
    def fork_reply(at, name):
        started.set()
        assert release.wait(5)
        return "child"

    worker.worker.agent = SimpleNamespace(fork_reply=fork_reply)
    hub = make_hub()
    hub._records = [worker.record]
    try:
        link = hub.attach_session("runtime-1").link
        operation = worker.worker.cancellation.begin("parent")
        result = []
        thread = threading.Thread(target=lambda: result.append(link.request({
            "type": "fork_reply", "created_at": 1,
        })))
        thread.start()
        assert started.wait(2)
        link.send({"type": "cancel", "operation_id": operation})
        assert wait_until(lambda: worker.worker.cancellation.cancelled, timeout=2)
        release.set()
        thread.join(5)
        assert result[0]["runtime_id"] == "child"
    finally:
        release.set()
        hub.stop()
        worker.close()


def test_process_endpoints_relay_reads_and_stops_to_the_attached_worker():
    worker = FakeWorker()
    reads, stops = [], []

    def read_process_output(process_id, **kwargs):
        reads.append((process_id, kwargs))
        if process_id != "1":
            return {"error": f"Unknown managed process: {process_id}", "success": False}
        return {"start": 0, "end": 3, "size": 3, "status": "running", "text": "ok\n", "success": True}

    activity = [
        {"process_id": "1", "label": "dev", "status": "running"},
        {"process_id": "2", "label": "", "status": "exited"},
    ]
    worker.worker.agent = SimpleNamespace(
        tool_executor=SimpleNamespace(
            read_process_output=read_process_output, process_activity=lambda: activity
        ),
        stop_managed_process=lambda process_id, label: stops.append((process_id, label)),
    )
    hub = make_hub()
    hub._records = [worker.record]
    try:
        with TestClient(hub.app) as client:
            csrf = login(client)
            url = "/api/sessions/runtime-1/processes/1"
            # Reads require an attached session.
            assert client.get(f"{url}/output").status_code == 409
            hub.attach_session("runtime-1")

            response = client.get(f"{url}/output", params={"before": 100, "limit": 10})
            assert response.status_code == 200
            assert response.json() == {
                "start": 0, "end": 3, "size": 3, "status": "running", "text": "ok\n",
            }
            assert reads[-1] == ("1", {"stream": "log", "offset": None, "before": 100, "limit": 10})
            assert client.get(
                "/api/sessions/runtime-1/processes/9/output", params={"stream": "events"}
            ).status_code == 404
            assert client.get(f"{url}/output", params={"stream": "secrets"}).status_code == 400
            assert client.get(f"{url}/output", params={"offset": -1}).status_code == 400

            assert client.post(f"{url}/stop").status_code == 403
            assert client.post(f"{url}/stop", headers={"x-csrf-token": csrf}).status_code == 200
            assert wait_until(lambda: stops == [("1", "dev")])
            # Unknown and exited processes are reported, not silently accepted.
            for missing in ("9", "2", "dev"):
                response = client.post(
                    f"/api/sessions/runtime-1/processes/{missing}/stop",
                    headers={"x-csrf-token": csrf},
                )
                assert response.status_code == 409
            assert stops == [("1", "dev")]
    finally:
        hub.stop()
        worker.close()


def test_path_completion_endpoint_stays_inside_the_workspace(tmp_path):
    workspace = tmp_path / "ws"
    (workspace / "src").mkdir(parents=True)
    (tmp_path / "secret-dir").mkdir()
    hub = make_hub()
    add_session(hub, "s1", cwd=str(workspace))
    with TestClient(hub.app) as client:
        login(client)
        for query in ("../", "../sec", f"{tmp_path}/"):
            completions = client.get(
                "/api/sessions/s1/path-completions", params={"query": query}
            ).json()["completions"]
            assert not any("secret-dir" in item for item in completions)
        inside = client.get(
            "/api/sessions/s1/path-completions", params={"query": "src/"}
        ).json()["completions"]
        assert inside == [] or all(item.startswith("@src/") for item in inside)


def test_workspace_find_endpoint_matches_recursively(tmp_path):
    (tmp_path / "pkg" / "deep").mkdir(parents=True)
    (tmp_path / "pkg" / "deep" / "widget_view.py").write_text("x", encoding="utf-8")
    (tmp_path / "readme.md").write_text("x", encoding="utf-8")
    hub = make_hub()
    add_session(hub, "s1", cwd=str(tmp_path))
    with TestClient(hub.app) as client:
        assert client.get("/api/sessions/s1/files/find", params={"query": "wv"}).status_code == 403
        login(client)
        found = client.get("/api/sessions/s1/files/find", params={"query": "widview"}).json()
        assert found["results"][0] == {"path": "pkg/deep/widget_view.py", "type": "file"}
        dirs = client.get("/api/sessions/s1/files/find", params={"query": "deep"}).json()
        assert {"path": "pkg/deep", "type": "dir"} in dirs["results"]
        assert client.get("/api/sessions/s1/files/find", params={"query": ""}).status_code == 400
        assert client.get("/api/sessions/missing/files/find", params={"query": "x"}).status_code == 404


@pytest.mark.skipif(not __import__("shutil").which("rg"), reason="ripgrep not installed")
def test_workspace_text_search(tmp_path):
    (tmp_path / "src").mkdir()
    (tmp_path / "src" / "a.py").write_text("héllo Needle\nnone\nneedles\n", encoding="utf-8")
    (tmp_path / "notes.txt").write_text("x" * 1000 + "needle\n", encoding="utf-8")
    (tmp_path / ".gitignore").write_text("ignored/\n", encoding="utf-8")
    (tmp_path / "ignored").mkdir()
    (tmp_path / "ignored" / "b.py").write_text("needle\n", encoding="utf-8")
    outside = tmp_path.parent / f"{tmp_path.name}-outside"
    outside.mkdir()
    (outside / "c.py").write_text("needle\n", encoding="utf-8")
    (tmp_path / "link").symlink_to(outside)
    hub = make_hub()
    add_session(hub, "s1", cwd=str(tmp_path))
    url = "/api/sessions/s1/files/search"
    try:
        with TestClient(hub.app) as client:
            assert client.get(url, params={"query": "needle"}).status_code == 403
            login(client)
            result = client.get(url, params={"query": "needle"}).json()
            paths = {item["path"] for item in result["files"]}
            # .gitignore is honored and symlinks out of the workspace are not followed.
            assert paths == {"src/a.py", "notes.txt"}
            assert result["truncated"] is False
            first = next(item for item in result["files"] if item["path"] == "src/a.py")["matches"]
            assert [m["line"] for m in first] == [1, 3]
            # Ranges are character offsets, even after a multi-byte character.
            text, (start, end) = first[0]["text"], first[0]["ranges"][0]
            assert text[start:end] == "Needle"
            long = next(item for item in result["files"] if item["path"] == "notes.txt")["matches"][0]
            assert long["clipped"] and len(long["text"]) <= 240
            assert long["text"][slice(*long["ranges"][0])] == "needle"

            sensitive = client.get(url, params={"query": "Needle", "case": True}).json()
            assert sensitive["match_count"] == 1
            word = client.get(url, params={"query": "needle", "word": True}).json()
            assert word["match_count"] == 1  # not "needles" or "xxx…needle"
            regex = client.get(url, params={"query": "need.es", "regex": True}).json()
            assert regex["match_count"] == 1
            only_txt = client.get(url, params={"query": "needle", "include": "*.txt"}).json()
            assert [item["path"] for item in only_txt["files"]] == ["notes.txt"]
            no_src = client.get(url, params={"query": "needle", "exclude": "src"}).json()
            assert [item["path"] for item in no_src["files"]] == ["notes.txt"]

            bad = client.get(url, params={"query": "(", "regex": True})
            assert bad.status_code == 400
            assert client.get(url, params={"query": ""}).status_code == 400
    finally:
        (tmp_path / "link").unlink()
        for child in outside.iterdir():
            child.unlink()
        outside.rmdir()


@pytest.mark.skipif(not __import__("shutil").which("rg"), reason="ripgrep not installed")
def test_text_search_caps_matches(tmp_path, monkeypatch):
    from ene.hub import files as hubfiles

    monkeypatch.setattr(hubfiles, "MAX_SEARCH_MATCHES", 5)
    (tmp_path / "many.txt").write_text("hit\n" * 50, encoding="utf-8")
    result = hubfiles.TextSearch().search("k", tmp_path, "hit")
    assert result["match_count"] == 5
    assert result["truncated"] is True and result["reason"] == "limit"


@pytest.mark.skipif(os.name == "nt", reason="uses a shell-script stand-in for rg")
def test_text_search_stops_at_the_deadline(tmp_path, monkeypatch):
    from ene.hub import files as hubfiles

    fake = tmp_path / "rg"
    fake.write_text("#!/bin/sh\nexec sleep 30\n", encoding="utf-8")
    fake.chmod(0o755)
    monkeypatch.setattr(hubfiles.shutil, "which", lambda name: str(fake))
    monkeypatch.setattr(hubfiles, "SEARCH_TIMEOUT", 0.3)
    started = time.monotonic()
    result = hubfiles.TextSearch().search("k", tmp_path, "anything")
    assert time.monotonic() - started < 5
    assert result["truncated"] is True and result["reason"] == "timeout"


@pytest.mark.skipif(not __import__("shutil").which("rg"), reason="ripgrep not installed")
def test_text_search_flags_files_capped_per_file(tmp_path, monkeypatch):
    from ene.hub import files as hubfiles

    monkeypatch.setattr(hubfiles, "MAX_MATCHES_PER_FILE", 3)
    (tmp_path / "many.txt").write_text("hit\n" * 10, encoding="utf-8")
    (tmp_path / "few.txt").write_text("hit\n" * 2, encoding="utf-8")
    result = hubfiles.TextSearch().search("k", tmp_path, "hit")
    files = {item["path"]: item for item in result["files"]}
    assert len(files["many.txt"]["matches"]) == 3 and files["many.txt"]["capped"] is True
    assert files["few.txt"]["capped"] is False
    assert result["per_file_limit"] == 3 and result["truncated"] is False


def test_remote_session_reports_forks_to_the_hub():
    session = RemoteSession("s1", {})
    forks = []
    session.on_forked = forks.append
    session.ingest({"type": "session_forked", "data": {"runtime_id": "r2", "name": ""}})
    session.ingest({"type": "session_forked", "data": {}})
    assert forks == ["r2"]


def test_hub_opens_a_fork_and_tells_browsers_to_focus_it(monkeypatch):
    hub = make_hub()
    add_session(hub, "s1")

    def fake_attach(runtime_id):
        return add_session(hub, runtime_id)

    monkeypatch.setattr(hub, "attach_session", fake_attach)
    monkeypatch.setattr(hub, "warm_path_index", lambda session: None)
    with TestClient(hub.app) as client:
        client.post("/api/login", json={"token": "correct-token"})
        headers = {"origin": "http://testserver"}
        with client.websocket_connect("/api/ws", headers=headers) as control:
            receive_type(control, "sessions")
            hub._open_fork("s1", "r2")
            listing = receive_type(control, "sessions")
            assert "r2" in [session["id"] for session in listing["sessions"]]
            focus = control.receive_json()
            assert focus == {"type": "focus", "id": "r2", "source": "s1", "reason": "fork"}


# -- regressions from the Web UI review ----------------------------------------

def test_dropped_socket_mid_forward_delivers_a_submit_exactly_once():
    """A socket torn down while its submit is being forwarded must not let a
    retry deliver the message again, nor kill a socket waiting on it."""
    import asyncio

    hub = make_hub()
    session = add_session(hub, "s1")
    delivered = []

    class SlowLink:
        def request(self, message):
            time.sleep(0.3)  # the forward is still in flight on a thread
            delivered.append(message["action_id"])
            return {"ok": True}

    session.link = SlowLink()
    action = {"type": "submit", "text": "hello", "action_id": "a1"}

    async def scenario():
        first = asyncio.ensure_future(hub._deduplicated_forward("s1", action))
        await asyncio.sleep(0.05)
        # The browser re-sends on a second socket while the first one waits.
        second = asyncio.ensure_future(hub._deduplicated_forward("s1", action))
        await asyncio.sleep(0.05)
        first.cancel()  # the first socket goes away mid-forward
        waited = await second
        retried = await hub._deduplicated_forward("s1", action)  # a later reconnect
        return waited, retried

    loop = asyncio.new_event_loop()
    try:
        waited, retried = loop.run_until_complete(scenario())
    finally:
        loop.close()
    assert waited == (True, True)
    assert retried == (True, True)
    assert delivered == ["a1"]


def test_browser_that_falls_behind_retained_history_is_resynced(monkeypatch):
    hub = make_hub()
    session = add_session(hub, "s1")
    session.events.publish("user_message", text="first")
    wait_events = session.wait_events
    burst = []

    async def bursty_wait(after_seq, timeout):
        if not burst:
            # More events than the bounded history holds arrive before this
            # socket sends them, as for a slow browser during a chatty command.
            burst.append(True)
            for index in range(2500):
                session.events.publish("output", text=f"line {index}")
        return await wait_events(after_seq, timeout)

    monkeypatch.setattr(session, "wait_events", bursty_wait)
    with TestClient(hub.app) as client:
        login(client)
        with client.websocket_connect(
            "/api/ws?session=s1", headers={"origin": "http://testserver"}
        ) as sock:
            initial = receive_type(sock, "state")
            resync = sock.receive_json()
            assert resync["type"] == "state"
            assert resync["resync"] is True
            assert resync["replay_from"] > initial["latest_seq"] + 1
            assert sock.receive_json()["seq"] == resync["replay_from"]


def test_directory_endpoints_do_not_block_the_event_loop(monkeypatch, tmp_path):
    import asyncio
    from pathlib import Path

    def on_loop():
        try:
            asyncio.get_running_loop()
            return True
        except RuntimeError:
            return False

    seen = {}
    iterdir = Path.iterdir

    def recording_iterdir(path):
        if path == tmp_path:
            seen["fs"] = on_loop()
        return iterdir(path)

    def summaries(work_dir=None):
        seen["conversations"] = on_loop()
        return []

    def personas(work_dir=None):
        seen["options"] = on_loop()
        return {}

    monkeypatch.setattr(Path, "iterdir", recording_iterdir)
    monkeypatch.setattr("ene.session_store.saved_session_summaries", summaries)
    monkeypatch.setattr("ene.personas.list_personas", personas)
    hub = make_hub()
    with TestClient(hub.app) as client:
        login(client)
        for path in ("/api/fs", "/api/conversations", "/api/options"):
            key = path.rsplit("/", 1)[-1]
            reply = client.get(path, params={"path" if key == "fs" else "cwd": str(tmp_path)})
            assert reply.status_code == 200, reply.text
    # Disk work (slow on network filesystems) runs off the loop that serves
    # every browser stream.
    assert seen == {"fs": False, "conversations": False, "options": False}


def test_activity_renews_the_login_cookie():
    """The cookie follows the hub's sliding expiry, so a browser in use is not
    signed out a fixed time after it logged in."""
    hub = make_hub()
    with TestClient(hub.app) as client:
        csrf = login(client)
        cookie = client.get("/api/sessions").headers.get("set-cookie", "")
        assert cookie.startswith(f"{hub_module.COOKIE_NAME}=")
        assert f"Max-Age={hub_module.SESSION_TTL}" in cookie
        assert "HttpOnly" in cookie and "SameSite=strict" in cookie
        # Logging out deletes the cookie and does not renew it.
        logout = client.post("/api/logout", headers={"x-csrf-token": csrf})
        cookies = logout.headers.get_list("set-cookie")
        assert len(cookies) == 1 and "Max-Age=0" in cookies[0]
        # Signed-out requests get no cookie.
        assert "set-cookie" not in client.get("/api/sessions").headers


def test_foreign_origin_is_rejected_with_its_own_close_code():
    """An origin mismatch (often a reverse proxy rewriting Host) must not look
    like an expired login, which would loop the browser through sign-in."""
    hub = make_hub()
    logged = []
    hub._log = logged.append
    with TestClient(hub.app) as client:
        login(client)
        for _ in range(2):
            with client.websocket_connect(
                "/api/ws", headers={"origin": "https://ene.example.com"}
            ) as sock:
                with pytest.raises(WebSocketDisconnect) as exc:
                    sock.receive_json()
            assert exc.value.code == 4400
    assert len(logged) == 1
    assert "https://ene.example.com" in logged[0] and "testserver" in logged[0]


def test_state_frame_reports_the_largest_accepted_frame():
    hub = make_hub()
    add_session(hub, "s1")
    with TestClient(hub.app) as client:
        login(client)
        with client.websocket_connect(
            "/api/ws?session=s1", headers={"origin": "http://testserver"}
        ) as sock:
            assert receive_type(sock, "state")["max_frame_bytes"] == 256 * 1024


def test_hashed_assets_are_cacheable_and_compressed():
    from pathlib import Path

    assets = Path(hub_module.__file__).resolve().parent.parent / "web" / "dist" / "assets"
    script = max(assets.glob("*.js"), key=lambda path: path.stat().st_size)
    hub = make_hub()
    with TestClient(hub.app) as client:
        reply = client.get(f"/assets/{script.name}", headers={"accept-encoding": "gzip"})
        assert reply.status_code == 200
        assert reply.headers["content-encoding"] == "gzip"
        assert "immutable" in reply.headers["cache-control"]
        assert reply.content == script.read_bytes()
        # The page itself is never cached, so a rebuilt UI is picked up.
        assert client.get("/").headers["cache-control"] == "no-store"


def test_remote_session_keeps_choice_questions_and_the_plan():
    session = RemoteSession("s1", {})
    plan = [{"step": "Read", "status": "completed"}, {"step": "Fix", "status": "in_progress"}]
    session.hydrate({
        "active_prompt": {
            "id": "c1", "kind": "choice", "message": "Which?", "choices": [], "default": "",
            "options": [{"label": "A", "description": "first"}, {"label": "B"}, {"bad": 1}],
            "multiple": True, "allow_other": False,
        },
        "plan": plan,
    })
    assert session.prompt["options"] == [{"label": "A", "description": "first"}, {"label": "B"}]
    assert session.prompt["multiple"] is True and session.prompt["allow_other"] is False
    assert session.plan == plan
    assert session.summary()["state"] == "input"

    session.ingest({"type": "plan_update", "data": {"plan": [{"step": "Fix", "status": "completed"}]}})
    assert session.plan == [{"step": "Fix", "status": "completed"}]
    session.ingest({"type": "plan_update", "data": {"plan": [{"step": "X", "status": "bogus"}]}})
    assert session.plan == []
    session.reset()
    assert session.plan == [] and session.prompt is None


def test_record_state_reports_a_waiting_question_first():
    assert hub_module._record_state({"busy": True, "awaiting_input": True}) == "input"
    assert hub_module._record_state({"busy": True}) == "working"


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("/clear", True),
        ("  /CLEAR  ", True),
        ("/clear ignored-name", True),
        ("/clear/path", False),
        ("/clearing", False),
        ("please /clear", False),
        ("", False),
    ],
)
def test_is_clear_command(text, expected):
    assert hub_module._is_clear_command(text) is expected


def test_hub_clear_session_replaces_with_same_workspace_and_model(monkeypatch, tmp_path):
    hub = make_hub()
    old = add_session(hub, "s1", cwd=str(tmp_path), model="claude")
    old.context_status = {"context_tokens": 10, "context_limit": 100, "reasoning_effort": "medium"}
    hub._records = [{
        "runtime_id": "s1",
        "name": "work",
        "workspace": str(tmp_path),
        "model": "gpt",
        "options": {"model": "gpt", "persona": "explorer", "resume": "old-conv", "draft": "stale"},
    }]

    started = []
    ended = []

    def fake_start(*, name, workspace, options):
        started.append((name, workspace, options))
        rec = {"runtime_id": "s2", "name": name, "workspace": workspace, "model": options["model"], "options": options}
        hub._records.append(rec)
        return rec

    def fake_attach(runtime_id):
        return add_session(hub, runtime_id, cwd=str(tmp_path), model="claude")

    def fake_end(runtime_id):
        ended.append(runtime_id)
        hub._sessions.pop(runtime_id, None)
        hub._records = [r for r in hub._records if r["runtime_id"] != runtime_id]
        hub._notify_control()

    monkeypatch.setattr(hub_module, "start_session", fake_start)
    monkeypatch.setattr(hub, "refresh_records", lambda: list(hub._records))
    monkeypatch.setattr(hub, "attach_session", fake_attach)
    monkeypatch.setattr(hub, "warm_path_index", lambda session: None)
    monkeypatch.setattr(hub, "end_session", fake_end)

    with TestClient(hub.app) as client:
        hub._order = ["s0", "s1", "s9"]
        login(client)
        headers = {"origin": "http://testserver"}
        with client.websocket_connect("/api/ws", headers=headers) as control:
            receive_type(control, "sessions")
            replacement = hub.clear_session("s1")
            assert replacement.id == "s2"
            listing = receive_type(control, "sessions")
            assert "s2" in [item["id"] for item in listing["sessions"]]
            focus = control.receive_json()
            assert focus == {"type": "focus", "id": "s2", "source": "s1"}

    assert started == [(
        "",
        str(tmp_path),
        {
            "model": "claude",
            "persona": "explorer",
            "resume": None,
            "verbose": False,
            "stream": True,
            "reasoning_effort": "medium",
        },
    )]
    assert ended == ["s1"]
    assert hub._order == ["s0", "s2", "s9"]


def test_hub_clear_session_strips_temporary_endpoint_options(monkeypatch, tmp_path):
    hub = make_hub()
    add_session(hub, "s1", cwd=str(tmp_path), model="temp-id")
    hub._records = [{
        "runtime_id": "s1",
        "workspace": str(tmp_path),
        "model": "temp-id",
        "options": {
            "model": "temp-id",
            "base_url": "http://localhost:8000/v1",
            "api": "chat_completions",
            "model_profile": "qwen3.8-27b",
            "context_length": 65536,
            "max_output_tokens": 4096,
            "persona": "coder",
        },
    }]
    launched = []

    def fake_start(*, name, workspace, options):
        launched.append(options)
        return {"runtime_id": "s2", "workspace": workspace, "options": options}

    monkeypatch.setattr(hub_module, "start_session", fake_start)
    monkeypatch.setattr(hub, "refresh_records", lambda: list(hub._records))
    monkeypatch.setattr(hub, "attach_session", lambda rid: add_session(hub, rid, cwd=str(tmp_path)))
    monkeypatch.setattr(hub, "warm_path_index", lambda session: None)
    monkeypatch.setattr(hub, "end_session", lambda rid: hub._sessions.pop(rid, None))

    hub.clear_session("s1")

    assert launched == [{
        "persona": "coder",
        "resume": None,
        "verbose": False,
        "stream": True,
    }]


def test_hub_clear_session_keeps_current_session_on_failure(monkeypatch, tmp_path):
    hub = make_hub()
    add_session(hub, "s1", cwd=str(tmp_path), model="gpt")
    ended = []
    killed = []

    monkeypatch.setattr(hub, "refresh_records", lambda: [])
    monkeypatch.setattr(hub, "end_session", ended.append)
    monkeypatch.setattr(hub_module, "kill_session", killed.append)

    # Case 1: start_session fails -> old session stays alive.
    monkeypatch.setattr(
        hub_module, "start_session",
        lambda **_: (_ for _ in ()).throw(live.LiveError("model unavailable")),
    )
    with pytest.raises(live.LiveError, match="model unavailable"):
        hub.clear_session("s1")
    assert hub.get_session("s1") is not None
    assert ended == []

    # Case 2: attach_session fails -> newly started worker is cleaned up, old stays alive.
    orphan = {"runtime_id": "s2", "workspace": str(tmp_path)}
    monkeypatch.setattr(hub_module, "start_session", lambda **_: orphan)
    monkeypatch.setattr(
        hub, "attach_session",
        lambda rid: (_ for _ in ()).throw(live.LiveError("attach failed")),
    )
    with pytest.raises(live.LiveError, match="attach failed"):
        hub.clear_session("s1")
    assert killed == [orphan]
    assert hub.get_session("s1") is not None
    assert ended == []


def test_websocket_submit_clear_replaces_and_focuses_session(monkeypatch, tmp_path):
    hub = make_hub()
    add_session(hub, "s1", cwd=str(tmp_path), model="gpt")
    started = threading.Event()
    proceed = threading.Event()

    def fake_clear(runtime_id):
        started.set()
        proceed.wait(timeout=2)
        add_session(hub, "s2", cwd=str(tmp_path), model="gpt")
        hub._control.publish("session_focus", id="s2", source=runtime_id)
        hub._notify_control()
        hub._sessions.pop(runtime_id, None)
        hub._notify_control()

    monkeypatch.setattr(hub, "clear_session", fake_clear)

    with TestClient(hub.app) as client:
        login(client)
        headers = {"origin": "http://testserver"}
        with (
            client.websocket_connect("/api/ws", headers=headers) as control,
            client.websocket_connect("/api/ws?session=s1", headers=headers) as sock,
        ):
            receive_type(control, "sessions")
            state = receive_type(sock, "state")
            assert "clear" in state["commands"]

            sock.send_json({"type": "submit", "text": "/clear", "action_id": "a1"})
            assert receive_type(sock, "accepted")["action_id"] == "a1"
            assert started.wait(timeout=2)

            # A second /clear while the first is in flight is rejected cleanly.
            sock.send_json({"type": "submit", "text": "/clear", "action_id": "a2"})
            assert receive_type(sock, "accepted")["action_id"] == "a2"
            rejected = receive_type(sock, "submission_rejected")
            assert rejected["data"]["action_id"] == "a2"
            assert "already clearing" in rejected["data"]["error"]

            proceed.set()
            focus = receive_type(control, "focus")
            assert focus == {"type": "focus", "id": "s2", "source": "s1"}


def test_websocket_submit_clear_reports_error_and_keeps_session(monkeypatch, tmp_path):
    hub = make_hub()
    add_session(hub, "s1", cwd=str(tmp_path), model="gpt")
    monkeypatch.setattr(
        hub, "clear_session",
        lambda rid: (_ for _ in ()).throw(live.LiveError("startup timed out")),
    )

    with TestClient(hub.app) as client:
        login(client)
        headers = {"origin": "http://testserver"}
        with client.websocket_connect("/api/ws?session=s1", headers=headers) as sock:
            receive_type(sock, "state")
            sock.send_json({"type": "submit", "text": "/clear", "action_id": "a1"})
            assert receive_type(sock, "accepted")["action_id"] == "a1"
            err = receive_type(sock, "error")
            assert "startup timed out" in err["data"]["text"]
    assert hub.get_session("s1") is not None
    assert "s1" not in hub._clearing


def test_session_tracks_active_viewers_across_browsers(monkeypatch):
    hub = make_hub()
    add_session(hub, "s1")
    monkeypatch.setattr(hub, "_start_poller", lambda: None)
    origin = {"origin": "http://testserver"}

    def viewers_from(control):
        frame = receive_type(control, "sessions")
        return next(item["viewers"] for item in frame["sessions"] if item["id"] == "s1")

    with TestClient(hub.app) as client:
        login(client)
        with client.websocket_connect("/api/ws", headers=origin) as control:
            assert viewers_from(control) == 0
            with client.websocket_connect("/api/ws?session=s1&active=1", headers=origin) as first:
                state1 = receive_type(first, "state")
                assert state1["viewers"] == 1
                assert viewers_from(control) == 1
                with client.websocket_connect("/api/ws?session=s1&active=0", headers=origin) as second:
                    state2 = receive_type(second, "state")
                    assert state2["viewers"] == 1
                    second.send_json({"type": "visibility", "active": True})
                    assert viewers_from(control) == 2
                    second.send_json({"type": "visibility", "active": False})
                    assert viewers_from(control) == 1
            assert viewers_from(control) == 0


def test_concurrent_prompt_response_acknowledges_only_the_winner(monkeypatch):
    worker = FakeWorker()
    hub = make_hub()
    hub._records = [worker.record]
    monkeypatch.setattr(hub, "_start_poller", lambda: None)
    answers = []
    asker = threading.Thread(
        target=lambda: answers.append(
            worker.worker.prompts.ask("select", "Proceed?", choices=["yes", "no"])
        ),
        daemon=True,
    )
    try:
        hub.attach_session("runtime-1")
        asker.start()
        assert wait_until(lambda: worker.worker.prompts.active is not None)
        prompt_id = worker.worker.prompts.active.id

        with TestClient(hub.app) as client:
            login(client)
            origin = {"origin": "http://testserver"}
            with (
                client.websocket_connect("/api/ws?session=runtime-1", headers=origin) as first,
                client.websocket_connect("/api/ws?session=runtime-1", headers=origin) as second,
            ):
                receive_type(first, "state")
                receive_type(second, "state")
                first.send_json({"type": "prompt_response", "id": prompt_id, "answer": "yes"})
                assert receive_type(first, "prompt_ack")["ok"] is True
                second.send_json({"type": "prompt_response", "id": prompt_id, "answer": "no"})
                loser_ack = receive_type(second, "prompt_ack")
                assert loser_ack["ok"] is False
                assert "already answered" in loser_ack["error"]
        asker.join(timeout=5)
        assert answers == ["yes"]
    finally:
        hub.stop()
        worker.close()
