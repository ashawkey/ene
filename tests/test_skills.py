"""Tests for skill discovery issue reporting (shadowing + malformed skills)
and per-session skill load-count tracking (ene.skills / tools)."""

import json
from copy import deepcopy
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from ene import skills as skills_module
from ene.backend.skill_commands import SkillCommandsMixin
from ene.context import ContextManager, TokenEstimator
from ene.messages import Message
from ene.personas import advertised_skills
from ene.skills import build_skills_prompt_section, discover_skills
from ene.tools import ToolExecutor


def _write_skill(root: Path, ene_dir: str, name: str, body: str):
    d = root / ene_dir / "skills" / name
    d.mkdir(parents=True, exist_ok=True)
    (d / "SKILL.md").write_text(body, encoding="utf-8")
    return d


def _valid(name: str, desc: str = "does a thing, use when relevant") -> str:
    return f"---\nname: {name}\ndescription: {desc}\n---\nInstructions for {name}.\n"


# ----- discovery issue reporting -------------------------------------------

def test_bundled_skills_load_from_package_and_shadow_stale_copies(tmp_path, monkeypatch):
    bundled = tmp_path / "package-skills"
    project = tmp_path / "project"
    (bundled / "alpha").mkdir(parents=True)
    (bundled / "alpha" / "SKILL.md").write_text(
        _valid("alpha", "current bundled"), encoding="utf-8"
    )
    _write_skill(project, ".ene", "alpha", _valid("alpha", "stale project copy"))
    monkeypatch.setattr(skills_module, "BUNDLED_SKILLS_DIR", bundled)

    issues = {}
    skills = discover_skills(project, issues=issues)

    assert skills["alpha"]["description"] == "current bundled"
    assert Path(skills["alpha"]["dir"]) == bundled / "alpha"
    assert skills["alpha"]["source"] == "bundled"
    assert issues["shadowed"][0]["path"] == str(project / ".ene" / "skills" / "alpha" / "SKILL.md")


def test_project_skill_shadows_personal_skill(tmp_path, monkeypatch):
    project = tmp_path / "project"
    home = tmp_path / "home"
    # Path.home() follows HOME on POSIX, USERPROFILE on Windows.
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("USERPROFILE", str(home))
    _write_skill(project, ".ene", "dup", _valid("dup", "project copy"))
    _write_skill(home, ".ene", "dup", _valid("dup", "personal copy"))

    issues = {}
    skills = discover_skills(project, issues=issues)

    assert skills["dup"]["description"] == "project copy"
    assert skills["dup"]["source"] == "project"
    assert len(issues["shadowed"]) == 1
    assert issues["shadowed"][0]["name"] == "dup"


def test_discover_reports_malformed(tmp_path):
    _write_skill(tmp_path, ".ene", "broken", "no frontmatter here\n")
    _write_skill(tmp_path, ".ene", "ok", _valid("ok"))

    issues = {}
    skills = discover_skills(tmp_path, issues=issues)

    assert "ok" in skills
    assert "broken" not in skills
    assert len(issues["errors"]) == 1
    assert issues["errors"][0]["name"] == "broken"


# ----- prompt summary ------------------------------------------------------

class _SummaryAgent(SkillCommandsMixin):
    def __init__(self, skills, *, template="Persona instructions.\n{{ene:skills}}", tools=None):
        self.skills = skills
        self.persona = SimpleNamespace(
            template=template, tools=tools, bundled_skills=None, local_skills=True
        )
        self.exec_mode = False
        advertised = advertised_skills(self.persona, skills)
        self._prompt_skills = {name: info["description"] for name, info in advertised.items()}
        self.system_prompt = template.replace("{{ene:skills}}", build_skills_prompt_section(advertised))
        self.context = ContextManager(self.system_prompt)
        self.token_estimator = TokenEstimator()


def test_bundled_skills_are_discovered(tmp_path, monkeypatch):
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    issues = {}

    skills = discover_skills(tmp_path, issues=issues)

    expected = {
        path.parent.name for path in skills_module.BUNDLED_SKILLS_DIR.glob("*/SKILL.md")
    }
    assert {"plan", "reflection", "skill-creator"} <= expected
    assert set(skills) == expected
    assert issues["errors"] == []
    assert all(
        skill["source"] == "bundled" and not skill["warnings"]
        for skill in skills.values()
    )


