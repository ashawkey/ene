"""Model capabilities and provider-specific reasoning configuration."""

from __future__ import annotations

from dataclasses import dataclass
import re
from typing import Any, Iterable

ReasoningEffort = str
REASONING_EFFORTS = ("none", "minimal", "low", "medium", "high", "xhigh", "max")
DEFAULT_CODEX_EFFORTS = ("none", "minimal", "low", "medium", "high", "xhigh")
_EFFORT_RANK = {
    level: index
    for index, level in enumerate((*REASONING_EFFORTS, "ultra"))
}


@dataclass(frozen=True)
class ModelProfile:
    """Fallback properties of a model family when the API does not advertise them."""

    context_length: int = 1_000_000
    # Wire format: "openai" | "anthropic" | "gemini" | "thinking" | "qwen" | None
    reasoning: str | None = None
    # Default native effort levels when not discovered from API or config.
    reasoning_efforts: tuple[str, ...] = ()
    supports_image_input: bool = False
    # Max output tokens per request. Reasoning tokens count against this budget,
    # so reasoning models need generous ceilings to avoid mid-tool-call
    # `finish_reason="length"` truncation. Kept below each provider's hard cap.
    max_output_tokens: int = 32_000


_OPENAI_ALWAYS = ("low", "medium", "high", "xhigh", "max")
_OPENAI_6 = ("none", "low", "medium", "high", "xhigh", "max")
_OPENAI_5 = ("none", "minimal", "low", "medium", "high", "xhigh")
_ANTHROPIC = ("none", "low", "medium", "high", "max")
_ANTHROPIC_ALWAYS = ("low", "medium", "high", "max")
_GEMINI = ("minimal", "low", "medium", "high")
_THINKING_3 = ("none", "low", "high", "max")
_THINKING_2 = ("none", "high", "max")
_QWEN = ("none", "low", "medium", "xhigh")

# Ordered most-specific → least-specific within each family.
# Matching is case-insensitive (regex when listed in _PROFILE_PATTERNS, else substring).
MODEL_CATALOG: list[tuple[str, ModelProfile]] = [
    ("gpt-6.1-sol", ModelProfile(context_length=1_050_000, reasoning="openai", reasoning_efforts=_OPENAI_ALWAYS, supports_image_input=True, max_output_tokens=128_000)),
    ("gpt-6-astra", ModelProfile(context_length=1_050_000, reasoning="openai", reasoning_efforts=_OPENAI_ALWAYS, supports_image_input=True, max_output_tokens=128_000)),
    ("gpt-6", ModelProfile(context_length=1_050_000, reasoning="openai", reasoning_efforts=_OPENAI_6, supports_image_input=True, max_output_tokens=128_000)),
    ("gpt-5", ModelProfile(context_length=258_000, reasoning="openai", reasoning_efforts=_OPENAI_5, supports_image_input=True, max_output_tokens=128_000)),
    ("gpt", ModelProfile(supports_image_input=True)),
    ("gemini", ModelProfile(context_length=1_000_000, reasoning="gemini", reasoning_efforts=_GEMINI, supports_image_input=True, max_output_tokens=64_000)),
    ("claude-opus-5-5", ModelProfile(context_length=1_000_000, reasoning="anthropic", reasoning_efforts=_ANTHROPIC_ALWAYS, supports_image_input=True, max_output_tokens=128_000)),
    ("claude", ModelProfile(context_length=1_000_000, reasoning="anthropic", reasoning_efforts=_ANTHROPIC, supports_image_input=True, max_output_tokens=64_000)),
    ("deepseek-v4-flash-vision-exp", ModelProfile(context_length=1_000_000, reasoning="thinking", reasoning_efforts=_THINKING_3, supports_image_input=True, max_output_tokens=64_000)),
    ("deepseek-v4", ModelProfile(context_length=1_000_000, reasoning="thinking", reasoning_efforts=_THINKING_3, max_output_tokens=64_000)),
    ("deepseek", ModelProfile(context_length=1_000_000, reasoning="thinking", reasoning_efforts=_THINKING_2, max_output_tokens=64_000)),
    ("glm-5.3", ModelProfile(context_length=1_000_000, reasoning="thinking", reasoning_efforts=_THINKING_3, max_output_tokens=64_000)),
    ("glm", ModelProfile(context_length=1_000_000, reasoning="thinking", reasoning_efforts=_THINKING_2, max_output_tokens=64_000)),
    ("kimi-k3", ModelProfile(context_length=1_000_000, reasoning="openai", reasoning_efforts=("max",), supports_image_input=True, max_output_tokens=64_000)),
    ("kimi", ModelProfile(supports_image_input=True)),
    ("qwen3.8-27b", ModelProfile(context_length=262_144, reasoning="qwen", reasoning_efforts=_QWEN, supports_image_input=True, max_output_tokens=64_000)),
    ("qwen3.8", ModelProfile(context_length=262_144, reasoning="qwen", reasoning_efforts=_QWEN, max_output_tokens=64_000)),
    # Qwen3-VL has separate Instruct/Thinking checkpoints, not an effort toggle.
    ("qwen3-vl-30b-a3b", ModelProfile(context_length=262_144, supports_image_input=True, max_output_tokens=32_000)),
    ("qwen3-vl", ModelProfile(context_length=262_144, supports_image_input=True, max_output_tokens=32_000)),
]

