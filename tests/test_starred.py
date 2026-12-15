"""Tests for starred sessions: global store, /star command, CLI, and Hub API."""

from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace

import pytest

from ene import cli, starred
from ene.backend.commands import AgentCommandsMixin
from ene.messages import Message
from ene.session_store import SessionStore


def _make_saved_session(
    workspace: Path,
    conversation_id: str,
    *,
    name: str = "",
    prompt: str = "start the dev server",
) -> Path:
    sessions_dir = workspace / ".ene" / "sessions"
    store = SessionStore(sessions_dir, conversation_id)
    store.commit(
        {
            "model": "gpt-test",
            "model_alias": "fast",
            "provider": "openai",
            "round_id": 1,
            "system_prompt": Message(role="system", content="sys").to_wire(),
            "persona": "coder",
            "session_name": name,
            "messages": [Message(role="user", content=prompt)],
        },
        parent_id=None,
        code_parent_id=None,
        changes=[],
        reason="round",
        session_name=name,
    )
    return store.history_path


@pytest.fixture(autouse=True)
def isolated_starred(tmp_path, monkeypatch):
    path = tmp_path / "starred.json"
    monkeypatch.setattr(starred, "STARRED_PATH", path)
    return path


class TestStarredStore:
    def test_star_dedup_and_unstar(self, tmp_path):
        ws = tmp_path / "proj"
        ws.mkdir()

        entry, created = starred.star_session(
            workspace=ws,
            conversation_id="conv-1",
            name="web-server",
            model="fast",
            persona="coder",
            reasoning_effort="medium",
        )
        assert created is True
        assert entry["workspace"] == str(ws.resolve())
        assert entry["conversation_id"] == "conv-1"
        assert entry["name"] == "web-server"
        assert starred.is_starred(ws, "conv-1") is True

        # Re-starring updates metadata without duplicating.
        updated, created_again = starred.star_session(
            workspace=ws,
            conversation_id="conv-1",
            name="web-server-v2",
        )
        assert created_again is False
        assert updated["name"] == "web-server-v2"
        assert len(starred.list_starred()) == 1

        assert starred.unstar_session(ws, "conv-1") is True
        assert starred.unstar_session(ws, "conv-1") is False
        assert starred.list_starred() == []

    def test_star_from_record_omits_temporary_endpoint_model(self, tmp_path):
        ws = tmp_path / "proj"
        ws.mkdir()
        record = {
            "workspace": str(ws),
            "conversation_id": "conv-temp",
            "name": "ephemeral",
            "model": "custom-model",
            "persona": "coder",
            "options": {
                "base_url": "http://localhost:8000/v1",
                "model": "custom-model",
                "reasoning_effort": "high",
            },
        }
        entry, created = starred.star_from_record(record)
        assert created is True
        assert entry["model"] == ""
        assert entry["reasoning_effort"] == "high"

    def test_sync_starred_metadata_only_updates_starred(self, tmp_path):
        ws = tmp_path / "proj"
        ws.mkdir()
        assert starred.sync_starred_metadata(ws, "conv-1", name="ignored") is False

        starred.star_session(workspace=ws, conversation_id="conv-1", name="old", model="a")
        assert starred.sync_starred_metadata(ws, "conv-1", name="new", model="b") is True
        items = starred.list_starred()
        assert items[0]["name"] == "new"
        assert items[0]["model"] == "b"

        # Unrelated session stays untouched.
        assert starred.sync_starred_metadata(ws, "conv-other", name="nope") is False

    def test_describe_and_resolve_starred(self, tmp_path):
        ws1 = tmp_path / "site"
        ws2 = tmp_path / "api"
        ws1.mkdir()
        ws2.mkdir()
        _make_saved_session(ws1, "20261215_000001_aa", name="web-host", prompt="serve docs")
        # ws2 has no persisted history on disk -> marked unavailable.

        starred.star_session(workspace=ws1, conversation_id="20261215_000001_aa", name="old-name")
        starred.star_session(workspace=ws2, conversation_id="20261215_000002_bb", name="web-api")

        items = starred.describe_starred(live_records=[])
        by_cid = {item["conversation_id"]: item for item in items}
        assert by_cid["20261215_000001_aa"]["available"] is True
        assert by_cid["20261215_000001_aa"]["name"] == "web-host"
        assert by_cid["20261215_000001_aa"]["preview"] == "serve docs"
        assert by_cid["20261215_000002_bb"]["available"] is False

        # Exact match and unique prefix match.
        assert starred.resolve_starred("web-host", entries=items)["workspace"] == str(ws1.resolve())
        assert starred.resolve_starred("20261215_000002", entries=items)["name"] == "web-api"

        # Ambiguous prefix raises StarredAmbiguousError.
        with pytest.raises(starred.StarredAmbiguousError):
            starred.resolve_starred("web-", entries=items)

        # Missing raises StarredNotFoundError.
        with pytest.raises(starred.StarredNotFoundError):
            starred.resolve_starred("nonexistent", entries=items)

    def test_build_resume_launch_handles_missing_and_removed_model(self, tmp_path, monkeypatch):
        ws = tmp_path / "site"
        ws.mkdir()
        _make_saved_session(ws, "conv-1", name="site-host")
        monkeypatch.setattr(starred, "conf", {"openai": {"fast": {"model": "m"}}})

        entry = {
            "workspace": str(ws),
            "conversation_id": "conv-1",
            "name": "site-host",
            "model": "removed-alias",
            "persona": "coder",
            "reasoning_effort": "low",
        }
        name, launch_ws, options = starred.build_resume_launch(entry)
        assert name == "site-host"
        assert launch_ws == str(ws.resolve())
        assert options["resume"] == "conv-1"
        assert options["model"] == ""
        assert options["reasoning_effort"] == "low"

        # Explicit overrides win over cached values.
        _, _, overridden = starred.build_resume_launch(
            entry, overrides={"model": "fast", "reasoning_effort": "high"}
        )
        assert overridden["model"] == "fast"
        assert overridden["reasoning_effort"] == "high"

        # Missing disk history raises StarredError.
        with pytest.raises(starred.StarredError, match="saved history not found"):
            starred.build_resume_launch({
                "workspace": str(tmp_path / "gone"),
                "conversation_id": "conv-missing",
                "name": "gone",
            })


