"""Tool dispatcher assembled from focused tool mixins, backed by the registry.

The :class:`~ene.tools.registry.ToolRegistry` is the single source of
truth for every tool (built-in and skill-provided): its schema, dispatch
handler, and advertising gates. The executor holds one
registry and dispatches through it, so there is no separate built-in/skill
branch to keep in sync.
"""

from collections.abc import Callable
from pathlib import Path
from typing import Any

from ene.utils.io import CancellationToken
from ene.ui import AgentConsole

from .commands import CommandToolsMixin
from .files import FileToolsMixin
from .formatting import log_tool_call
from .interaction import InteractionToolsMixin
from .process_manager import ProcessManagerMixin
from .registry import GATE_DELEGATION, GATE_INTERACTIVE, GATE_PEERS, ToolRegistry
from .search import SearchToolsMixin
from .session import SessionToolsMixin
from .web import WebToolsMixin


class ToolExecutor(
    FileToolsMixin,
    CommandToolsMixin,
    ProcessManagerMixin,
    SearchToolsMixin,
    WebToolsMixin,
    SessionToolsMixin,
    InteractionToolsMixin,
):
    """Execute tool calls (built-in or skill-provided) and return results."""

    def __init__(
        self,
        console: AgentConsole | None = None,
        work_dir: str | None = None,
        change_tracker=None,
        get_round_id=None,
        skills: dict | None = None,
        cancellation: CancellationToken | None = None,
        batch_completion=None,
        cancel_batch_completions=None,
        supports_image_input: bool = False,
        model_alias: str | None = None,
        reasoning_effort: str | None = None,
        get_persona_tools: Callable[[], frozenset[str] | None] | None = None,
    ):
        self.console = console or AgentConsole()
        self.cancellation = cancellation
        # Direct, credential-bearing model service injected by LLMAgent. Native
        # skills can run batch completions without reading user configuration.
        self.batch_completion = batch_completion
        self.cancel_batch_completions = cancel_batch_completions
        self.supports_image_input = supports_image_input
        # Identity of the model this session runs on, injected into the
        # environment of spawned subprocesses (ENE_MODEL_ALIAS /
        # ENE_REASONING_EFFORT) so delegated subagents inherit the same model
        # and effort without the model needing to know the configured list.
        self.model_alias = model_alias
        self.reasoning_effort = reasoning_effort
        self._work_dir = str(Path(work_dir).absolute()) if work_dir else str(Path.cwd())
        self._change_tracker = change_tracker
        self._get_round_id = get_round_id  # callable → int
        self._skills = skills or {}
        self._loaded_skills: set[str] = set()
        # Per-session usage counter: skill name → number of load_skill invocations,
        # including reloads. Persisted with the session
        # for telemetry and surfaced in /usage and the final summary.
        self._skill_loads: dict[str, int] = {}
        # Single source of truth for all tools (built-ins seeded; skill tools
        # added/removed as skills load and unload).
        self.registry = ToolRegistry()
        self._get_persona_tools = get_persona_tools
        self._tool_resource_cleanups: dict[str, Any] = {}
        # Live task plan from update_plan; a cache of the conversation's last
        # successful call (see ene.plan), rebuilt when a session is restored.
        self.plan: list[dict[str, str]] = []
        # False for autonomous runs: tools gated as interactive (ask_user) are
        # neither advertised nor executable, whatever name the model sends.
        self.interactive = True
        # False inside delegated subagents: delegation tools are neither
        # advertised nor executable past MAX_DELEGATION_DEPTH.
        self.allow_delegation = True
        self.subagents = None
        # Set only on the root executor of an addressable live worker.
        self.peer_runtime_id: str | None = None
        self._init_process_registry()

    def is_concurrency_safe(self, function_name: str) -> bool:
        """Return whether *function_name* may run concurrently with siblings."""
        spec = self.registry.get(function_name)
        return bool(spec is not None and spec.concurrency_safe)

    def execute(
        self,
        function_name: str,
        arguments: dict[str, Any],
        *,
        log_call: bool = True,
        user_command: bool = False,
    ) -> dict[str, Any]:
        """Dispatch a model call, or an explicit user command such as ``!cmd``."""
        if self.cancellation is not None and self.cancellation.cancelled:
            return {
                "error": "Tool call skipped: the user interrupted the turn.",
                "success": False,
                "interrupted": True,
            }
        spec = self.registry.get(function_name)
        if (
            spec is None
            or (not user_command and self._get_persona_tools is not None
                and not spec.allowed_for(self._get_persona_tools()))
            or (spec.gate == GATE_INTERACTIVE and not self.interactive)
            or (spec.gate == GATE_DELEGATION and not self.allow_delegation)
            or (spec.gate == GATE_PEERS and self.peer_runtime_id is None)
        ):
            return {"error": f"Unknown tool: {function_name}", "success": False}
        if not isinstance(arguments, dict):
            return {"error": "Invalid tool arguments: expected a JSON object", "success": False}
        try:
            if log_call:
                log_tool_call(self.console, function_name, arguments, spec.describe)
            return spec.handler(self, **arguments)
        except Exception as e:
            return {"error": f"Tool execution failed: {e}", "success": False}

    # -- subagents ---------------------------------------------------------

    def has_subagent(self, agent_id: str) -> bool:
        return self.subagents is not None and self.subagents.has_agent(agent_id)

    def stop_subagent(self, agent_id: str) -> dict[str, Any]:
        if self.subagents is None:
            return {"error": "Subagents are not available in this session.", "success": False}
        return self.subagents.stop(agent_id)

    def _subagent(
        self,
        prompt: str,
        agent_id: str | None = None,
        label: str | None = None,
        persona: str | None = None,
        background: bool = False,
        cwd: str | None = None,
        model_alias: str | None = None,
        reasoning_effort: str | None = None,
    ) -> dict[str, Any]:
        if self.subagents is None:
            return {"error": "Subagents are not available in this session.", "success": False}
        return self.subagents.run(
            prompt,
            agent_id=agent_id,
            label=label,
            persona=persona,
            background=background,
            cwd=cwd,
            model_alias=model_alias,
            reasoning_effort=reasoning_effort,
        )

    def _stop_subagent(self, agent_id: str) -> dict[str, Any]:
        return self.stop_subagent(agent_id)

    # -- skill-provided tools ----------------------------------------------

    def register_tool_resource(self, name: str, cleanup) -> None:
        """Register cleanup for session-scoped state owned by a native skill."""
        previous = self._tool_resource_cleanups.get(name)
        if previous is not None and previous is not cleanup:
            previous()
        self._tool_resource_cleanups[name] = cleanup

    def close_tool_resource(self, name: str) -> None:
        """Close and forget one native skill's session-scoped resource."""
        cleanup = self._tool_resource_cleanups.pop(name, None)
        if cleanup is not None:
            cleanup()

    def shutdown_tool_resources(self, clear: bool = False) -> None:
        """Close native skill resources, optionally forgetting their callbacks."""
        for cleanup in list(self._tool_resource_cleanups.values()):
            cleanup()
        if clear:
            self._tool_resource_cleanups.clear()

    def register_skill_tools(self, name: str, entries: list[dict[str, Any]]) -> None:
        """Register the tools contributed by a loaded skill.

        Delegates to the registry, which validates atomically and rejects any
        name colliding with a built-in or another loaded skill's tool.
        """
        self.registry.register_skill(name, entries)

    def unregister_skill_tools(self, name: str) -> None:
        """Drop a skill's tools and close its session-scoped resource."""
        self.close_tool_resource(name)
        self.registry.unregister_skill(name)

    def skill_tool_schemas(self) -> list[dict[str, Any]]:
        """Return OpenAI schemas for all currently-registered skill tools."""
        return self.registry.skill_tool_schemas()

    def reset_skill_tools(self) -> None:
        """Drop skill tools and close their session-scoped resources."""
        self.shutdown_tool_resources(clear=True)
        self.registry.clear_skill_tools()

    def skill_state(self) -> dict[str, Any]:
        """Snapshot which skills are loaded and what tools they contributed.

        Session-scoped tool *resources* are deliberately not part of the
        snapshot: they are external (a browser, a process) and their owning
        skill is responsible for their lifetime.
        """
        return {
            "loaded": set(self._loaded_skills),
            "loads": dict(self._skill_loads),
            "specs": self.registry.skill_specs(),
        }

    def restore_skill_state(self, state: dict[str, Any]) -> None:
        """Restore a snapshot taken by :meth:`skill_state`."""
        self._loaded_skills = set(state["loaded"])
        self._skill_loads = dict(state["loads"])
        self.registry.restore_skill_specs(state["specs"])
