"""Tests for declarative persona parsing, discovery, and rendering."""

from datetime import date
from pathlib import Path

import pytest

from ene import personas as personas_module
from ene.personas import PersonaContext, discover_personas, get_persona, read_persona


def _write_persona(
    root: Path,
    name: str,
    *,
    description: str = "Test persona",
    tools: str = "all",
    skills: str = "skills:\n  bundled: []\n  local: false\n",
    body: str = "You are a test persona.",
) -> Path:
    path = root / name
    path.mkdir(parents=True)
    (path / "PERSONA.md").write_text(
        f"---\nname: {name}\n"
        f"description: {description}\ntools: {tools}\n{skills}---\n{body}\n",
        encoding="utf-8",
    )
    return path


def test_bundled_personas_are_declarative():
    personas = discover_personas()

    assert set(personas) >= {"coder", "chat", "explorer", "reviewer", "orchestrator"}
    assert personas["coder"].path.endswith("PERSONA.md")
    assert personas["coder"].tools is None
    assert personas["coder"].bundled_skills is None
    assert personas["coder"].local_skills is True
    assert personas["chat"].tools == frozenset({"web_search", "web_fetch"})
    assert personas["chat"].bundled_skills == frozenset()
    assert personas["chat"].local_skills is False
    assert personas["explorer"].tools == frozenset(
        {"read_file", "read_image", "ls", "glob_files", "grep_files", "load_skill"}
    )
    assert personas["explorer"].bundled_skills == frozenset({"code-review"})
    assert personas["explorer"].local_skills is False
    assert personas["reviewer"].bundled_skills == frozenset({"pdf-reading"})
    assert personas["reviewer"].local_skills is False
    assert personas["orchestrator"].tools == frozenset(
        {
            "read_file",
            "subagent",
            "stop_subagent",
            "load_skill",
            "update_plan",
            "ask_user",
        }
    )
    assert personas["orchestrator"].bundled_skills == frozenset({"code-review"})
    assert personas["orchestrator"].local_skills is False
    assert "{{ene:autonomous-mode}}" not in personas["orchestrator"].template


def test_orchestrator_distinguishes_review_only_from_review_and_fix(tmp_path):
    prompt = discover_personas(tmp_path)["orchestrator"].template.lower()

    exit_rule = next(line for line in prompt.splitlines() if "review-only" in line and "changes_requested" in line)
    assert "report the review and stop" in exit_rule
    assert "never launch an implementor" in exit_rule
    assert "review-and-fix" in prompt
    assert "independent review" in prompt


def test_get_persona_accepts_unique_prefix_and_prefers_exact_name():
    personas = discover_personas()

    assert get_persona("o", personas=personas).name == "orchestrator"
    assert get_persona("coder", personas=personas).name == "coder"


def test_get_persona_rejects_ambiguous_or_unknown_prefix():
    personas = discover_personas()

    with pytest.raises(ValueError, match="Ambiguous persona prefix 'c'.*chat, coder"):
        get_persona("c", personas=personas)
    with pytest.raises(ValueError, match="Unknown persona 'missing'"):
        get_persona("missing", personas=personas)
    with pytest.raises(ValueError, match="Unknown persona ''"):
        get_persona("", personas=personas)
    with pytest.raises(ValueError, match="Unknown persona 'o'"):
        get_persona("o", personas=personas, allow_prefix=False)


def test_read_persona_validates_skill_policy(tmp_path):
    path = _write_persona(
        tmp_path,
        "bad",
        skills="skills:\n  bundled: [not-bundled]\n  local: false\n",
    )
    with pytest.raises(ValueError, match="unknown bundled skill"):
        read_persona(path)

    (path / "PERSONA.md").write_text(
        "---\nname: bad\ndescription: Bad\ntools: all\n"
        "skills:\n  bundled: []\n  local: nope\n---\nPrompt.\n",
        encoding="utf-8",
    )
    with pytest.raises(ValueError, match="skills.local.*boolean"):
        read_persona(path)


def test_render_all_bundled_skills(tmp_path):
    path = _write_persona(
        tmp_path,
        "custom",
        tools="[load_skill]",
        skills="skills:\n  bundled: all\n  local: false\n",
        body="{{ene:skills}}",
    )
    skills = {
        "pdf-reading": {"description": "Read PDFs", "source": "bundled"},
        "monitor": {"description": "Monitor jobs", "source": "bundled"},
        "project-helper": {"description": "Project helper", "source": "project"},
    }

    persona = read_persona(path)
    prompt = persona.build(PersonaContext(skills=skills))

    assert persona.bundled_skills is None
    assert "**pdf-reading**" in prompt
    assert "**monitor**" in prompt
    assert "project-helper" not in prompt