class _DummyConsole:
    def __init__(self):
        self.messages: list[tuple[str, str]] = []

    def system(self, text: str) -> None:
        self.messages.append(("system", text))

    def warn(self, text: str) -> None:
        self.messages.append(("warn", text))

    def error(self, text: str) -> None:
        self.messages.append(("error", text))


class _DummyAgent(AgentCommandsMixin):
    def __init__(self, work_dir: Path):
        self.work_dir = str(work_dir)
        self._session_id = "conv-live"
        self.session_name = "my-service"
        self.model_alias = "fast"
        self.persona = SimpleNamespace(name="coder")
        self.reasoning_effort = "medium"
        self.console = _DummyConsole()


class TestSlashStarCommand:
    def test_toggle_on_off_and_validation(self, tmp_path):
        ws = tmp_path / "svc"
        ws.mkdir()
        agent = _DummyAgent(ws)

        assert agent.is_instant_command("/star") is True
        assert agent.is_instant_command("/star off") is True

        agent._dispatch_command("/star")
        assert starred.is_starred(ws, "conv-live") is True
        assert starred.list_starred()[0]["name"] == "my-service"

        agent._dispatch_command("/star")
        assert starred.is_starred(ws, "conv-live") is False

        agent._dispatch_command("/star on")
        assert starred.is_starred(ws, "conv-live") is True

        agent._dispatch_command("/star off")
        assert starred.is_starred(ws, "conv-live") is False

        agent._dispatch_command("/star invalid")
        assert agent.console.messages[-1] == ("warn", "Usage: /star [on|off]")


