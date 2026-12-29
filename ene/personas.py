"""Declarative persona parsing, discovery, and prompt rendering."""

from __future__ import annotations

import hashlib
import platform
import re
import subprocess
from dataclasses import dataclass
from datetime import date
from pathlib import Path

from ene.utils.frontmatter import split_frontmatter
from ene.utils.process import windows_hidden_process_kwargs
from ene.skills import BUNDLED_SKILLS_DIR, build_skills_prompt_section
from ene.tools.registry import BUILTIN_TOOL_NAMES

DEFAULT_PERSONA = "coder"
BUNDLED_PERSONAS_DIR = Path(__file__).parent / "bundled_personas"
_PERSONA_FILE = "PERSONA.md"
_NAME_RE = re.compile(r"^[a-z0-9]+(?:-[a-z0-9]+)*$")
_RESERVED_NAMES = frozenset({"reload"})
_MARKER_RE = re.compile(r"\{\{ene:([^{}]+)\}\}")
_MARKERS = frozenset({
    "autonomous-mode",
    "skills",
    "project-instructions",
    "current-context",
})

_AUTONOMOUS_MODE = """## Autonomous Mode
You are running autonomously with no user available to respond.
- Do not ask questions or request confirmation.
- Infer intent from the task and available context; choose the safest reasonable interpretation.
- If blocked, report the blocker instead of using a risky workaround.
- The run stays open while a managed process can still notify you;
  stop processes you no longer need before giving your final answer.
- Your last reply is the run's result: when the final notification arrives, restate
  the complete answer rather than only reacting to it.
- Complete and verify the task, then return a concise summary."""

_DELEGATION_LIMIT = """## Delegation Limit
Do not call `subagent`, invoke `run_agent`, or otherwise launch another
agent. Delegation depth is limited to one."""
# Bundled skills replaced by built-in tools; older personas may still list them.
_RETIRED_BUNDLED_SKILLS = frozenset({"subagent"})

@dataclass(frozen=True)
class PersonaContext:
    """Runtime information available to persona markers."""

    exec_mode: bool = False
    work_dir: str | None = None
    skills: dict | None = None
    allow_delegation: bool = True


@dataclass(frozen=True)
class PersonaInfo:
    name: str
    description: str
    tools: frozenset[str] | None
    bundled_skills: frozenset[str] | None
    local_skills: bool
    template: str
    path: str
    source: str
    digest: str

    def build(self, ctx: PersonaContext) -> str:
        return render_persona(self, ctx)


def valid_persona_name(name: str) -> bool:
    return (
        len(name) <= 64
        and _NAME_RE.fullmatch(name) is not None
        and name not in _RESERVED_NAMES
    )