def test_skill_creator_rule_requires_advertised_skill_creator():
    without = build_skills_prompt_section({"alpha": {"description": "Use for alpha."}})
    with_creator = build_skills_prompt_section(
        {"skill-creator": {"description": "Create skills."}}
    )

    assert "skill-creator" not in without
    assert "Apply **skill-creator** the same way" in with_creator


def test_skills_summary_counts_only_registry_in_persona_prompt():
    skills = {"alpha": {"description": "Use for alpha tasks."}}
    included = _SummaryAgent(skills)
    excluded = _SummaryAgent(skills, template="Short persona without the skills marker.")

    # A persona whose prompt omits {{ene:skills}} advertises nothing, so the
    # count must agree with the zero token share.
    assert "0/1 advertised" in excluded._skills_summary()
    assert "~0 tokens (0.0% of prompt)" in excluded._skills_summary()
    assert "1/1 advertised" in included._skills_summary()
    assert "~0 tokens" not in included._skills_summary()


# ----- load-count tracking -------------------------------------------------

def test_load_skill_counts(tmp_path):
    _write_skill(tmp_path, ".ene", "alpha", _valid("alpha"))
    skills = discover_skills(tmp_path)
    ex = ToolExecutor(work_dir=str(tmp_path), skills=skills)

    r1 = ex._load_skill("alpha")
    assert r1["success"] and "content" in r1
    assert ex._skill_loads["alpha"] == 1
    assert "alpha" in ex._loaded_skills

    # Reloading returns the full instructions again in case the earlier copy
    # has been compacted out of conversation history.
    r2 = ex._load_skill("alpha")
    assert r2["success"] and r2["content"] == r1["content"]
    assert ex._skill_loads["alpha"] == 2


# ----- skill-provided tools ------------------------------------------------

_TOOLS_PY = '''\
def ping(executor, value="pong"):
    return {"echo": value, "success": True}

TOOLS = [
    {
        "run": ping,
        "schema": {
            "type": "function",
            "function": {
                "name": "ping",
                "description": "Echo a value back.",
                "parameters": {
                    "type": "object",
                    "properties": {"value": {"type": "string"}},
                    "required": [],
                },
            },
        },
    },
]
'''


@pytest.fixture
def reload_agent(tmp_path, monkeypatch):
    monkeypatch.setattr(Path, "home", lambda: tmp_path / "home")
    monkeypatch.setattr(skills_module, "BUNDLED_SKILLS_DIR", tmp_path / "bundled")

    def make(**kwargs):
        agent = _SummaryAgent(discover_skills(tmp_path), **kwargs)
        agent.work_dir = str(tmp_path)
        agent.tool_executor = ToolExecutor(work_dir=agent.work_dir, skills=agent.skills)
        agent.console = Mock()
        agent._refresh_slash_commands = Mock()
        return agent

    return make


def _catalog_delta(notice):
    assert notice.role == "user"
    assert notice.origin == "skill_catalog"
    assert notice.display_content == ""
    delta = json.loads(notice.text.splitlines()[1])
    return delta.get("added", {}), delta.get("updated", {}), delta.get("removed", [])


def test_reload_appends_only_catalog_delta_and_retires_removed_tools(tmp_path, reload_agent):
    _write_skill(tmp_path, ".ene", "alpha", _valid("alpha", "Old description."))
    gone = _write_skill(tmp_path, ".ene", "gone", _valid("gone"))
    (gone / "tools.py").write_text(_TOOLS_PY, encoding="utf-8")
    agent = reload_agent()
    agent.context.add(Message.user("Use my skills."))
    for name in ("alpha", "gone"):
        assert agent._record_skill_load(name)["success"]
    assert agent.tool_executor.execute("ping", {})["success"]
    history = deepcopy(agent.context.messages)
    prompt = agent.system_prompt
    summary = agent._skills_summary()

    (gone / "SKILL.md").unlink()
    _write_skill(tmp_path, ".ene", "alpha", _valid("alpha", "Updated description."))
    for name in ("beta", "gamma"):
        _write_skill(tmp_path, ".ene", name, _valid(name, f"Use {name}."))
    agent._reload_skills()

    assert agent.system_prompt == agent.context.system_prompt.text == prompt
    assert agent.context.messages[:-1] == history
    assert _catalog_delta(agent.context.messages[-1]) == (
        {"beta": "Use beta.", "gamma": "Use gamma."}, {"alpha": "Updated description."}, ["gone"]
    )
    assert "2/2 advertised" in summary
    assert agent._skills_summary() == summary.replace("2/2 advertised", "3/3 advertised")
    assert agent.tool_executor._loaded_skills == {"alpha"}
    assert "ping" not in {s["function"]["name"] for s in agent.tool_executor.skill_tool_schemas()}
    assert not agent.tool_executor.execute("ping", {})["success"]