class TestStarredCLI:
    def test_parser_supports_star_commands(self):
        parser = cli.build_parser()
        assert parser.parse_args(["list", "--starred"]).starred is True
        assert parser.parse_args(["ls", "--starred"]).starred is True
        assert parser.parse_args(["r", "--starred", "my-site"]).starred is True
        assert parser.parse_args(["r", "--starred", "my-site"]).session == "my-site"
        assert parser.parse_args(["star", "my-site"]).session == "my-site"
        assert parser.parse_args(["unstar", "my-site"]).session == "my-site"
        assert cli._normalize_invocation(["star", "a"]) == ["star", "a"]
        assert cli._normalize_invocation(["unstar"]) == ["unstar"]

    def test_resume_falls_back_to_starred_across_workspaces(self, tmp_path, monkeypatch):
        ws = tmp_path / "web-app"
        ws.mkdir()
        _make_saved_session(ws, "conv-web", name="web-app")
        starred.star_session(workspace=ws, conversation_id="conv-web", name="web-app")

        other_dir = tmp_path / "somewhere-else"
        other_dir.mkdir()
        monkeypatch.chdir(other_dir)
        monkeypatch.setattr("ene.live.list_records", lambda: [])

        started: list[tuple[str, str, dict]] = []
        attached: list[dict] = []

        def fake_start(*, name, workspace, options):
            started.append((name, workspace, options))
            return {"runtime_id": "rt-new", "name": name, "workspace": workspace}

        monkeypatch.setattr("ene.live.start_session", fake_start)
        monkeypatch.setattr(cli, "_attach_live", lambda rec: attached.append(rec))

        # Both explicit `ene r --starred` and implicit `ene r web-app` resume from ws.
        cli.main(["r", "--starred", "web-app"])
        assert len(started) == 1
        assert started[0][1] == str(ws.resolve())
        assert started[0][2]["resume"] == "conv-web"
        assert attached[-1]["runtime_id"] == "rt-new"

        cli.main(["r", "web-app"])
        assert len(started) == 2
        assert started[1][1] == str(ws.resolve())

    def test_resume_starred_attaches_when_already_live(self, tmp_path, monkeypatch):
        ws = tmp_path / "web-app"
        ws.mkdir()
        _make_saved_session(ws, "conv-web", name="web-app")
        starred.star_session(workspace=ws, conversation_id="conv-web", name="web-app")

        live_record = {
            "runtime_id": "rt-live",
            "name": "web-app",
            "workspace": str(ws.resolve()),
            "conversation_id": "conv-web",
            "status": "ready",
        }
        monkeypatch.setattr("ene.live.list_records", lambda: [live_record])

        attached: list[dict] = []
        monkeypatch.setattr(cli, "_attach_live", lambda rec: attached.append(rec))
        monkeypatch.setattr(
            "ene.live.start_session",
            lambda **kw: (_ for _ in ()).throw(AssertionError("should attach instead of starting")),
        )

        cli.main(["r", "--starred", "web-app"])
        assert attached == [live_record]

    def test_cli_star_unstar_and_list_starred(self, tmp_path, monkeypatch, capsys):
        ws = tmp_path / "proj"
        ws.mkdir()
        _make_saved_session(ws, "conv-1", name="demo")
        record = {
            "runtime_id": "rt-1",
            "name": "demo",
            "workspace": str(ws.resolve()),
            "conversation_id": "conv-1",
            "model": "fast",
            "status": "ready",
            "options": {"model": "fast", "persona": "coder"},
        }
        monkeypatch.setattr("ene.live.resolve", lambda ident, fuzzy_name=False: record)
        monkeypatch.setattr("ene.live.list_records", lambda: [])

        cli.main(["star", "demo"])
        assert starred.is_starred(ws, "conv-1") is True

        cli.main(["list", "--starred"])
        out = capsys.readouterr().out
        assert "demo" in out
        assert "stopped" in out

        cli.main(["unstar", "demo"])
        assert starred.is_starred(ws, "conv-1") is False


