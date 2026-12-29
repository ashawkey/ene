"""Skill discovery and interactive skill commands."""

import json
import uuid
from pathlib import Path

from ene.messages import ORIGIN_SKILL_CATALOG, Message, ToolCall
from ene.personas import advertised_skills
from ene.skills import build_skills_prompt_section
from ene.tools import format_tool_result


def _apply_catalog_notice(known: dict | None, message: Message) -> dict | None:
    """Replay a stored notice, or require a complete listing if unreadable."""
    try:
        delta = json.loads(message.text.partition("\n")[2])
    except ValueError:
        return None

    def catalog(value):
        return isinstance(value, dict) and all(isinstance(v, str) for v in value.values())

    if not isinstance(delta, dict):
        return None
    if "available" in delta:
        return delta["available"] if catalog(delta["available"]) else None
    removed = delta.get("removed")
    if (known is None or not catalog(delta.get("added")) or not catalog(delta.get("updated"))
            or not isinstance(removed, list) or not all(isinstance(k, str) for k in removed)):
        return None
    known.update(delta["added"])
    known.update(delta["updated"])
    for name in removed:
        known.pop(name, None)
    return known


class SkillCommandsMixin:
    def _cmd_skills(self, raw: str = "/skills"):
        """List, reload, or manually load skills.

        Usage: ``/skills`` (list) | ``/skills reload`` | ``/skills <name>`` (load).
        """
        parts = raw.split()
        arg = parts[1] if len(parts) > 1 else ""

        if not arg:
            self._list_skills()
            return
        if arg.lower() == "reload":
            self._reload_skills()
            return
        # Any other argument is treated as a skill name to load.
        self._load_skill_into_context(arg)

    def _report_skill_issues(self, issues: dict):
        """Warn about shadowed and malformed skills surfaced by discover_skills.

        Non-fatal: discovery already dropped these entries. Shown once at init
        and on every ``/skills reload`` so users notice name collisions or
        broken SKILL.md files instead of them vanishing silently.
        """
        for err in issues.get("errors", []):
            self.console.warn(
                f"skill '{err['name']}' ignored ({err['reason']}): {err['path']}"
            )
        shadowed = issues.get("shadowed", [])
        if shadowed:
            names = sorted({sh["name"] for sh in shadowed})
            preview = ", ".join(names[:5])
            if len(names) > 5:
                preview += f", … (+{len(names) - 5} more)"
            self.console.warn(
                f"{len(shadowed)} lower-precedence duplicate skill(s) ignored: {preview}"
            )

    def _advertised_catalog(self) -> dict[str, str]:
        skills = advertised_skills(self.persona, self.skills, exec_mode=self.exec_mode)
        return {name: info.get("description", "") for name, info in skills.items()}

    def _sync_skill_catalog(self) -> None:
        """Append only the delta still missing from this particular history."""
        known = self._prompt_skills.copy() if self._prompt_skills is not None else None
        for message in self.context.messages:
            if message.origin == ORIGIN_SKILL_CATALOG:
                known = _apply_catalog_notice(known, message)
        current = self._advertised_catalog()
        if known == current:
            return
        if known is None:
            # An older prompt has no structured baseline. Don't guess at its
            # Markdown; send a complete replacement listing once per history.
            delta = {"available": current}
            header = "Complete skill catalog (replaces all earlier listings; use load_skill for matching skills)."
        else:
            delta = {
                "added": {k: current[k] for k in sorted(current.keys() - known.keys())},
                "updated": {
                    k: current[k] for k in sorted(known.keys() & current.keys())
                    if known[k] != current[k]
                },
                "removed": sorted(known.keys() - current.keys()),
            }
            header = "Skill catalog update (supersedes earlier listings; use load_skill for matching skills)."
        if "skill-creator" in current and (known is None or "skill-creator" not in known):
            header += " Apply skill-creator before creating or modifying any skill."
        self.context.add(Message(
            role="user", origin=ORIGIN_SKILL_CATALOG, display_content="",
            content=header + "\n" + json.dumps(delta, ensure_ascii=False),
        ))

    def _skills_summary(self) -> str:
        """Current advertised count; token share of the frozen system prompt."""
        advertised = self._advertised_catalog()
        count = f"{len(advertised)}/{len(self.skills)} advertised"
        if self._prompt_skills is None:
            return f"{count} · prompt share unknown (legacy session)"
        skills_section = build_skills_prompt_section({
            name: {"description": desc} for name, desc in self._prompt_skills.items()
        })
        total_tokens = self.token_estimator.chars_to_tokens(len(self.system_prompt))
        skill_tokens = self.token_estimator.chars_to_tokens(len(skills_section))
        percent = 100 * skill_tokens / total_tokens if total_tokens else 0
        return f"{count} · ~{skill_tokens:,} tokens ({percent:.1f}% of prompt)"

    def _report_skills_summary(self):
        """Report discovered skill count and prompt share."""
        self.console.system(self._skills_summary())

    def _list_skills(self):
        """List bundled, project, and personal ene skills."""
        if not self.skills:
            from ene.skills import SKILL_DIRS
            base = Path(self.tool_executor._work_dir) if self.tool_executor._work_dir else Path.cwd()
            skills_dir = base / SKILL_DIRS[0] / "skills"
            searched = f"{SKILL_DIRS[0]}/skills/"
            self.console.print(
                f"[bold blue]No skills available.[/bold blue]\n"
                f"\n"
                f"  Skills are folders each containing a [cyan]SKILL.md[/cyan] file, searched in: [cyan]{searched}[/cyan]\n"
                f"  (under both the project dir and your home dir)\n"
                f"\n"
                f"  [bold]Example:[/bold]\n"
                f"    [cyan]{skills_dir / 'git-workflow' / 'SKILL.md'}[/cyan]\n"
                f"\n"
                f"  Each SKILL.md starts with YAML frontmatter (name + description required),\n"
                f"  followed by markdown instructions:\n"
                f"    [dim]---\\nname: git-workflow\\ndescription: ... when to use it ...\\n---\\n<instructions>[/dim]\n"
                f"  When a skill is relevant, the model can invoke [cyan]load_skill[/cyan], or you can load\n"
                f"  one manually with [cyan]/skills <name>[/cyan]."
            )
            return

        self.console.print(f"[bold blue]Available skills ({len(self.skills)}):[/bold blue]\n")
        from ene.skills import validate_skill
        for name, info in sorted(self.skills.items()):
            desc = info.get("description", "")
            path = info.get("path", "")
            loaded = " [green](loaded)[/green]" if name in self.tool_executor._loaded_skills else ""
            inactive = " [dim](manual only)[/dim]" if not info.get("active", True) else ""
            loads = self.tool_executor._skill_loads.get(name, 0)
            uses = f" [dim]· loaded {loads}×[/dim]" if loads else ""
            self.console.print(f"  [cyan]{name}[/cyan]{loaded}{inactive}{uses}")
            self.console.print(f"    {desc}")
            self.console.print(f"    [dim]{path}[/dim]")
            for warning in validate_skill(name, info.get("frontmatter", {})):
                self.console.print(f"    [yellow]! {warning}[/yellow]")
            self.console.print()
        self.console.print(
            "[dim]/skills <name> to load one manually · /skills reload to re-scan[/dim]"
        )

    def _reload_skills(self):
        """Re-discover skills from disk and append model-visible catalog changes.

        Picks up skills created or edited during the session (e.g. via
        skill-creator). Already-loaded skill bodies remain in the conversation;
        their loaded state is preserved when the skill still exists.
        """
        from ene.skills import discover_skills

        before = set(self.skills)
        issues: dict = {}
        self.skills = discover_skills(self.work_dir, issues=issues)
        self.tool_executor._skills = self.skills
        # Drop loaded-state and any contributed tools for skills that no longer exist.
        removed_skills = self.tool_executor._loaded_skills - set(self.skills)
        for gone in removed_skills:
            self.tool_executor.unregister_skill_tools(gone)
        self.tool_executor._loaded_skills &= set(self.skills)
        self._report_skill_issues(issues)

        self._sync_skill_catalog()
        self._refresh_slash_commands()
        self._report_skills_summary()

        after = set(self.skills)
        added = sorted(after - before)
        removed = sorted(before - after)
        summary = f"Reloaded skills ({len(self.skills)} available)."
        if added:
            summary += f" Added: {', '.join(added)}."
        if removed:
            summary += f" Removed: {', '.join(removed)}."
        self.console.system(summary)

    def _record_skill_load(self, name: str) -> dict | None:
        """Load *name* and record the same assistant/tool pair as ``load_skill``."""
        result = self.tool_executor._load_skill(name)
        if not result.get("success"):
            self.console.warn(result.get("error", f"Could not load skill '{name}'."))
            return None

        call_id = f"call_ene_skill_{uuid.uuid4().hex}"
        self.context.add(Message.assistant(
            tool_calls=[ToolCall(
                id=call_id,
                name="load_skill",
                arguments=json.dumps({"name": name}),
            )],
        ))
        self.context.add(Message.tool(
            call_id, format_tool_result(result)
        ))
        return result

    def _load_skill_into_context(self, name: str):
        """Manually load a skill without starting a model turn."""
        if self._record_skill_load(name) is None:
            return

        # Any tools the skill contributes are advertised automatically on the
        # next turn via the `tools` property.
        self.console.system(
            f"Loaded skill '{name}' into context. It will guide the next response."
        )

