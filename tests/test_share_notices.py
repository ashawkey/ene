"""Command notices have the same privacy policy live, on replay, and in history."""

from concurrent.futures import ThreadPoolExecutor
from contextlib import nullcontext
from types import SimpleNamespace

import pytest

from ene.backend.commands import AgentCommandsMixin
from ene.hub.server import _browser_event
from ene.live_worker import _replay_events
from ene.ui import AgentConsole
from ene.utils.io import AgentEvent, EventHub, InputBroker
from test_hub_sharing import client, guest, hub, owner, session_ids, socket


def test_real_command_answers_project_by_origin_not_rendering_method():
    events = EventHub()
    agent = AgentCommandsMixin()
    agent.console = AgentConsole(events=events, render_terminal=False)
    agent._operation = lambda _: nullcontext()
    agent.provider_name = agent.model_alias = "provider"

    def login(interaction):
        with ThreadPoolExecutor(max_workers=1) as executor:
            executor.submit(interaction.notify, "private login URL").result()
        agent.console.debug("private provider diagnostic")
        raise RuntimeError("private provider error")

    agent.provider = SimpleNamespace(login=login, auth_status=lambda: "private account status")
    for command, expected in [
        ("/LoGiN", {"output", "debug", "error"}),
        ("/Auth", {"system"}),
        ("/star", {"warning"}),
    ]:
        before = events.latest_seq
        agent._handle_command(command)
        notices = [e for e in events.after(before) if e.type in expected]
        assert {e.type for e in notices} == expected
        for event in notices:
            assert event.data["command_name"] == command.lower()
            assert _browser_event(event, None) == event.to_dict()
            assert _browser_event(event, "read") is None
            assert _browser_event(event, "collab") is None

    for command in ("/help", "/tr unknown", "/typo"):
        agent._handle_command(command)
        event = events.snapshot()[-1]
        assert event.data["command_name"] == command.split()[0]
        assert _browser_event(event, "collab") == event.to_dict()
        assert _browser_event(event, "read") is None

    # A failure escaping the handler must not become an unmarked round notice.
    def fail():
        raise OSError("private agents path")

    agent.presence = SimpleNamespace(refresh=fail)
    agent._handle_command("/agents")
    event = events.snapshot()[-1]
    assert "private agents path" in event.data["text"]
    assert _browser_event(event, "collab") is None


@pytest.mark.parametrize("kind", ["output", "debug", "system", "error", "warning"])
def test_guest_omits_ambiguous_legacy_notices_but_not_current_conversation(kind):
    for provenance in ({}, {"command": True}, {"command": True, "command_name": ""}):
        old = AgentEvent(1, kind, {"text": "ambiguous", **provenance}, 0.0)
        assert _browser_event(old, None) == old.to_dict()
        assert _browser_event(old, "read") is None
        assert _browser_event(old, "collab") is None

    events = EventHub()
    console = AgentConsole(events=events, render_terminal=False)
    emit = {"output": console.print, "warning": console.warn}.get(kind) or getattr(console, kind)
    emit("ordinary round notice")
    event = events.snapshot()[-1]
    assert _browser_event(event, "collab") == event.to_dict()
    assert bool(_browser_event(event, "read")) == (kind != "debug")


@pytest.mark.parametrize("text", ["/AUTH account", "@/resume private", "/wait 1s @/login account"])
def test_private_input_echo_queue_and_withdrawal(text):
    events = EventHub()
    broker = InputBroker(events)
    item = broker.submit(text)
    broker.withdraw(item.id)
    console = AgentConsole(events=events, render_terminal=False)
    for source in ("terminal", "web", "replay"):
        console.user_input(text, source=source, with_rule=False)
    for event in events.snapshot():
        assert event.data["owner_only"] is True
        assert _browser_event(event, None) == event.to_dict()
        legacy = AgentEvent(event.seq, event.type,
                            {k: v for k, v in event.data.items() if k != "owner_only"}, event.timestamp)
        for mode in ("read", "collab"):
            assert _browser_event(event, mode) is None
            assert _browser_event(legacy, mode) is None

    broker.submit("ordinary draft")
    with pytest.raises(ValueError, match="cannot be combined"):
        broker.submit("@/login private")
    assert broker.submission.text == "ordinary draft"


def test_only_worker_generated_omission_marker_is_shared():
    prompt = {"type": "user_message", "data": {"text": "ordinary question about /auth"}}
    replay = _replay_events([prompt, {"type": "debug", "data": {"text": "hidden detail"}}])
    assert replay[0] == prompt
    marker = replay[1]
    for mode in ("read", "collab"):
        event = AgentEvent(2, marker["type"], marker["data"], 0.0)
        assert _browser_event(event, mode)["data"]["text"] == "1 message hidden"
        unmarked = AgentEvent(2, "system", {"source": "replay", "text": "private notice"}, 0.0)
        assert _browser_event(unmarked, mode) is None


@pytest.mark.parametrize("mode", ["read", "collab"])
def test_guest_pending_snapshot_replay_history_and_live_echo(hub, client, owner, mode):
    session = hub.get_session("shared")
    secret = "/wait 1s @/RESUME private-target"

    def ingest(kind, **data):
        session.ingest({"type": kind, "data": data})

    # Legacy history and a hydrated attach snapshot with no origin markers.
    ingest("user_message", text=secret, source="replay")
    ingest("pending_cleared", text=secret, reason="withdrawn")
    ingest("draft_set", text=secret)
    ingest("assistant_message", text="shared reply")
    session.hydrate({"pending": {"id": "p", "text": secret}})
    path = "/api/ws?session=shared"
    with socket(client, path) as ws:
        assert ws.receive_json()["pending"]["text"] == secret
        assert ws.receive_json()["data"]["text"] == secret

    base = guest(client, owner, mode)
    with socket(client, base + path) as ws:
        assert ws.receive_json().get("pending") is None
        assert ws.receive_json()["data"]["text"] == "shared reply"
        ws.send_json({"type": "history", "before": session.events.latest_seq + 1})
        assert [e["data"]["text"] for e in ws.receive_json()["events"]] == ["shared reply"]
        ingest("pending_set", text=secret, id="private")
        ingest("user_message", text=secret)
        ingest("draft_set", text=secret)
        ingest("user_message", text="ordinary input")
        assert ws.receive_json()["data"]["text"] == "ordinary input"
        ingest("pending_set", id="editable", text="edit @/resume.txt")
        if mode == "collab":
            assert ws.receive_json()["data"]["text"] == "edit @/resume.txt"
            ingest("draft_set", text="discuss /resume")
            assert ws.receive_json()["data"]["text"] == "discuss /resume"
    with socket(client, base + path) as ws:
        state = ws.receive_json()
        if mode == "collab":
            assert state["pending"]["text"] == "edit @/resume.txt"
        else:
            assert state.get("pending") is None
