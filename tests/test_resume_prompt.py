"""Roundtrip coverage for the prompt prefix and skill catalog on resume."""

import json
from contextlib import closing
from types import SimpleNamespace

import pytest

from ene.backend import LLMAgent
from ene.messages import Message, ORIGIN_SKILL_CATALOG
from ene.session_store import SessionStore
from ene.ui import AgentConsole


@pytest.mark.parametrize(("old_description", "legacy"), [
    ("Original catalog entry", False), (None, False), ("Legacy catalog entry", True),
], ids=["updated", "empty-baseline", "missing-baseline"])
def test_resume_preserves_prompt_and_appends_only_missing_catalog_delta(tmp_path, monkeypatch, old_description, legacy):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setattr("ene.skills.BUNDLED_SKILLS_DIR", tmp_path / "no-bundled-skills")
    monkeypatch.setattr("ene.backend.create_provider", lambda *_: SimpleNamespace(close=lambda: None))

    def fresh_agent():
        return closing(LLMAgent(
            model="test-model", api_key="", base_url="", work_dir=str(tmp_path),
            console=AgentConsole(render_terminal=False), terminal_prompts=False,
        ))

    def write_skill(description):
        path = tmp_path / ".ene/skills/example/SKILL.md"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(f"---\nname: example\ndescription: {description}\n---\nExample body.\n")

    instructions = tmp_path / "AGENTS.md"
    instructions.write_text("Original project instructions.")
    baseline = {}
    if old_description is not None:
        write_skill(old_description)
        baseline = {"example": old_description}
    with fresh_agent() as agent:
        original_prompt = agent.context.system_prompt.text
        assert "Original project instructions." in original_prompt
        if old_description is not None:
            assert old_description in original_prompt
        agent.context.add(Message.user("Remember this turn."))
        history = agent.save_session("saved")

    store = SessionStore(history.parent.parent, "saved")
    saved = store.materialize()
    assert saved["prompt_skills"] == baseline
    if legacy:
        del saved["prompt_skills"]
        store.commit(saved, parent_id=store.head_id, code_parent_id=None, changes=[], reason="round")

    instructions.write_text("Revised project instructions.")
    write_skill("Revised catalog entry")
    with fresh_agent() as resumed:
        assert "Revised project instructions." in resumed.system_prompt
        assert "Revised catalog entry" in resumed.system_prompt
        assert resumed.load_session("saved")
        assert resumed.system_prompt == resumed.context.system_prompt.text == original_prompt
        user, delta = resumed.context.messages
        assert user.text == "Remember this turn."
        assert delta.origin == ORIGIN_SKILL_CATALOG
        expected = {"added": {}, "updated": {}, "removed": []}
        expected["added" if old_description is None else "updated"] = {"example": "Revised catalog entry"}
        if legacy:
            expected = {"available": {"example": "Revised catalog entry"}}
        assert json.loads(delta.text.split("\n", 1)[1]) == expected
        saved_messages = [message.to_wire() for message in resumed.context.messages]
        resumed.save_session("saved")

    # Resuming again should replay the saved delta, not append it a second time.
    with fresh_agent() as again:
        assert again.load_session("saved")
        assert again.system_prompt == again.context.system_prompt.text == original_prompt
        assert [message.to_wire() for message in again.context.messages] == saved_messages
        again._start_fresh_session("fresh", None)
        assert "Revised project instructions." in again.system_prompt
        assert again.context.messages == []
