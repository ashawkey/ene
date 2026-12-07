"""Interactive tools: the live task plan and structured questions to the user."""

from __future__ import annotations

import json
from typing import Any

from ene.plan import (
    PLAN_UPDATED_PREFIX,
    normalize_plan,
    plan_change_summary,
    plan_progress,
)
from .constants import (
    MAX_ASK_DESCRIPTION_CHARS,
    MAX_ASK_LABEL_CHARS,
    MAX_ASK_OPTIONS,
    MAX_ASK_QUESTION_CHARS,
)


def _normalize_options(options: Any) -> list[dict[str, str]] | str:
    if not isinstance(options, list) or not 2 <= len(options) <= MAX_ASK_OPTIONS:
        return f"options must list 2-{MAX_ASK_OPTIONS} choices."
    cleaned: list[dict[str, str]] = []
    labels: set[str] = set()
    for index, option in enumerate(options, 1):
        if isinstance(option, str):
            option = {"label": option}
        if not isinstance(option, dict):
            return f"option {index} must be an object with a label."
        label = option.get("label")
        description = option.get("description") or ""
        if not isinstance(label, str) or not label.strip():
            return f"option {index} needs a non-empty label."
        if not isinstance(description, str):
            return f"option {index} description must be a string."
        label = " ".join(label.split())
        if len(label) > MAX_ASK_LABEL_CHARS:
            return f"option {index} label exceeds {MAX_ASK_LABEL_CHARS} characters."
        if label in labels:
            return f"option {index} duplicates label '{label}'."
        labels.add(label)
        entry = {"label": label}
        description = " ".join(description.split())[:MAX_ASK_DESCRIPTION_CHARS]
        if description:
            entry["description"] = description
        cleaned.append(entry)
    return cleaned


class InteractionToolsMixin:
    """``update_plan`` and ``ask_user``; requires ``self.console``."""

    plan: list[dict[str, str]]

    def _update_plan(self, plan: Any, explanation: str | None = None) -> dict[str, Any]:
        steps = normalize_plan(plan)
        if isinstance(steps, str):
            return {"error": steps, "success": False}
        explanation = " ".join(explanation.split()) if isinstance(explanation, str) else ""
        summary = plan_change_summary(self.plan, steps)
        self.plan = steps
        self.console.plan_update(steps, explanation or None)
        completed, total, _ = plan_progress(steps)
        progress = f"{completed}/{total} completed" if steps else "cleared"
        return {
            "content": f"{PLAN_UPDATED_PREFIX} ({progress}).",
            "plan_summary": summary,
            "success": True,
        }

    def _ask_user(
        self,
        question: str,
        options: Any,
        multiple: bool = False,
        allow_other: bool = True,
    ) -> dict[str, Any]:
        if not isinstance(question, str) or not question.strip():
            return {"error": "question must be a non-empty string.", "success": False}
        if len(question) > MAX_ASK_QUESTION_CHARS:
            return {
                "error": f"question exceeds {MAX_ASK_QUESTION_CHARS} characters.",
                "success": False,
            }
        cleaned = _normalize_options(options)
        if isinstance(cleaned, str):
            return {"error": cleaned, "success": False}
        broker = getattr(self.console, "prompt_broker", None)
        if broker is None:
            return {"error": "No user is available to answer questions.", "success": False}

        answer = broker.ask(
            "choice",
            question.strip(),
            options=cleaned,
            multiple=bool(multiple),
            allow_other=bool(allow_other),
        )
        if answer is None:
            return {
                "error": "The user dismissed the question. End your turn and wait for their message.",
                "success": False,
                "interrupted": True,
            }
        data = json.loads(answer)
        selected, other = data["selected"], data["other"]
        parts = []
        if selected:
            parts.append("User selected: " + "; ".join(selected))
        if other:
            parts.append(f"User answered: {other}")
        return {
            "content": "\n".join(parts),
            "selected": selected,
            "other": other,
            "success": True,
        }
