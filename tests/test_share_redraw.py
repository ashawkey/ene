"""The rewind path must bracket the entire rebuilt transcript, not just the reset frame."""
from types import SimpleNamespace

from ene.backend.sessions import SessionMixin
from ene.live_worker import Worker
from ene.ui import AgentConsole


def test_same_conversation_checkout_advertises_new_epoch_after_replay(tmp_path):
    worker = Worker({"runtime_id": "worker", "token": "fixture", "workspace": str(tmp_path),
                     "conversation_id": "saved-A", "name": "A"})
    before = worker._share_epoch
    console = AgentConsole(events=worker.events, render_terminal=False)
    seen = []
    agent = SimpleNamespace(
        _session_id="saved-A", session_name="A", console=console,
        _session_redraw_guard=worker._session_redraw_guard,
        _restore_session_data=lambda _data: seen.append(worker._share_epoch),
        save_session=lambda *args, **kwargs: None,
        _replay_context=lambda: worker.events.publish("assistant_message", text="restored"),
    )
    worker.agent = agent
    SessionMixin._checkout_turn(agent, "revision", {}, None, code=False)
    assert seen == [""]
    assert [event.type for event in worker.events.snapshot()] == [
        "share_boundary", "timeline_reset", "assistant_message", "share_ready",
    ]
    assert worker._share_epoch and worker._share_epoch != before
    assert worker.events.snapshot()[-1].data["share_epoch"] == worker._share_epoch