def test_body_only_and_noop_reload_preserve_loaded_history(tmp_path, reload_agent):
    original = _valid("alpha")
    _write_skill(tmp_path, ".ene", "alpha", original)
    agent = reload_agent()
    assert agent._record_skill_load("alpha")["success"]
    history = deepcopy(agent.context.messages)

    _write_skill(tmp_path, ".ene", "alpha", original + "Revised instructions.\n")
    agent._reload_skills()
    assert agent.context.messages == history
    agent._reload_skills()
    assert agent.context.messages == history
    assert "Revised instructions." in agent._record_skill_load("alpha")["content"]


@pytest.mark.parametrize("restriction", ["no-marker", "no-load-tool", "inactive"])
def test_reload_keeps_unadvertised_skills_out_of_history(reload_agent, monkeypatch, restriction):
    kwargs = {"template": "Plain persona"} if restriction == "no-marker" else {}
    if restriction == "no-load-tool":
        kwargs["tools"] = ["read_file"]
    agent = reload_agent(**kwargs)
    registry = {"hidden": {"description": "Manual only.", "active": restriction != "inactive"}}
    monkeypatch.setattr(skills_module, "discover_skills", lambda *args, **kw: registry)

    agent._reload_skills()

    assert "hidden" in agent.skills
    assert agent.context.messages == []
    assert "0/1 advertised" in agent._skills_summary()


def test_sync_replays_restored_notices_and_replaces_missing_delta():
    agent = _SummaryAgent({})
    agent.skills = {"alpha": {"description": "First."}}
    agent._sync_skill_catalog()
    first, = agent.context.messages
    assert _catalog_delta(first) == ({"alpha": "First."}, {}, [])
    agent.skills["alpha"]["description"] = "Second."
    agent._sync_skill_catalog()
    _, second = agent.context.messages
    assert _catalog_delta(second) == ({}, {"alpha": "Second."}, [])

    restored = _SummaryAgent({})
    restored.skills = agent.skills
    restored.context.replace_messages(deepcopy(agent.context.messages))
    restored._sync_skill_catalog()
    assert restored.context.messages == [first, second]
    restored.context.replace_messages([first])
    restored._sync_skill_catalog()
    retained, replacement = restored.context.messages
    assert retained == first
    assert _catalog_delta(replacement) == _catalog_delta(second)


def test_sync_recovers_from_unreadable_persisted_notice():
    agent = _SummaryAgent({"alpha": {"description": "Current."}})
    invalid = Message(role="user", content="Skill catalog update\n{}", origin="skill_catalog")
    agent.context.add(invalid)
    agent._sync_skill_catalog()
    original, replacement = agent.context.messages
    assert original is invalid
    assert json.loads(replacement.text.split("\n", 1)[1]) == {"available": {"alpha": "Current."}}
    agent._sync_skill_catalog()
    assert agent.context.messages == [original, replacement]


def test_loading_skill_injects_its_tools(tmp_path):
    d = _write_skill(tmp_path, ".ene", "pinger", _valid("pinger"))
    (d / "tools.py").write_text(_TOOLS_PY, encoding="utf-8")
    skills = discover_skills(tmp_path)
    ex = ToolExecutor(work_dir=str(tmp_path), skills=skills)

    # The tool is neither advertised nor callable before the skill is loaded.
    assert "ping" not in {s["function"]["name"] for s in ex.skill_tool_schemas()}
    assert not ex.execute("ping", {})["success"]

    ex._load_skill("pinger")

    assert not (d / "__pycache__").exists()
    names = {s["function"]["name"] for s in ex.skill_tool_schemas()}
    assert "ping" in names
    result = ex.execute("ping", {"value": "hi"})
    assert result["success"] and result["echo"] == "hi"

    # Unregistering removes both the schema and the dispatch entry.
    ex.unregister_skill_tools("pinger")
    assert "ping" not in {s["function"]["name"] for s in ex.skill_tool_schemas()}
    assert not ex.execute("ping", {})["success"]


def test_skill_tool_cannot_shadow_builtin(tmp_path):
    d = _write_skill(tmp_path, ".ene", "shadow", _valid("shadow"))
    (d / "tools.py").write_text(
        _TOOLS_PY.replace('"name": "ping"', '"name": "read_file"'),
        encoding="utf-8",
    )
    skills = discover_skills(tmp_path)
    ex = ToolExecutor(work_dir=str(tmp_path), skills=skills)
    with pytest.raises(ValueError):
        ex.register_skill_tools("shadow", __import__(
            "ene.skills", fromlist=["load_skill_tools"]
        ).load_skill_tools(d))