def read_persona(persona_dir: str | Path, source: str = "local") -> PersonaInfo:
    """Parse and validate one directory containing ``PERSONA.md``."""
    item = Path(persona_dir)
    persona_md = item / _PERSONA_FILE
    raw = persona_md.read_text(encoding="utf-8")
    frontmatter, body = split_frontmatter(raw)
    if frontmatter is None:
        raise ValueError("invalid or missing YAML frontmatter")

    name = frontmatter.get("name")
    if not isinstance(name, str) or not valid_persona_name(name):
        raise ValueError("'name' must be 1-64 lowercase alphanumeric/hyphen chars and not 'reload'")
    if name != item.name:
        raise ValueError(f"name '{name}' does not match directory '{item.name}'")

    description = frontmatter.get("description")
    if not isinstance(description, str) or not description.strip():
        raise ValueError("'description' must be a non-empty string")
    if len(description) > 1024:
        raise ValueError("description exceeds 1024 characters")

    tools_value = frontmatter.get("tools")
    if tools_value == "all":
        tools = None
    elif isinstance(tools_value, list) and all(isinstance(tool, str) for tool in tools_value):
        unknown = set(tools_value) - set(BUILTIN_TOOL_NAMES)
        if unknown:
            raise ValueError(
                f"unknown tool(s): {sorted(unknown)}; valid tools: {sorted(BUILTIN_TOOL_NAMES)}"
            )
        tools = frozenset(tools_value)
    else:
        raise ValueError("'tools' must be 'all' or a list of built-in tool names")

    skills_value = frontmatter.get("skills")
    if isinstance(skills_value, dict):
        unknown_fields = set(skills_value) - {"bundled", "local"}
        if unknown_fields:
            raise ValueError(f"unknown 'skills' field(s): {sorted(unknown_fields)}")
        if set(skills_value) != {"bundled", "local"}:
            raise ValueError("'skills' must contain 'bundled' and 'local'")

        bundled_value = skills_value["bundled"]
        if bundled_value == "all":
            bundled_skills = None
        elif isinstance(bundled_value, list) and all(
            isinstance(skill, str) for skill in bundled_value
        ):
            try:
                known_bundled = {
                    item.name
                    for item in BUNDLED_SKILLS_DIR.iterdir()
                    if item.is_dir() and (item / "SKILL.md").is_file()
                }
            except OSError as exc:
                raise ValueError(f"cannot inspect bundled skills: {exc}") from exc
            bundled_value = [
                skill for skill in bundled_value if skill not in _RETIRED_BUNDLED_SKILLS
            ]
            unknown = set(bundled_value) - known_bundled
            if unknown:
                raise ValueError(
                    f"unknown bundled skill(s): {sorted(unknown)}; "
                    f"valid bundled skills: {sorted(known_bundled)}"
                )
            bundled_skills = frozenset(bundled_value)
        else:
            raise ValueError("'skills.bundled' must be 'all' or a list of bundled skill names")

        local_skills = skills_value["local"]
        if not isinstance(local_skills, bool):
            raise ValueError("'skills.local' must be a boolean")
    else:
        raise ValueError("'skills' is required and must be a mapping with 'bundled' and 'local'")

    template = body.strip()
    if not template:
        raise ValueError("persona prompt body is empty")

    seen: set[str] = set()
    for line in template.splitlines():
        matches = list(_MARKER_RE.finditer(line))
        if not matches:
            continue
        match = matches[0]
        marker = match.group(1)
        if marker not in _MARKERS:
            raise ValueError(f"unknown marker '{{{{ene:{marker}}}}}'")
        if len(matches) != 1 or line.strip() != match.group(0):
            raise ValueError(f"marker '{{{{ene:{marker}}}}}' must occupy its own line")
        if marker in seen:
            raise ValueError(f"duplicate marker '{{{{ene:{marker}}}}}'")
        seen.add(marker)

    return PersonaInfo(
        name=name,
        description=description.strip(),
        tools=tools,
        bundled_skills=bundled_skills,
        local_skills=local_skills,
        template=template,
        path=str(persona_md),
        source=source,
        digest=hashlib.sha256(raw.encode("utf-8")).hexdigest(),
    )


def discover_personas(
    work_dir: str | Path | None = None,
    issues: dict | None = None,
) -> dict[str, PersonaInfo]:
    """Discover bundled, project, and personal personas in precedence order."""
    base = Path(work_dir) if work_dir else Path.cwd()
    home = Path.home()
    locations = [
        (BUNDLED_PERSONAS_DIR, "bundled"),
        (base / ".ene" / "personas", "project"),
    ]
    if base.resolve() != home.resolve():
        locations.append((home / ".ene" / "personas", "personal"))

    personas: dict[str, PersonaInfo] = {}
    shadowed: list[dict] = []
    errors: list[dict] = []
    for root, source in locations:
        if not root.is_dir():
            continue
        for item in sorted(root.iterdir()):
            if not item.is_dir() or not (item / _PERSONA_FILE).is_file():
                continue
            if item.name in personas:
                shadowed.append({
                    "name": item.name,
                    "path": str(item / _PERSONA_FILE),
                    "shadowed_by": personas[item.name].path,
                })
                continue
            try:
                personas[item.name] = read_persona(item, source=source)
            except (OSError, UnicodeDecodeError, ValueError) as exc:
                errors.append({
                    "name": item.name,
                    "path": str(item / _PERSONA_FILE),
                    "reason": str(exc),
                })

    if issues is not None:
        issues["shadowed"] = shadowed
        issues["errors"] = errors
    return personas


def list_personas(work_dir: str | Path | None = None) -> dict[str, PersonaInfo]:
    return discover_personas(work_dir)


def get_persona(
    name: str,
    work_dir: str | Path | None = None,
    personas: dict[str, PersonaInfo] | None = None,
    *,
    allow_prefix: bool = True,
) -> PersonaInfo:
    available = personas if personas is not None else discover_personas(work_dir)
    if name in available:
        return available[name]
    if not allow_prefix:
        raise ValueError(f"Unknown persona '{name}'. Available: {', '.join(available)}")

    matches = sorted(candidate for candidate in available if name and candidate.startswith(name))
    if len(matches) == 1:
        return available[matches[0]]
    if matches:
        raise ValueError(f"Ambiguous persona prefix '{name}'. Matches: {', '.join(matches)}")
    raise ValueError(f"Unknown persona '{name}'. Available: {', '.join(available)}")


