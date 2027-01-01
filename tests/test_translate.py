"""Unit tests for shared reply translation helpers and the hub translate route."""

import pytest

from ene.config import conf
from ene.messages import Message
from ene.providers import CompletionResult
from ene.translate import (
    TranslationCache,
    build_translation_prompt,
    resolve_translation_model,
    translate_text,
)


def test_build_translation_prompt_includes_language_and_preservation_rules():
    prompt = build_translation_prompt("Hello `world` $x+y$", "cn")
    assert "Simplified Chinese" in prompt
    assert "Hello `world` $x+y$" in prompt
    assert "math formulas" in prompt
    assert "code blocks" in prompt

    with pytest.raises(ValueError, match="Unsupported translation target"):
        build_translation_prompt("Hello", "fr")


def test_resolve_translation_model_prefers_recap_then_session_then_first(monkeypatch):
    monkeypatch.setitem(conf, "openai", {
        "main": {"provider": "openai", "model": "gpt-main", "api_key": "k1"},
        "fast": {"provider": "openai", "model": "gpt-fast", "api_key": "k2"},
    })
    monkeypatch.setitem(conf, "recap_model", "fast")

    alias, entry = resolve_translation_model(session_model="main")
    assert alias == "fast"
    assert entry["model"] == "gpt-fast"

    monkeypatch.delitem(conf, "recap_model", raising=False)
    alias, entry = resolve_translation_model(session_model="gpt-fast")
    assert alias == "fast"
    assert entry["model"] == "gpt-fast"

    alias, entry = resolve_translation_model(session_model="unknown")
    assert alias == "main"
    assert entry["model"] == "gpt-main"


def test_translate_text_caches_and_closes_provider(monkeypatch):
    monkeypatch.setitem(conf, "openai", {
        "fast": {"provider": "openai", "model": "cheap-model", "api_key": "k"},
    })
    monkeypatch.setitem(conf, "recap_model", "fast")

    calls = []
    closed = []

    class Provider:
        def complete(self, request):
            calls.append(request)
            return CompletionResult(
                message=Message.assistant("你好，世界。"),
                usage=None,
                finish_reason="stop",
            )

        def cancel(self):
            pass

        def close(self):
            closed.append(True)

    monkeypatch.setattr("ene.translate.create_provider", lambda name, settings: Provider())
    cache = TranslationCache(max_entries=2)

    first = translate_text("Hello, world.", "cn", cache=cache)
    assert first.text == "你好，世界。"
    assert first.target == "cn"
    assert first.model == "cheap-model"
    assert first.cached is False
    assert len(calls) == 1
    assert closed == [True]
    assert calls[0].stream is False
    assert calls[0].reasoning_effort == "low"

    second = translate_text("Hello, world.", "cn", cache=cache)
    assert second.text == "你好，世界。"
    assert second.cached is True
    assert len(calls) == 1