DEFAULT_PROFILE = ModelProfile()

# Version-aware matchers so minor releases (e.g., gpt-6.2-astra, gpt-6.2-sol)
# keep matching their family while MODEL_CATALOG retains exact names for --model-profile.
_PROFILE_PATTERNS: dict[str, re.Pattern[str]] = {
    "gpt-6.1-sol": re.compile(r"gpt-6\.[1-9]\d*-sol"),
    "gpt-6-astra": re.compile(r"gpt-6(?:\.\d+)?-astra"),
}


# Family markers describe the actual model, not its API transport or config alias.
_MODEL_ICONS = (
    ("claude", "✳︎"),
    ("gpt", "🔷"),
    ("codex", "🔷"),
    ("gemini", "✨"),
    ("deepseek", "🐋"),
    ("glm", "🧠"),
    ("kimi", "🌙"),
    ("qwen", "🌀"),
)


def model_icon(model_id: str) -> str:
    """Status marker for a model family, including namespaced gateway IDs."""
    lower = model_id.lower()
    for family, icon in _MODEL_ICONS:
        if family in lower:
            return icon
    # Older OpenAI reasoning models do not have GPT in their names.
    if lower.rsplit("/", 1)[-1].split("-", 1)[0] in ("o1", "o3", "o4"):
        return "🔷"
    return "🤖"


def resolve_model_alias(name: str, aliases: Iterable[str]) -> str:
    """Resolve an exact configured alias or an unambiguous, case-sensitive prefix."""
    available = list(aliases)
    if name in available:
        return name
    matches = [alias for alias in available if name and alias.startswith(name)]
    if len(matches) == 1:
        return matches[0]
    if matches:
        raise ValueError(f"Ambiguous model '{name}'. Matches: {', '.join(matches)}")
    raise ValueError(f"Model '{name}' not found in config. Available: {', '.join(available)}")


def resolve_model_profile(model_id: str, profile_name: str | None = None) -> ModelProfile:
    """Use an exact profile override, otherwise infer from the actual API model ID."""
    if profile_name is not None:
        for name, profile in MODEL_CATALOG:
            if name == profile_name:
                return profile
        available = ", ".join(name for name, _ in MODEL_CATALOG)
        raise ValueError(f"Unknown model profile '{profile_name}'. Available: {available}")
    lower = model_id.lower()
    for pattern, profile in MODEL_CATALOG:
        regex = _PROFILE_PATTERNS.get(pattern)
        if regex is not None:
            if regex.search(lower):
                return profile
        elif pattern in lower:
            return profile
    return DEFAULT_PROFILE