def render_persona(persona: PersonaInfo, ctx: PersonaContext) -> str:
    """Expand a persona's recognized markers exactly once."""
    expansions = {
        "autonomous-mode": _AUTONOMOUS_MODE if ctx.exec_mode else "",
        "skills": build_skills_prompt_section(
            advertised_skills(persona, ctx.skills or {}, exec_mode=ctx.exec_mode)
        ),
        "project-instructions": _build_project_section(ctx.work_dir),
        "current-context": _build_context_section(ctx.work_dir),
    }
    rendered: list[str] = []
    for line in persona.template.splitlines():
        match = _MARKER_RE.fullmatch(line.strip())
        if not match:
            rendered.append(line)
        elif expansion := expansions[match.group(1)]:
            rendered.append(expansion)
        elif rendered and not rendered[-1].strip():
            # An empty section also drops its separator, leaving no blank gap.
            rendered.pop()
    if not ctx.allow_delegation:
        rendered.extend(("", _DELEGATION_LIMIT))
    return "\n".join(rendered).strip()


def advertised_skills(
    persona: PersonaInfo, skills: dict[str, dict], *, exec_mode: bool = False
) -> dict[str, dict]:
    """The catalog visible to the model, both at startup and on reload."""
    if not _allows(persona, "load_skill") or not any(
        line.strip() == "{{ene:skills}}" for line in persona.template.splitlines()
    ):
        return {}
    selected = filter_persona_skills(persona, skills, exec_mode=exec_mode)
    return {name: info for name, info in selected.items() if info.get("active", True)}


def filter_persona_skills(
    persona: PersonaInfo, skills: dict[str, dict], *, exec_mode: bool = False
) -> dict[str, dict]:
    """Return skills this persona advertises through ``{{ene:skills}}``.

    Omitted skills remain discoverable for explicit ``/skills <name>`` loads;
    this policy only controls progressive-disclosure metadata in the prompt.
    """
    del exec_mode
    selected = {}
    for name, info in skills.items():
        if info.get("source") == "bundled":
            if persona.bundled_skills is None or name in persona.bundled_skills:
                selected[name] = info
        elif persona.local_skills:
            selected[name] = info
    return selected


def _allows(persona: PersonaInfo, tool: str) -> bool:
    return persona.tools is None or tool in persona.tools


def _build_project_section(work_dir: str | None) -> str:
    base = Path(work_dir) if work_dir else Path.cwd()
    root_file = base / "AGENTS.md"
    local_file = base / ".ene" / "AGENTS.md"
    if local_file.is_file():
        content = _read_instructions(local_file)
        if "@AGENTS.md" in content.splitlines():
            root_content = _read_instructions(root_file)
            content = "\n".join(
                root_content if line == "@AGENTS.md" else line
                for line in content.splitlines()
            ).strip()
    else:
        content = _read_instructions(root_file)
    return f"## Project Instructions\n{content}" if content else ""


def _read_instructions(path: Path) -> str:
    try:
        return path.read_text(encoding="utf-8").strip()
    except (OSError, UnicodeDecodeError):
        return ""


def _build_context_section(work_dir: str | None) -> str:
    cwd = work_dir or str(Path.cwd())
    git_info = _get_git_context(cwd)
    os_line = f"- Operating System: {platform.system()} {platform.release()}"
    if platform.system() == "Windows":
        os_line += (
            "\n- Shell: Windows PowerShell (not bash: '&&', '||', 'tail', 'grep', "
            "'ls -l' are unavailable; chain with ';' and use PowerShell cmdlets)"
        )
    return (
        "## Current Context\n"
        "Captured at session start and may be out of date.\n"
        f"- Working Directory: {cwd}\n{os_line}\n"
        f"- Date: {date.today().isoformat()}{git_info}"
    )


def _get_git_context(cwd: str) -> str:
    try:
        result = subprocess.run(
            ["git", "rev-parse", "--is-inside-work-tree"],
            capture_output=True,
            text=True,
            cwd=cwd,
            timeout=5,
            **windows_hidden_process_kwargs(),
        )
        if result.returncode != 0:
            return ""
    except (FileNotFoundError, subprocess.TimeoutExpired):
        return ""

    branch = _git_cmd(["git", "rev-parse", "--abbrev-ref", "HEAD"], cwd)
    lines = [f"- Git Branch: {branch}"] if branch else []
    status = _git_cmd(["git", "--no-optional-locks", "status", "--porcelain"], cwd)
    lines.append(f"- Git Status: {'dirty' if status else 'clean'}")
    return "\n" + "\n".join(lines)


def _git_cmd(args: list[str], cwd: str) -> str | None:
    try:
        result = subprocess.run(
            args, capture_output=True, text=True, cwd=cwd, timeout=5,
            **windows_hidden_process_kwargs(),
        )
    except (FileNotFoundError, subprocess.TimeoutExpired):
        return None
    return result.stdout.strip() if result.returncode == 0 else None