def test_render_filters_bundled_and_local_skills(tmp_path):
    path = _write_persona(
        tmp_path,
        "custom",
        tools="[load_skill]",
        skills="skills:\n  bundled: [pdf-reading]\n  local: false\n",
        body="{{ene:skills}}",
    )
    skills = {
        "pdf-reading": {"description": "Read PDFs", "source": "bundled"},
        "monitor": {"description": "Monitor jobs", "source": "bundled"},
        "project-helper": {"description": "Project helper", "source": "project"},
        "personal-helper": {"description": "Personal helper", "source": "personal"},
    }

    prompt = read_persona(path).build(PersonaContext(skills=skills))

    assert "**pdf-reading**" in prompt
    assert "monitor" not in prompt
    assert "project-helper" not in prompt
    assert "personal-helper" not in prompt


def test_read_persona_requires_skill_policy(tmp_path):
    path = _write_persona(tmp_path, "custom")
    persona_md = path / "PERSONA.md"
    persona_md.write_text(
        persona_md.read_text(encoding="utf-8").replace(
            "skills:\n  bundled: []\n  local: false\n", ""
        ),
        encoding="utf-8",
    )

    with pytest.raises(ValueError, match="'skills' is required"):
        read_persona(path)


def test_read_persona_validates_markers(tmp_path):
    path = _write_persona(tmp_path, "bad", body="Before {{ene:current-context}} after")

    with pytest.raises(ValueError, match="must occupy its own line"):
        read_persona(path)

    (path / "PERSONA.md").write_text(
        "---\nname: bad\ndescription: Bad\ntools: []\n"
        "skills:\n  bundled: []\n  local: false\n---\n"
        "{{ene:unknown}}\n",
        encoding="utf-8",
    )
    with pytest.raises(ValueError, match="unknown marker"):
        read_persona(path)


def test_delegation_disabled_appends_delegation_limit(tmp_path):
    path = _write_persona(tmp_path / "personas", "custom")
    persona = read_persona(path)

    parent_prompt = persona.build(PersonaContext(allow_delegation=True))
    child_prompt = persona.build(PersonaContext(exec_mode=True, allow_delegation=False))

    assert "Delegation Limit" not in parent_prompt
    assert "Do not call `subagent`" in child_prompt
    assert "Delegation depth is limited to one" in child_prompt


def test_retired_subagent_skill_does_not_invalidate_persona(tmp_path):
    path = _write_persona(
        tmp_path,
        "legacy",
        skills="skills:\n  bundled: [subagent, code-review]\n  local: false\n",
    )

    persona = read_persona(path)

    assert persona.bundled_skills == frozenset({"code-review"})


def test_empty_markers_leave_no_blank_gap(tmp_path):
    work = tmp_path / "work"
    work.mkdir()
    path = _write_persona(
        tmp_path / "personas",
        "custom",
        tools="[]",
        body=(
            "Intro.\n\n{{ene:autonomous-mode}}\n\n## Rules\n- one\n\n"
            "{{ene:skills}}\n\n{{ene:project-instructions}}"
        ),
    )

    prompt = read_persona(path).build(PersonaContext(work_dir=str(work)))

    assert prompt == "Intro.\n\n## Rules\n- one"


def test_bundled_coder_renders_without_blank_gaps(tmp_path):
    coder = discover_personas(tmp_path)["coder"]

    for exec_mode in (False, True):
        prompt = coder.build(PersonaContext(exec_mode=exec_mode, work_dir=str(tmp_path)))
        assert "\n\n\n" not in prompt


def test_context_includes_session_start_date(monkeypatch):
    class _FixedDate:
        @staticmethod
        def today():
            return date(2026, 1, 2)

    monkeypatch.setattr(personas_module, "date", _FixedDate)

    section = personas_module._build_context_section(None)

    assert "Captured at session start" in section
    assert "- Date: 2026-01-02" in section


def test_render_expands_markers_once(tmp_path):
    work = tmp_path / "work"
    work.mkdir()
    (work / "AGENTS.md").write_text("Keep this literal: {{ene:skills}}", encoding="utf-8")
    path = _write_persona(
        tmp_path / "personas",
        "custom",
        tools="[]",
        body="{{ene:skills}}\n{{ene:project-instructions}}\n{{ene:current-context}}",
    )

    prompt = read_persona(path).build(PersonaContext(work_dir=str(work), skills={"x": {}}))

    assert "Keep this literal: {{ene:skills}}" in prompt
    assert "## Current Context" in prompt
    assert "## Skills" not in prompt


