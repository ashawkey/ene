"""Task plan published by ``update_plan``: validation and history derivation.

The current plan is not stored separately: it is the argument of the last
successful ``update_plan`` call in the conversation (or the plan carried by
compaction once that call was summarized away). Rewind, fork, and session
reload therefore restore the plan exactly by restoring the messages.
"""

from __future__ import annotations

import json
from typing import Any, Iterable

from ene.messages import Message

PLAN_STATUSES = ("pending", "in_progress", "completed")
MAX_PLAN_STEPS = 20
MAX_PLAN_STEP_CHARS = 200

# Prefix of a successful update_plan tool result; failed or skipped calls do
# not start with it, so they never become the derived plan.
PLAN_UPDATED_PREFIX = "Plan updated"

PlanStep = dict[str, str]


def normalize_plan(plan: Any) -> list[PlanStep] | str:
    """Return the cleaned plan, or an error message describing the problem.

    An empty list is valid: it clears an abandoned or superseded plan.
    """
    if not isinstance(plan, list):
        return "plan must be a list of {step, status} items (empty to clear it)."
    if len(plan) > MAX_PLAN_STEPS:
        return f"plan may have at most {MAX_PLAN_STEPS} steps."
    steps: list[PlanStep] = []
    seen: set[str] = set()
    for index, item in enumerate(plan, 1):
        if not isinstance(item, dict):
            return f"plan item {index} must be an object with step and status."
        step = item.get("step")
        status = item.get("status")
        if not isinstance(step, str) or not step.strip():
            return f"plan item {index} needs a non-empty step."
        step = " ".join(step.split())
        if len(step) > MAX_PLAN_STEP_CHARS:
            return f"plan item {index} step exceeds {MAX_PLAN_STEP_CHARS} characters."
        if status not in PLAN_STATUSES:
            return f"plan item {index} status must be one of: {', '.join(PLAN_STATUSES)}."
        if step in seen:
            return f"plan item {index} duplicates step '{step}'."
        seen.add(step)
        steps.append({"step": step, "status": status})
    if sum(item["status"] == "in_progress" for item in steps) > 1:
        return "At most one step may be in_progress."
    return steps


def plan_progress(plan: list[PlanStep]) -> tuple[int, int, str]:
    """Return ``(completed, total, current step or "")``."""
    completed = sum(item["status"] == "completed" for item in plan)
    current = next((item["step"] for item in plan if item["status"] == "in_progress"), "")
    return completed, len(plan), current


def plan_is_active(plan: list[PlanStep]) -> bool:
    """Whether the plan still has unfinished steps worth showing."""
    return any(item["status"] != "completed" for item in plan)


def format_plan_status(plan: list[PlanStep], width: int = 48) -> str:
    """Compact status-line form, or ``""`` once every step is done."""
    if not plan_is_active(plan):
        return ""
    completed, total, current = plan_progress(plan)
    if not current:
        current = next(item["step"] for item in plan if item["status"] == "pending")
    if len(current) > width:
        current = current[: width - 1] + "…"
    return f"☰ {completed}/{total} · {current}"


def plan_change_summary(old: list[PlanStep], new: list[PlanStep]) -> str:
    """One-line description of what an update changed, for the timeline."""
    before = {item["step"]: item["status"] for item in old}
    finished = [
        item["step"] for item in new
        if item["status"] == "completed" and before.get(item["step"]) != "completed"
    ]
    completed, total, current = plan_progress(new)
    parts = [f"✓ {step}" for step in finished]
    if current and before.get(current) != "in_progress":
        parts.append(f"→ {current}")
    if not parts:
        if not new:
            return "Plan cleared"
        parts.append("Plan revised" if old else "Plan created")
    return f"{' · '.join(parts)} ({completed}/{total})"


def _call_plan(arguments: str) -> list[PlanStep] | None:
    try:
        data = json.loads(arguments or "{}")
    except (TypeError, ValueError):
        return None
    if not isinstance(data, dict):
        return None
    plan = normalize_plan(data.get("plan"))
    return plan if isinstance(plan, list) else None


def plan_from_history(
    messages: Iterable[Message], carried: list[PlanStep] | None = None
) -> list[PlanStep]:
    """The plan of the last successful ``update_plan`` call, else *carried*."""
    messages = list(messages)
    succeeded = {
        msg.tool_call_id
        for msg in messages
        if msg.is_tool and msg.text.startswith(PLAN_UPDATED_PREFIX)
    }
    for msg in reversed(messages):
        if not msg.is_assistant:
            continue
        for tool_call in reversed(msg.tool_calls or []):
            if tool_call.name == "update_plan" and tool_call.id in succeeded:
                plan = _call_plan(tool_call.arguments)
                if plan is not None:
                    return plan
    return [dict(item) for item in carried or []]