class TestHubStarredAPI:
    def test_hub_star_unstar_list_and_resume(self, tmp_path, monkeypatch):
        pytest.importorskip("fastapi")
        pytest.importorskip("uvicorn")
        from fastapi.testclient import TestClient

        from ene.hub import server as hub_module
        from ene.hub.server import Hub, RemoteSession

        monkeypatch.setattr(hub_module, "HUB_ORDER_PATH", tmp_path / "hub-order.json")

        ws = tmp_path / "site"
        ws.mkdir()
        _make_saved_session(ws, "conv-site", name="site-srv", prompt="host site")

        hub = Hub(token="secret-token")
        hub._records = [{
            "runtime_id": "rt-live",
            "name": "site-srv",
            "workspace": str(ws.resolve()),
            "conversation_id": "conv-site",
            "model": "fast",
            "status": "ready",
            "attached": True,
            "attached_by": "terminal",
            "options": {"model": "fast"},
        }]
        monkeypatch.setattr(hub_module, "list_records", lambda: list(hub._records))

        with TestClient(hub.app) as client:
            login = client.post("/api/login", json={"token": "secret-token"})
            assert login.status_code == 200
            csrf = login.json()["csrf"]
            headers = {"x-csrf-token": csrf}

            # Star the live (terminal-owned) session.
            res = client.post("/api/starred", json={"runtime_id": "rt-live"}, headers=headers)
            assert res.status_code == 200
            body = res.json()
            assert body["sessions"][0]["starred"] is True
            # Live starred sessions are NOT duplicated in the stopped `starred` list.
            assert body["starred"] == []

            # Simulate the session stopping (killed / rebooted).
            hub._records = []
            hub.refresh_records()
            listed = client.get("/api/sessions")
            assert listed.status_code == 200
            assert listed.json()["sessions"] == []
            assert len(listed.json()["starred"]) == 1
            stopped = listed.json()["starred"][0]
            assert stopped["name"] == "site-srv"
            assert stopped["workspace"] == str(ws.resolve())
            assert stopped["available"] is True

            # Control WebSocket sends both sessions and stopped starred sessions.
            with client.websocket_connect(
                "/api/ws", headers={"origin": "http://testserver"}
            ) as ws_conn:
                frame = ws_conn.receive_json()
                assert frame["type"] == "sessions"
                assert len(frame["starred"]) == 1
                assert frame["starred"][0]["conversation_id"] == "conv-site"

            # Resume via /api/starred/resume starts and attaches the session.
            monkeypatch.setattr(hub_module, "find_conversation", lambda _ws, _cid: None)
            monkeypatch.setattr(
                hub_module,
                "start_session",
                lambda *, name, workspace, options: {
                    "runtime_id": "rt-resumed",
                    "name": name,
                    "workspace": workspace,
                    "conversation_id": options["resume"],
                },
            )
            fake_session = RemoteSession(
                "rt-resumed",
                {
                    "title": "site-srv",
                    "name": "site-srv",
                    "cwd": str(ws.resolve()),
                    "model": "fast",
                    "conversation_id": "conv-site",
                    "preview": "host site",
                },
            )
            monkeypatch.setattr(hub, "attach_session", lambda _rid: fake_session)
            monkeypatch.setattr(hub, "warm_path_index", lambda _s: None)

            resumed = client.post(
                "/api/starred/resume",
                json={"workspace": str(ws), "conversation_id": "conv-site"},
                headers=headers,
            )
            assert resumed.status_code == 200
            assert resumed.json()["session"]["id"] == "rt-resumed"
            assert resumed.json()["session"]["starred"] is True

            # Unstar removes it from the index.
            removed = client.post(
                "/api/starred/remove",
                json={"workspace": str(ws), "conversation_id": "conv-site"},
                headers=headers,
            )
            assert removed.status_code == 200
            assert removed.json()["starred"] == []
            assert starred.list_starred() == []
