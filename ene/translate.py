"""Shared CN/EN reply translation helpers for CLI `/tr` and Web UI."""

from __future__ import annotations

import hashlib
import threading
from collections import OrderedDict
from dataclasses import dataclass
from typing import Callable

from ene.context import DEFAULT_CHARS_PER_TOKEN, request_output_tokens
from ene.messages import Message
from ene.models import (
    coerce_reasoning_effort,
    parse_configured_reasoning_efforts,
    resolve_model_profile,
)
from ene.providers import CompletionRequest, LLMProvider, ProviderSettings, create_provider


TRANSLATION_LANGUAGES: dict[str, str] = {
    "cn": "Simplified Chinese",
    "en": "English",
}

MAX_TRANSLATE_TEXT_CHARS = 200_000
DEFAULT_CACHE_ENTRIES = 128


@dataclass(frozen=True)
class TranslationResult:
    """One completed reply translation."""

    text: str
    target: str
    model: str
    cached: bool = False


def build_translation_prompt(source: str, target: str) -> str:
    """Build the single-turn translation prompt for *source* into *target*."""
    language = TRANSLATION_LANGUAGES.get(target)
    if language is None:
        raise ValueError(f"Unsupported translation target: {target!r}")
    return (
        f"Translate the text below into {language}. Output only the "
        "translation, with no preamble or notes. Preserve the Markdown "
        "structure, and keep code blocks, inline code, commands, file "
        "paths, identifiers, URLs, and math formulas ($...$ / $$...$$) "
        f"unchanged. If the text is already in {language}, return it "
        "unchanged.\n\n"
        f"<text>\n{source}\n</text>"
    )


def resolve_translation_model(
    session_model: str | None = None,
) -> tuple[str, dict]:
    """Choose ``(alias, model_conf)`` from user configuration.

    Order:
    1. ``recap_model`` (shared with ``/recap`` and CLI ``/tr``)
    2. The session's active model (alias or matching configured ``model`` id)
    3. The first configured model under ``openai``
    """
    from ene.config import conf

    configured = conf.get("openai")
    if not isinstance(configured, dict) or not configured:
        raise ValueError("No models are configured under 'openai'.")

    recap = conf.get("recap_model")
    if recap is not None:
        if not isinstance(recap, str) or not recap.strip():
            raise ValueError("'recap_model' must be a non-empty model alias")
        alias = recap.strip()
        model_conf = configured.get(alias)
        if not isinstance(model_conf, dict):
            raise ValueError(
                f"Recap model '{alias}' not found under 'openai' in the configuration"
            )
        return alias, model_conf

    if isinstance(session_model, str) and session_model.strip():
        candidate = session_model.strip()
        direct = configured.get(candidate)
        if isinstance(direct, dict):
            return candidate, direct
        for alias, raw_entry in configured.items():
            if isinstance(raw_entry, dict) and raw_entry.get("model") == candidate:
                return alias, raw_entry

    for alias, raw_entry in configured.items():
        if isinstance(raw_entry, dict):
            return alias, raw_entry

    raise ValueError("No valid model configuration found under 'openai'.")


def _positive_int(value: object) -> int | None:
    if isinstance(value, int) and not isinstance(value, bool) and value > 0:
        return value
    return None


def _configured_efforts(model: str, model_conf: dict) -> tuple[str, ...]:
    profile_name = model_conf.get("model_profile")
    profile = resolve_model_profile(
        model,
        profile_name if isinstance(profile_name, str) else None,
    )
    try:
        configured = parse_configured_reasoning_efforts(model_conf.get("reasoning_efforts"))
    except ValueError:
        configured = None
    return configured if configured is not None else profile.reasoning_efforts


def translation_output_cap(
    model: str,
    model_conf: dict,
    prompt_chars: int,
) -> int:
    """Compute a safe ``max_output_tokens`` for translating *prompt_chars*."""
    profile_name = model_conf.get("model_profile")
    profile = resolve_model_profile(
        model,
        profile_name if isinstance(profile_name, str) else None,
    )
    window = _positive_int(model_conf.get("context_length")) or profile.context_length or 0
    cap = _positive_int(model_conf.get("max_output_tokens")) or profile.max_output_tokens
    return request_output_tokens(
        window,
        cap,
        int(prompt_chars / DEFAULT_CHARS_PER_TOKEN),
    )