def test_hub_translate_endpoint_owner_collab_and_readonly_permissions(tmp_path, monkeypatch):
    pytest.importorskip("fastapi")
    pytest.importorskip("uvicorn")
    from unittest.mock import Mock
    from fastapi.testclient import TestClient

    from ene import starred
    from ene.hub import server

    monkeypatch.setattr(server, "_local_ipv4", lambda: "127.0.0.1")
    monkeypatch.setattr(server.socket, "getfqdn", lambda: "testserver")
    monkeypatch.setattr(server, "HUB_ORDER_PATH", tmp_path / "order.json")
    monkeypatch.setattr(starred, "STARRED_PATH", tmp_path / "starred.json")
    monkeypatch.setitem(conf, "openai", {
        "fast": {"provider": "openai", "model": "cheap-model", "api_key": "k"},
    })
    monkeypatch.setitem(conf, "recap_model", "fast")

    calls = []

    class Provider:
        def complete(self, request):
            calls.append(request)
            text = request.messages[0].text
            reply = "你好" if "Simplified Chinese" in text else "Hello"
            return CompletionResult(
                message=Message.assistant(reply), usage=None, finish_reason="stop",
            )

        def cancel(self):
            pass

        def close(self):
            pass

    monkeypatch.setattr("ene.translate.create_provider", lambda name, settings: Provider())

    hub = server.Hub(token="owner-secret")
    monkeypatch.setattr(hub, "_start_poller", lambda: None)
    session = server.RemoteSession("s1", {"cwd": str(tmp_path), "title": "s1", "model": "fast"})
    session.attach_status({"share_epoch": "gen-s1", "share_mutations_v1": True})
    session._identity_lock = hub._registry_lock
    session.link = Mock()
    hub._sessions["s1"] = session

    with TestClient(hub.app) as client:
        login = client.post("/api/login", json={"token": "owner-secret"})
        assert login.status_code == 200
        owner_headers = {
            "cookie": f"ene_web_session={login.cookies['ene_web_session']}",
            "x-csrf-token": login.json()["csrf"],
        }

        # Owner requires CSRF and valid input.
        assert client.post("/api/sessions/s1/translate", json={"text": "Hi", "target": "cn"}).status_code == 403
        assert client.post(
            "/api/sessions/s1/translate",
            headers=owner_headers,
            json={"text": "Hi", "target": "fr"},
        ).status_code == 400
        assert client.post(
            "/api/sessions/s1/translate",
            headers=owner_headers,
            json={"text": "   ", "target": "cn"},
        ).status_code == 400

        # Owner translates and hits cache on repeat.
        resp = client.post(
            "/api/sessions/s1/translate",
            headers=owner_headers,
            json={"text": "Hello", "target": "cn"},
        )
        assert resp.status_code == 200
        assert resp.json() == {"text": "你好", "target": "cn", "model": "cheap-model", "cached": False}
        assert len(calls) == 1

        resp2 = client.post(
            "/api/sessions/s1/translate",
            headers=owner_headers,
            json={"text": "Hello", "target": "cn"},
        )
        assert resp2.status_code == 200
        assert resp2.json()["cached"] is True
        assert len(calls) == 1

        # Read-only guest cannot translate.
        ro_share = client.post(
            "/api/sessions/s1/shares", headers=owner_headers, json={"mode": "read"}
        ).json()
        ro_exchange = client.post(
            f"/s/{ro_share['id']}/api/exchange", json={"token": ro_share["token"]}
        )
        assert ro_exchange.status_code == 200
        ro_headers = {"x-csrf-token": ro_exchange.json()["csrf"]}
        ro_resp = client.post(
            f"/s/{ro_share['id']}/api/sessions/s1/translate",
            headers=ro_headers,
            json={"text": "你好", "target": "en"},
        )
        assert ro_resp.status_code == 403

        # Collaborator guest can translate.
        collab_share = client.post(
            "/api/sessions/s1/shares", headers=owner_headers, json={"mode": "collab"}
        ).json()
        collab_exchange = client.post(
            f"/s/{collab_share['id']}/api/exchange", json={"token": collab_share["token"]}
        )
        assert collab_exchange.status_code == 200
        collab_headers = {"x-csrf-token": collab_exchange.json()["csrf"]}
        collab_resp = client.post(
            f"/s/{collab_share['id']}/api/sessions/s1/translate",
            headers=collab_headers,
            json={"text": "你好", "target": "en"},
        )
        assert collab_resp.status_code == 200
        assert collab_resp.json() == {"text": "Hello", "target": "en", "model": "cheap-model", "cached": False}


def test_provider_close_closes_pooled_httpx_client():
    from ene.providers import ProviderSettings, create_provider

    provider = create_provider("openai", ProviderSettings(api_key="test-key"))
    client = provider._acquire()
    provider._release(client)
    assert provider._client is client
    assert client._client.is_closed is False

    provider.close()
    assert provider._client is None
    assert client._client.is_closed is True


def test_translate_respects_per_model_limits_and_reasoning_efforts(monkeypatch):
    monkeypatch.setitem(conf, "openai", {
        "custom": {
            "provider": "openai",
            "model": "local-model",
            "api_key": "k",
            "context_length": 4096,
            "max_output_tokens": 512,
            "reasoning_efforts": ["medium", "high"],
        },
    })
    monkeypatch.setitem(conf, "recap_model", "custom")

    captured = []

    class Provider:
        def complete(self, request):
            captured.append(request)
            return CompletionResult(
                message=Message.assistant("你好"), usage=None, finish_reason="stop",
            )

        def cancel(self):
            pass

        def close(self):
            pass

    created_settings = []
    monkeypatch.setattr(
        "ene.translate.create_provider",
        lambda name, settings: created_settings.append(settings) or Provider(),
    )

    translate_text("Hello", "cn")
    assert len(captured) == 1
    assert captured[0].max_output_tokens <= 512
    assert captured[0].reasoning_effort == "medium"
    assert created_settings[0].reasoning_efforts == ("medium", "high")