def normalize_reasoning_efforts(raw: Any) -> tuple[str, ...]:
    """Extract ordered, deduplicated effort strings from API or config values."""
    if not isinstance(raw, (list, tuple)):
        return ()
    result: list[str] = []
    seen: set[str] = set()
    for item in raw:
        value: Any = item
        if isinstance(item, dict):
            value = (
                item.get("effort")
                or item.get("level")
                or item.get("id")
                or item.get("name")
            )
        if not isinstance(value, str):
            continue
        cleaned = value.strip().lower()
        if cleaned and cleaned not in seen:
            seen.add(cleaned)
            result.append(cleaned)
    return tuple(result)


def parse_configured_reasoning_efforts(raw: Any) -> tuple[str, ...] | None:
    """Validate an optional ``reasoning_efforts`` list from model config."""
    if raw is None:
        return None
    if not isinstance(raw, list):
        raise ValueError("reasoning_efforts must be a list of non-empty strings")
    result: list[str] = []
    seen: set[str] = set()
    for item in raw:
        if not isinstance(item, str) or not item.strip():
            raise ValueError("reasoning_efforts must be a list of non-empty strings")
        cleaned = item.strip().lower()
        if cleaned not in seen:
            seen.add(cleaned)
            result.append(cleaned)
    return tuple(result)


def coerce_reasoning_effort(
    effort: str,
    supported: Iterable[str],
    *,
    default: str | None = None,
) -> str:
    """Pick *effort* if supported, otherwise the closest supported level."""
    choices = tuple(supported)
    if not choices:
        return effort
    norm = effort.strip().lower() if isinstance(effort, str) else ""
    if norm in choices:
        return norm
    norm_default = default.strip().lower() if isinstance(default, str) else ""
    if not norm and norm_default in choices:
        return norm_default
    if norm in _EFFORT_RANK:
        target = _EFFORT_RANK[norm]
        candidates = [choice for choice in choices if choice in _EFFORT_RANK]
        # Never turn reasoning off when the caller asked for an active level.
        if norm != "none":
            active = [choice for choice in candidates if choice != "none"]
            if active:
                candidates = active
        if candidates:
            return min(
                candidates,
                key=lambda choice: (abs(_EFFORT_RANK[choice] - target), -_EFFORT_RANK[choice]),
            )
    if norm_default in choices:
        return norm_default
    if "high" in choices:
        return "high"
    return choices[-1]


def reasoning_kwargs(
    style: str | None,
    effort: ReasoningEffort,
    *,
    supported_efforts: Iterable[str] | None = None,
) -> dict[str, Any]:
    """Serialize *effort* using the provider wire format *style*.

    When *supported_efforts* is provided (from API discovery, user config, or a
    model profile), valid levels are sent verbatim and unsupported ones coerce
    to the nearest supported level; an empty sequence disables effort controls.
    """
    if supported_efforts is not None:
        choices = tuple(supported_efforts)
        if not choices:
            return {}
        effort = coerce_reasoning_effort(effort, choices)
    elif style is None:
        return {}

    if style in (None, "openai"):
        return {"reasoning_effort": effort}
    if style == "anthropic":
        if effort == "none":
            return {"extra_body": {"thinking": {"type": "disabled"}}}
        return {
            "extra_body": {
                "thinking": {"type": "adaptive"},
                "output_config": {"effort": effort},
            }
        }
    if style == "gemini":
        return {
            "reasoning_effort": effort,
            "extra_body": {"google": {"thinking_config": {"include_thoughts": True}}},
        }
    if style == "thinking":
        if effort == "none":
            return {"extra_body": {"thinking": {"type": "disabled"}}}
        return {
            "reasoning_effort": effort,
            "extra_body": {"thinking": {"type": "enabled"}},
        }
    if style == "qwen":
        if effort == "none":
            return {"extra_body": {"chat_template_kwargs": {"enable_thinking": False}}}
        return {"extra_body": {"chat_template_kwargs": {"reasoning_effort": effort}}}
    raise ValueError(f"Unknown reasoning style: {style}")