def test_context_names_powershell_on_windows(monkeypatch):
    monkeypatch.setattr(personas_module.platform, "system", lambda: "Windows")
    section = personas_module._build_context_section(None)
    assert "PowerShell" in section
    assert "&&" in section and "tail" in section
    monkeypatch.setattr(personas_module.platform, "system", lambda: "Linux")
    assert "PowerShell" not in personas_module._build_context_section(None)


def test_git_context_uses_no_optional_locks_and_leaves_index_untouched(tmp_path):
    import os
    import shutil
    import subprocess

    if shutil.which("git") is None:
        pytest.skip("git is not installed")

    def git(*args):
        subprocess.run(
            ["git", "-c", "user.name=t", "-c", "user.email=t@t", *args],
            cwd=tmp_path, check=True, capture_output=True,
        )

    git("init", "-q", "-b", "trunk")
    tracked = tmp_path / "a.txt"
    tracked.write_text("hello\n", encoding="utf-8")
    git("add", "a.txt")
    git("commit", "-qm", "init")

    # Make the index stat cache stale; `git status` without --no-optional-locks
    # would acquire `.git/index.lock` and rewrite `.git/index`.
    stat = tracked.stat()
    os.utime(tracked, (stat.st_atime + 60, stat.st_mtime + 60))
    index_path = tmp_path / ".git" / "index"
    before = (index_path.stat().st_ino, index_path.stat().st_mtime_ns, index_path.read_bytes())

    info = personas_module._get_git_context(str(tmp_path))

    after = (index_path.stat().st_ino, index_path.stat().st_mtime_ns, index_path.read_bytes())
    assert "- Git Branch: trunk" in info
    assert "- Git Status: clean" in info
    assert after == before
    assert not (tmp_path / ".git" / "index.lock").exists()


def test_local_project_instructions_can_import_root(tmp_path):
    work = tmp_path / "work"
    (work / ".ene").mkdir(parents=True)
    (work / "AGENTS.md").write_text("Root instructions.", encoding="utf-8")
    (work / ".ene" / "AGENTS.md").write_text(
        "@AGENTS.md\n\nLocal instructions.", encoding="utf-8"
    )
    path = _write_persona(
        tmp_path / "personas",
        "custom",
        body="{{ene:project-instructions}}",
    )

    prompt = read_persona(path).build(PersonaContext(work_dir=str(work)))

    assert prompt == "## Project Instructions\nRoot instructions.\n\nLocal instructions."


def test_local_project_instructions_replace_root(tmp_path):
    work = tmp_path / "work"
    (work / ".ene").mkdir(parents=True)
    (work / "AGENTS.md").write_text("Root instructions.", encoding="utf-8")
    (work / ".ene" / "AGENTS.md").write_text("Local only.", encoding="utf-8")
    path = _write_persona(
        tmp_path / "personas",
        "custom",
        body="{{ene:project-instructions}}",
    )

    prompt = read_persona(path).build(PersonaContext(work_dir=str(work)))

    assert prompt == "## Project Instructions\nLocal only."


def test_bundled_name_cannot_be_shadowed(tmp_path, monkeypatch):
    bundled = tmp_path / "bundled"
    project = tmp_path / "project"
    _write_persona(bundled, "coder", description="Bundled")
    _write_persona(project / ".ene" / "personas", "coder", description="Project")
    monkeypatch.setattr(personas_module, "BUNDLED_PERSONAS_DIR", bundled)

    issues = {}
    personas = discover_personas(project, issues=issues)

    assert personas["coder"].description == "Bundled"
    assert issues["shadowed"][0]["name"] == "coder"


def test_project_persona_shadows_personal(tmp_path, monkeypatch):
    project = tmp_path / "project"
    home = tmp_path / "home"
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("USERPROFILE", str(home))
    monkeypatch.setattr(personas_module, "BUNDLED_PERSONAS_DIR", tmp_path / "none")
    _write_persona(project / ".ene" / "personas", "custom", description="Project")
    _write_persona(home / ".ene" / "personas", "custom", description="Personal")

    issues = {}
    personas = discover_personas(project, issues=issues)

    assert personas["custom"].description == "Project"
    assert len(issues["shadowed"]) == 1
