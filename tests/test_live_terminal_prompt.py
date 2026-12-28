"""Prompt cleanup in the attached terminal as worker events arrive."""

from unittest.mock import Mock

import pytest

from ene.live import LiveError
from ene.live_terminal import LiveTerminal


@pytest.mark.parametrize("answer", [None, "yes"], ids=["cancel", "answer"])
@pytest.mark.parametrize("send_fails", [False, True], ids=["sent", "disconnected"])
def test_local_prompt_cleanup_preserves_next_prompt(answer, send_fails):
    client = LiveTerminal({})
    first = {"id": "first", "kind": "text", "message": "First?"}
    second = {"id": "second", "kind": "text", "message": "Second?"}
    client._event({"type": "prompt_open", "data": first})
    client.console.ask_text_terminal = Mock(return_value=answer)

    def send(_message):
        # The reader can deliver the next prompt before the local send returns.
        client._event({"type": "prompt_open", "data": second})
        if send_fails:
            raise LiveError("Connection lost")

    client._send = Mock(side_effect=send)
    client._answer_prompt(first)

    expected = {"type": "prompt_cancel", "id": "first"} if answer is None else {
        "type": "prompt_response", "id": "first", "answer": answer,
    }
    client._send.assert_called_once_with(expected)
    assert client.prompt is second


def test_only_matching_resolution_clears_open_prompt():
    client = LiveTerminal({})
    current = {"id": "current", "kind": "text"}
    client._event({"type": "prompt_open", "data": current})
    client._event({"type": "prompt_resolved", "data": {"id": "previous"}})
    assert client.prompt is current
    client._event({"type": "prompt_resolved", "data": {"id": "current"}})
    assert client.prompt is None