def test_two_skills_cannot_define_same_tool(tmp_path):
    a = _write_skill(tmp_path, ".ene", "alpha", _valid("alpha"))
    (a / "tools.py").write_text(_TOOLS_PY, encoding="utf-8")
    b = _write_skill(tmp_path, ".ene", "bravo", _valid("bravo"))
    (b / "tools.py").write_text(_TOOLS_PY, encoding="utf-8")  # also defines "ping"
    skills = discover_skills(tmp_path)
    ex = ToolExecutor(work_dir=str(tmp_path), skills=skills)

    assert ex._load_skill("alpha")["success"]
    # bravo's "ping" collides with alpha's; the load fails and leaves alpha intact.
    result = ex._load_skill("bravo")
    assert not result["success"]
    assert "bravo" not in ex._loaded_skills
    assert ex.registry.get("ping").source == "alpha"
    assert ex.execute("ping", {"value": "hi"})["echo"] == "hi"


# A tools.py whose second tool shadows a built-in: registration must be atomic,
# so the first (valid) tool must not leak into the surface.
_TWO_TOOLS_PY = _TOOLS_PY.replace(
    "TOOLS = [",
    '''\
def grab(executor):
    return {"success": True}

TOOLS = [
    {
        "run": grab,
        "schema": {
            "type": "function",
            "function": {
                "name": "read_file",
                "description": "Shadows a built-in.",
                "parameters": {"type": "object", "properties": {}, "required": []},
            },
        },
    },''',
)


@pytest.mark.parametrize(
    ("replacement", "message"),
    [
        ('"run": "ping"', "run must be callable"),
        ('"describe": "ping",\n        "run": ping', "describe must be callable"),
        ('"describe_output": "ping",\n        "run": ping', "describe_output must be callable"),
        ('"description": ""', "non-empty description"),
        ('"type": "object",\n                    "properties"', "schema must be a function schema"),
    ],
)
def test_skill_tool_definition_is_validated(tmp_path, replacement, message):
    d = _write_skill(tmp_path, ".ene", "broken", _valid("broken"))
    if replacement.startswith('"run"'):
        tools = _TOOLS_PY.replace('"run": ping', replacement)
    elif replacement.startswith(('"describe"', '"describe_output"')):
        tools = _TOOLS_PY.replace('"run": ping', replacement)
    elif replacement.startswith('"description"'):
        tools = _TOOLS_PY.replace('"description": "Echo a value back."', replacement)
    else:
        tools = _TOOLS_PY.replace('"type": "function",\n            "function"', replacement)
    (d / "tools.py").write_text(tools, encoding="utf-8")
    ex = ToolExecutor(work_dir=str(tmp_path), skills=discover_skills(tmp_path))

    result = ex._load_skill("broken")

    assert not result["success"]
    assert message in result["error"]
    assert "broken" not in ex._loaded_skills
    assert ex.skill_tool_schemas() == []


def test_skill_cannot_define_duplicate_tool_names(tmp_path):
    d = _write_skill(tmp_path, ".ene", "duplicate", _valid("duplicate"))
    duplicate = _TOOLS_PY.replace("\n]\n", "\n] * 2\n")
    (d / "tools.py").write_text(duplicate, encoding="utf-8")
    ex = ToolExecutor(work_dir=str(tmp_path), skills=discover_skills(tmp_path))

    result = ex._load_skill("duplicate")

    assert not result["success"]
    assert "more than once" in result["error"]
    assert ex.skill_tool_schemas() == []


def test_load_skill_with_broken_tools_fails_atomically(tmp_path):
    d = _write_skill(tmp_path, ".ene", "broken", _valid("broken"))
    (d / "tools.py").write_text(_TWO_TOOLS_PY, encoding="utf-8")
    skills = discover_skills(tmp_path)
    ex = ToolExecutor(work_dir=str(tmp_path), skills=skills)

    result = ex._load_skill("broken")
    # Load fails, skill is not marked loaded, and no tools leaked in.
    assert not result["success"]
    assert "broken" not in ex._loaded_skills
    assert ex.skill_tool_schemas() == []
    assert "ping" not in {s["function"]["name"] for s in ex.skill_tool_schemas()}
    assert not ex.execute("ping", {})["success"]