def create_translation_provider(alias: str, model_conf: dict) -> tuple[LLMProvider, str]:
    """Instantiate an independent provider and API model ID for translation."""
    model = str(model_conf.get("model") or alias)
    profile_name = model_conf.get("model_profile")
    profile = resolve_model_profile(
        model,
        profile_name if isinstance(profile_name, str) else None,
    )
    efforts = _configured_efforts(model, model_conf)
    provider_name = str(model_conf.get("provider") or "openai")
    provider = create_provider(
        provider_name,
        ProviderSettings(
            api_key=model_conf.get("api_key", ""),
            base_url=model_conf.get("base_url", ""),
            api=model_conf.get("api", "chat_completions"),
            reasoning_style=profile.reasoning,
            reasoning_efforts=efforts or None,
        ),
    )
    return provider, model


class TranslationCache:
    """Thread-safe bounded LRU cache for translated replies."""

    def __init__(self, max_entries: int = DEFAULT_CACHE_ENTRIES):
        self._max_entries = max(1, max_entries)
        self._lock = threading.Lock()
        self._entries: OrderedDict[tuple[str, str, str], str] = OrderedDict()

    @staticmethod
    def _key(text: str, target: str, model_key: str) -> tuple[str, str, str]:
        digest = hashlib.sha256(text.encode("utf-8")).hexdigest()
        return (digest, target, model_key)

    def get(self, text: str, target: str, model_key: str) -> str | None:
        key = self._key(text, target, model_key)
        with self._lock:
            value = self._entries.get(key)
            if value is not None:
                self._entries.move_to_end(key)
            return value

    def put(self, text: str, target: str, model_key: str, translated: str) -> None:
        key = self._key(text, target, model_key)
        with self._lock:
            self._entries[key] = translated
            self._entries.move_to_end(key)
            while len(self._entries) > self._max_entries:
                self._entries.popitem(last=False)


def translate_text(
    text: str,
    target: str,
    *,
    session_model: str | None = None,
    cache: TranslationCache | None = None,
    on_provider: Callable[[LLMProvider | None], None] | None = None,
    cancelled: threading.Event | None = None,
) -> TranslationResult:
    """Translate *text* into *target* (`cn` or `en`) via an independent LLM call."""
    code = target.strip().lower()
    if code not in TRANSLATION_LANGUAGES:
        raise ValueError("Translation target must be 'cn' or 'en'.")
    if not text or not text.strip():
        raise ValueError("Text to translate cannot be empty.")
    if len(text) > MAX_TRANSLATE_TEXT_CHARS:
        raise ValueError("Text is too long to translate.")

    alias, model_conf = resolve_translation_model(session_model)
    model = str(model_conf.get("model") or alias)
    cache_model = f"{alias}:{model}"

    if cache is not None:
        cached = cache.get(text, code, cache_model)
        if cached is not None:
            return TranslationResult(text=cached, target=code, model=model, cached=True)

    if cancelled is not None and cancelled.is_set():
        raise RuntimeError("Translation cancelled.")

    prompt = build_translation_prompt(text, code)
    max_tokens = translation_output_cap(model, model_conf, len(prompt))
    efforts = _configured_efforts(model, model_conf)
    effort = coerce_reasoning_effort("low", efforts) if efforts else "low"
    provider, model = create_translation_provider(alias, model_conf)
    try:
        if on_provider is not None:
            on_provider(provider)
        if cancelled is not None and cancelled.is_set():
            provider.cancel()
            raise RuntimeError("Translation cancelled.")
        result = provider.complete(CompletionRequest(
            model=model,
            messages=[Message.user(prompt)],
            stream=False,
            max_output_tokens=max_tokens,
            reasoning_effort=effort,
            timeout=None,
        ))
        translated = (result.message.text or "").strip()
        if not translated:
            raise RuntimeError("Translation provider returned no text.")
        if cache is not None:
            cache.put(text, code, cache_model, translated)
        return TranslationResult(text=translated, target=code, model=model, cached=False)
    finally:
        if on_provider is not None:
            on_provider(None)
        provider.close()
