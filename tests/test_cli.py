"""Tests for CLI model configuration."""

import pytest
from rich import box

from ene.config import conf
from ene import cli
from ene.backend.sessions import _session_choice_labels
from ene.cli import Args, get_agent


@pytest.fixture(autouse=True)
def private_live_registry(tmp_path, monkeypatch):
    # Even bare resume can check the live registry before consulting saved data.
    monkeypatch.setattr("ene.live.LIVE_DIR", tmp_path / "live")
    monkeypatch.setattr("ene.live.REGISTRY_LOCK", tmp_path / "live" / ".lock")


def test_output_tables_use_a_borderless_header_rule():
    table = cli._output_table("Live sessions")

    assert table.box == box.SIMPLE_HEAD
    assert table.pad_edge is False
    assert table.title_justify == "left"


def test_session_choices_align_counts_and_truncate_preview_to_width():
    labels = _session_choice_labels(
        [
            ("20260101_120000", 9, 2, "short"),
            ("20260102_120000", 123, 45, "a long preview that should be truncated"),
        ],
        55,
    )

    assert labels[0] == "20260101_120000  msgs:  9  rounds: 2  short"
    assert labels[1] == "20260102_120000  msgs:123  rounds:45  a long preview t…"
    assert all(len(label) <= 55 for label in labels)


@pytest.mark.parametrize("api_mode", ["chat_completions", "responses"])
def test_get_agent_passes_token_limits(monkeypatch, api_mode):
    monkeypatch.delitem(conf, "recap_model", raising=False)
    monkeypatch.delitem(conf, "summary_model", raising=False)
    created = []

    class FakeAgent:
        def __init__(self, **kwargs):
            created.append(kwargs)

    monkeypatch.setitem(conf, "openai", {
        "test": {
            "model": "test-model",
            "api": api_mode,
            "api_key": "key",
            "base_url": "url",
            "context_length": 200_000,
            "max_output_tokens": 16_000,
        }
    })
    monkeypatch.setattr("ene.cli.LLMAgent", FakeAgent)

    agent = get_agent(Args(model="test"))

    assert agent is not None
    assert created[0]["provider_name"] == "openai"
    assert created[0]["api"] == api_mode
    assert created[0]["context_length"] == 200_000
    assert created[0]["max_output_tokens"] == 16_000


def test_get_agent_accepts_configured_recap_alias(monkeypatch):
    monkeypatch.delitem(conf, "summary_model", raising=False)
    created = []

    class FakeAgent:
        def __init__(self, **kwargs):
            created.append(kwargs)

    monkeypatch.setitem(conf, "openai", {
        "main": {"model": "main-model"},
        "fast": {"model": "cheap-model"},
    })
    monkeypatch.setitem(conf, "recap_model", "fast")
    monkeypatch.setattr("ene.cli.LLMAgent", FakeAgent)

    agent = get_agent(Args(model="main"))

    assert agent is not None
    assert created[0]["model"] == "main-model"


def test_get_agent_rejects_invalid_recap_alias(monkeypatch):
    monkeypatch.setitem(conf, "openai", {"main": {"model": "main-model"}})
    monkeypatch.setitem(conf, "recap_model", "missing")

    assert get_agent(Args(model="main")) is None


def test_get_agent_accepts_configured_summary_alias(monkeypatch):
    monkeypatch.delitem(conf, "recap_model", raising=False)
    created = []

    class FakeAgent:
        def __init__(self, **kwargs):
            created.append(kwargs)

    monkeypatch.setitem(conf, "openai", {
        "main": {"model": "main-model"},
        "fast": {"model": "cheap-model"},
    })
    monkeypatch.setitem(conf, "summary_model", "fast")
    monkeypatch.setattr("ene.cli.LLMAgent", FakeAgent)

    agent = get_agent(Args(model="main"))

    assert agent is not None
    assert created[0]["model"] == "main-model"


def test_get_agent_rejects_invalid_summary_alias(monkeypatch):
    monkeypatch.delitem(conf, "recap_model", raising=False)
    monkeypatch.setitem(conf, "openai", {"main": {"model": "main-model"}})
    monkeypatch.setitem(conf, "summary_model", "missing")

    assert get_agent(Args(model="main")) is None


@pytest.mark.parametrize(
    ("options", "port"),
    [([], 8765), (["--port", "9000"], 9000)],
)
def test_hub_accepts_port_options(monkeypatch, options, port):
    hubs = []
    monkeypatch.setattr(cli, "cmd_hub", hubs.append)

    assert cli.main(["hub", *options]) == 0

    assert hubs[0].port == port


def test_hub_rejects_web_port_alias():
    with pytest.raises(SystemExit) as exc:
        cli.main(["hub", "--web-port", "9001"])

    assert exc.value.code == 2


def test_clean_accepts_entry_names(monkeypatch):
    cleaned = []
    monkeypatch.setattr(
        cli,
        "cmd_clean",
        lambda names, *, history, dry_run: cleaned.append((names, history, dry_run)),
    )

    assert cli.main(["clean", "pdf-cache", "sessions"]) == 0

    assert cleaned == [(["pdf-cache", "sessions"], False, False)]


def test_clean_accepts_history_flag(monkeypatch):
    cleaned = []
    monkeypatch.setattr(
        cli,
        "cmd_clean",
        lambda names, *, history, dry_run: cleaned.append((names, history, dry_run)),
    )

    assert cli.main(["clean", "--history", "--dry-run"]) == 0

    assert cleaned == [([], True, True)]


def test_clean_history_removes_sessions_and_disposable_entries(monkeypatch, tmp_path):
    sessions = tmp_path / ".ene" / "sessions"
    scratch = tmp_path / ".ene" / "scratch"
    sessions.mkdir(parents=True)
    scratch.mkdir()
    (sessions / "conversation.jsonl").write_text("history")
    (scratch / "notes.txt").write_text("temporary")
    cache = tmp_path / ".ene" / "cache"
    cache.mkdir()
    monkeypatch.chdir(tmp_path)

    cli.cmd_clean(history=True)

    assert not sessions.exists()
    assert scratch.exists()
    assert not cache.exists()


def test_clean_history_combines_with_selected_entries(monkeypatch, tmp_path):
    sessions = tmp_path / ".ene" / "sessions"
    scratch = tmp_path / ".ene" / "scratch"
    cache = tmp_path / ".ene" / "cache"
    sessions.mkdir(parents=True)
    scratch.mkdir()
    cache.mkdir()
    monkeypatch.chdir(tmp_path)

    cli.cmd_clean(["cache"], history=True)

    assert not sessions.exists()
    assert not cache.exists()
    assert scratch.exists()


def test_status_and_default_preview_agree(monkeypatch, tmp_path):
    monkeypatch.chdir(tmp_path)
    root = tmp_path / ".ene"
    for name in ("cache", "pdf-cache", "scratch", "custom"):
        (root / name).mkdir(parents=True)
    (root / "pdf-cache" / ".git").mkdir()
    tables, messages = [], []
    monkeypatch.setattr(cli.AgentConsole, "table", lambda self, table: tables.append(table))
    monkeypatch.setattr(cli.AgentConsole, "system", lambda self, text: messages.append(text))

    assert cli.main(["status"]) == 0
    columns = tables[0].columns
    flags = dict(zip(columns[0].cells, columns[-1].cells))
    assert flags["cache"] == "yes"
    assert all(flags[name] == "no" for name in ("pdf-cache", "scratch", "custom"))
    assert cli.main(["clean", "--dry-run"]) == 0
    assert "(cache)" in messages[-1]
    assert (root / "cache").exists()


def test_clean_dry_run_is_read_only_and_matches_selection(monkeypatch, tmp_path, capsys):
    monkeypatch.chdir(tmp_path)
    root = tmp_path / ".ene"
    assert cli.main(["clean", "--dry-run"]) == 0
    assert not root.exists()

    root.mkdir()
    (root / ".gitignore").write_text("custom")
    for name in ("cache", "scratch", "sessions"):
        (root / name).mkdir()
    assert cli.main(["clean", "--dry-run", "--history", "scratch"]) == 0
    preview = " ".join(capsys.readouterr().out.split())
    assert "Would clean" in preview and "scratch, sessions" in preview
    assert (root / ".gitignore").read_text() == "custom"
    assert (root / "scratch").exists() and (root / "sessions").exists()

    assert cli.main(["clean", "--history", "scratch"]) == 0
    assert not (root / "scratch").exists() and not (root / "sessions").exists()
    assert (root / "cache").exists()


@pytest.mark.parametrize("name", ["worktrees", "scratch"])
def test_clean_rejects_entire_selection_for_worktrees(monkeypatch, tmp_path, capsys, name):
    monkeypatch.chdir(tmp_path)
    root = tmp_path / ".ene"
    (root / "cache").mkdir(parents=True)
    (root / "sessions").mkdir()
    checkout = root / name / "old" / "feature"
    checkout.mkdir(parents=True)
    if name == "scratch":
        (checkout / ".git").write_text("gitdir: /repo/.git/worktrees/feature\n")

    for flags in (["--dry-run"], []):
        assert cli.main(["clean", *flags, "--history", "cache", name]) == 1
        assert "git worktree" in " ".join(capsys.readouterr().out.split())
        assert checkout.exists() and (root / "cache").exists() and (root / "sessions").exists()


def test_bare_invocation_starts_unnamed_new_session(monkeypatch):
    chats = []
    monkeypatch.setattr(cli, "cmd_chat", chats.append)

    assert cli.main([]) == 0

    assert chats[0].name == ""
    assert chats[0].resume is None


def test_bare_name_and_options_start_named_new_session(monkeypatch):
    chats = []
    monkeypatch.setattr(cli, "cmd_chat", chats.append)

    assert cli.main(["fresh", "--model", "test", "--no-stream"]) == 0

    assert chats[0].name == "fresh"
    assert chats[0].model == "test"
    assert chats[0].stream is False


def test_explicit_new_accepts_optional_name(monkeypatch):
    chats = []
    monkeypatch.setattr(cli, "cmd_chat", chats.append)

    assert cli.main(["new", "fresh", "--persona", "reviewer"]) == 0

    assert chats[0].name == "fresh"
    assert chats[0].persona == "reviewer"


def test_resume_accepts_optional_session(monkeypatch):
    chats = []
    monkeypatch.setattr(cli, "cmd_chat", chats.append)

    assert cli.main(["resume", "abc123", "--model", "test"]) == 0
    assert cli.main(["resume"]) == 0

    assert chats[0].resume == "abc123"
    assert chats[0].model == "test"
    assert chats[1].resume == ""


def test_r_alias_resumes_session(monkeypatch):
    chats = []
    monkeypatch.setattr(cli, "cmd_chat", chats.append)

    assert cli.main(["r", "abc123", "--model", "test"]) == 0

    assert chats[0].resume == "abc123"
    assert chats[0].model == "test"


def test_attach_uses_fuzzy_name_resolution(monkeypatch):
    record = {"runtime_id": "runtime", "name": "test"}
    resolved = []
    attached = []

    def resolve(identifier, *, fuzzy_name=False):
        resolved.append((identifier, fuzzy_name))
        return record

    monkeypatch.setattr("ene.live.resolve", resolve)
    monkeypatch.setattr(cli, "_attach_live", attached.append)

    cli.cmd_attach("te")

    assert resolved == [("te", True)]
    assert attached == [record]


def test_attach_shows_all_ambiguous_matches(monkeypatch):
    errors = []
    attached = []
    monkeypatch.setattr("ene.live.list_records", lambda: [
        {"runtime_id": "first-id", "name": "test"},
        {"runtime_id": "second-id", "name": "team"},
    ])
    monkeypatch.setattr(cli.AgentConsole, "error", lambda self, msg: errors.append(msg))
    monkeypatch.setattr(cli, "_attach_live", attached.append)

    cli.cmd_attach("te")

    assert errors == [
        "Ambiguous live session: te\n"
        "Use a full runtime ID from these matches:\n  first-id\n  second-id"
    ]
    assert attached == []


@pytest.mark.parametrize("fuzzy", [False, True])
def test_live_duplicate_names_cannot_fall_through_to_a_unique_id_prefix(monkeypatch, fuzzy):
    from ene import live

    left = {"runtime_id": "c" * 32, "name": "abc"}
    right = {"runtime_id": "d" * 32, "name": "abc"}
    third = {"runtime_id": "abc" + "0" * 29, "name": left["runtime_id"]}
    monkeypatch.setattr(live, "list_records", lambda: [left, right, third])
    with pytest.raises(live.LiveError, match="Ambiguous") as exc:
        live.resolve("abc", fuzzy_name=fuzzy)
    assert all(r["runtime_id"] in str(exc.value) for r in (left, right))
    assert live.resolve(left["runtime_id"].upper(), fuzzy_name=fuzzy) is left
    assert live.resolve(third["runtime_id"][:8], fuzzy_name=fuzzy) is third
    monkeypatch.setattr(live, "list_records", lambda: [third])
    with pytest.raises(live.LiveError, match="not found"):
        live.resolve(left["runtime_id"], fuzzy_name=fuzzy)


def test_same_name_picker_rows_select_exact_record(monkeypatch):
    records = [{"runtime_id": c * 32, "name": "same", "status": "ready", "workspace": "/w"}
               for c in "ab"]
    monkeypatch.setattr("ene.live.list_records", lambda: records)

    def choose_second(_message, choices):
        assert records[0]["runtime_id"] in choices[0]
        assert records[1]["runtime_id"] in choices[1]
        return choices[1]

    console = cli.AgentConsole()
    monkeypatch.setattr(console, "select_terminal", choose_second)
    monkeypatch.setattr(console, "checkbox_terminal", lambda msg, choices: [choose_second(msg, choices)])
    assert cli._pick_live_record(console) is records[1]
    assert cli._pick_live_records_to_kill(console) == records[1:]


def test_star_does_not_fall_back_to_saved_session_on_ambiguous_live_name(monkeypatch):
    monkeypatch.setattr("ene.live.list_records", lambda: [
        {"runtime_id": c * 32, "name": "same"} for c in "ab"
    ])
    monkeypatch.setattr("ene.session_store.saved_session_summaries", lambda: pytest.fail("wrong namespace"))
    errors = []
    monkeypatch.setattr(cli.AgentConsole, "error", lambda self, message: errors.append(message))
    cli.cmd_star("same")
    assert errors and "Ambiguous" in errors[0]


def test_star_unstar_reserve_runtime_ids_and_keep_historical_ids(tmp_path, monkeypatch):
    from ene import starred

    stale_id = "AB" * 16
    conversation = "20261227_113045"
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(starred, "STARRED_PATH", tmp_path / "starred.json")
    monkeypatch.setattr("ene.session_store.saved_session_summaries", lambda: [
        {"id": conversation, "name": stale_id},
    ])
    errors = []
    monkeypatch.setattr(cli.AgentConsole, "error", lambda self, message: errors.append(message))

    cli.cmd_star(stale_id)
    assert not starred.is_starred(tmp_path, conversation)
    cli.cmd_star(conversation)
    assert starred.is_starred(tmp_path, conversation)
    cli.cmd_unstar(stale_id)
    assert starred.is_starred(tmp_path, conversation)
    cli.cmd_unstar(conversation)
    assert not starred.is_starred(tmp_path, conversation)
    assert len(errors) == 2 and all("Live session not found" in msg for msg in errors)


def test_unstar_full_live_id_cannot_match_another_starred_name(monkeypatch):
    record = {"runtime_id": "a" * 32, "name": "worker", "workspace": "/w", "conversation_id": "one"}
    monkeypatch.setattr("ene.live.list_records", lambda: [record])
    monkeypatch.setattr("ene.starred.describe_starred", lambda **_: [
        {"name": record["runtime_id"], "workspace": "/w", "conversation_id": "two"},
    ])
    removed = []
    monkeypatch.setattr("ene.starred.unstar_session", lambda w, c: removed.append((w, c)) or True)
    cli.cmd_unstar(record["runtime_id"])
    assert removed == [("/w", "one")]


def test_attach_switches_to_record_selected_before_detach(monkeypatch):
    current = {"runtime_id": "current"}
    other = {"runtime_id": "other"}
    attached = []
    startup_flags = []

    class Terminal:
        def __init__(self, record, *, switch_picker, new_session):
            attached.append(record)
            self.switch_record = None
            self.switch_picker = switch_picker
            self.new_session = new_session
            self.force_startup_panel = False

        def run(self):
            startup_flags.append(self.force_startup_panel)
            if len(attached) == 1:
                self.switch_record = self.switch_picker()
                return "switch", ""
            return "detach", ""

    monkeypatch.setattr("ene.live_terminal.LiveTerminal", Terminal)
    monkeypatch.setattr(cli, "_pick_live_record", lambda *args, **kwargs: other)

    cli._attach_live(current)

    assert attached == [current, other]
    assert startup_flags == [False, True]


def test_live_picker_has_cancel_option(monkeypatch):
    record = {
        "runtime_id": "other",
        "workspace": "/tmp/project",
        "busy": False,
    }
    choices_seen = []
    monkeypatch.setattr("ene.live.list_records", lambda: [record])
    monkeypatch.setattr(
        cli.AgentConsole,
        "select_terminal",
        lambda self, message, choices: choices_seen.extend(choices) or choices[-1],
    )

    current = {
        "name": "current",
        "runtime_id": "current-id",
        "workspace": "/tmp/current-project",
        "busy": True,
    }
    selected = cli._pick_live_record(
        cli.AgentConsole(), allow_cancel=True, current_record=current
    )

    assert selected is None
    assert choices_seen[0] == "other   ✓ done           /tmp/project"
    assert choices_seen[-1] == "Cancel  stay in current"


def test_live_picker_prioritizes_recent_done_sessions(monkeypatch):
    records = [
        {
            "runtime_id": "worknew",
            "workspace": "/tmp/working-new",
            "busy": True,
            "state_changed_at": 50,
        },
        {
            "runtime_id": "done-old",
            "workspace": "/tmp/done-old",
            "busy": False,
            "needs_attention": True,
            "state_changed_at": 20,
        },
        {
            "runtime_id": "done-new",
            "workspace": "/tmp/done-new",
            "busy": False,
            "needs_attention": True,
            "background": 1,
            "state_changed_at": 40,
        },
        {
            "runtime_id": "waiting",
            "workspace": "/tmp/waiting",
            "busy": False,
            "needs_attention": False,
            "watchers": 2,
            "state_changed_at": 60,
        },
    ]
    choices_seen = []
    monkeypatch.setattr("ene.live.list_records", lambda: records)
    monkeypatch.setattr(
        cli.AgentConsole,
        "select_terminal",
        lambda self, message, choices: choices_seen.extend(choices) or choices[0],
    )

    selected = cli._pick_live_record(cli.AgentConsole())

    assert selected["runtime_id"] == "done-new"
    assert [choice.split()[0] for choice in choices_seen] == [
        "done-new", "done-old", "waiting", "worknew",
    ]
    assert "✓ done ⚙1" in choices_seen[0]
    assert "✓ done  " in choices_seen[1]
    assert "○ waiting ↻2" in choices_seen[2]
    assert "● working" in choices_seen[3]


@pytest.mark.parametrize("name", ["fresh", ""])
def test_attach_loop_starts_new_session(monkeypatch, name):
    first = {
        "runtime_id": "first",
        "workspace": "/tmp/project",
        "options": {"model": "test", "resume": "old"},
    }
    second = {"runtime_id": "second"}
    actions = iter([("new", name), ("detach", "")])
    started = []

    class Terminal:
        def __init__(self, record, *, switch_picker, new_session):
            self.record = record
            self.new_record = None
            self.new_session = new_session

        def run(self):
            action = next(actions)
            if action[0] == "new":
                self.new_record = self.new_session(action[1])
            return action

    monkeypatch.setattr("ene.live_terminal.LiveTerminal", Terminal)
    monkeypatch.setattr(
        "ene.live.start_session",
        lambda **kwargs: started.append(kwargs) or second,
    )

    cli._attach_live(first)

    assert started == [{
        "name": name,
        "workspace": "/tmp/project",
        "options": {"model": "test", "resume": None},
    }]


def test_attach_accepts_no_identifier(monkeypatch):
    attached = []
    monkeypatch.setattr(cli, "cmd_attach", attached.append)

    assert cli.main(["attach"]) == 0
    assert attached == [None]


def test_attach_short_alias(monkeypatch):
    attached = []
    monkeypatch.setattr(cli, "cmd_attach", attached.append)

    assert cli.main(["a", "agent"]) == 0
    assert attached == ["agent"]


def test_kill_short_alias_and_optional_identifier(monkeypatch):
    killed = []
    monkeypatch.setattr(cli, "cmd_kill", killed.append)

    assert cli.main(["k", "agent"]) == 0
    assert cli.main(["kill"]) == 0
    assert killed == ["agent", None]


def test_interactive_kill_selects_multiple_ready_sessions(monkeypatch):
    records = [
        {"runtime_id": "one-id", "name": "one", "status": "ready", "workspace": "/one"},
        {"runtime_id": "two-id", "name": "two", "status": "ready", "workspace": "/two"},
        {"runtime_id": "starting", "name": "wait", "status": "starting"},
    ]
    killed = []
    messages = []
    monkeypatch.setattr("ene.live.list_records", lambda: records)
    monkeypatch.setattr("ene.live.kill_session", killed.append)
    monkeypatch.setattr(
        cli.AgentConsole,
        "checkbox_terminal",
        lambda self, message, choices: choices,
    )
    monkeypatch.setattr(cli.AgentConsole, "system", lambda self, text: messages.append(text))

    cli.cmd_kill(None)

    assert killed == records[:2]
    assert messages == ["Killed session 'one'.", "Killed session 'two'."]


def test_interactive_kill_empty_selection_is_noop(monkeypatch):
    record = {"runtime_id": "one-id", "name": "one", "status": "ready"}
    monkeypatch.setattr("ene.live.list_records", lambda: [record])
    monkeypatch.setattr(cli.AgentConsole, "checkbox_terminal", lambda *args: [])
    monkeypatch.setattr(
        "ene.live.kill_session",
        lambda record: (_ for _ in ()).throw(AssertionError("must not kill")),
    )

    cli.cmd_kill(None)


def test_live_list_aliases(monkeypatch):
    listed = []
    monkeypatch.setattr(cli, "cmd_live_list", lambda: listed.append(True))

    for command in ("list", "ls", "l"):
        assert cli.main([command]) == 0

    assert listed == [True, True, True]


def test_models_lists_configured_models(monkeypatch):
    listed = []
    monkeypatch.setattr(cli, "cmd_models", lambda: listed.append(True))

    assert cli.main(["models"]) == 0
    assert listed == [True]


def test_live_picker_excludes_starting_sessions(monkeypatch):
    records = [{
        "runtime_id": "starting",
        "status": "starting",
        "workspace": "/tmp/project",
    }]
    monkeypatch.setattr("ene.live.list_records", lambda: records)
    messages = []
    monkeypatch.setattr(cli.AgentConsole, "system", lambda self, text: messages.append(text))

    assert cli._pick_live_record(cli.AgentConsole()) is None
    assert messages == ["No detached live sessions available."]


def test_live_list_shows_starting_state(monkeypatch):
    records = [{
        "name": "agent",
        "runtime_id": "123456789",
        "status": "starting",
        "attached": False,
        "busy": False,
        "model": "model",
        "conversation_id": "",
        "workspace": "/tmp/project",
    }]
    tables = []
    monkeypatch.setattr("ene.live.list_records", lambda: records)
    monkeypatch.setattr(cli.AgentConsole, "table", lambda self, table: tables.append(table))

    cli.cmd_live_list()

    assert str(tables[0].columns[2]._cells[0]) == "… starting"


def test_live_list_only_lists(monkeypatch):
    records = [{
        "name": "agent",
        "runtime_id": "123456789",
        "attached": False,
        "busy": False,
        "model": "model",
        "conversation_id": "conversation",
        "workspace": "/tmp/project",
    }]
    tables = []
    monkeypatch.setattr("ene.live.list_records", lambda: records)
    monkeypatch.setattr(cli.AgentConsole, "table", lambda self, table: tables.append(table))
    monkeypatch.setattr(
        cli.AgentConsole,
        "select_terminal",
        lambda *args, **kwargs: (_ for _ in ()).throw(AssertionError("must not prompt")),
    )

    cli.cmd_live_list()

    assert len(tables) == 1
    assert str(tables[0].columns[2]._cells[0]) == "✓ done"


def test_live_list_shows_an_attached_session_waiting_on_a_question(monkeypatch):
    records = [{
        "name": "agent", "runtime_id": "123456789", "attached": True,
        "attached_by": "web", "busy": True, "awaiting_input": True,
        "model": "model", "conversation_id": "c", "workspace": "/tmp/project",
    }]
    tables = []
    monkeypatch.setattr("ene.live.list_records", lambda: records)
    monkeypatch.setattr(cli.AgentConsole, "table", lambda self, table: tables.append(table))

    cli.cmd_live_list()

    assert str(tables[0].columns[2]._cells[0]) == "? needs answer · attached (web)"


def test_lib_dispatches_remaining_arguments(monkeypatch):
    received = []
    monkeypatch.setattr("ene.library_cli.main", lambda argv: received.append(argv) or 7)

    assert cli.main(["lib", "list", "--local"]) == 7
    assert received == [["list", "--local"]]


def test_notify_sends_text_or_stdin_to_resolved_session(monkeypatch):
    import io
    from ene import live

    sent = []
    monkeypatch.setattr(live, "resolve", lambda identifier: {"runtime_id": identifier})
    monkeypatch.setattr(
        live, "notify_session",
        lambda record, text, source: sent.append((record["runtime_id"], text, source)),
    )
    monkeypatch.setattr("sys.stdin", io.StringIO("from stdin\n"))

    assert cli.main(["notify", "agent", "build done", "--source", "ci"]) == 0
    assert cli.main(["notify", "agent"]) == 0
    assert sent == [("agent", "build done", "ci"), ("agent", "from stdin\n", "")]


def test_notify_reports_unknown_session(monkeypatch):
    from ene import live

    def missing(identifier):
        raise live.LiveError(f"Live session not found: {identifier}")

    monkeypatch.setattr(live, "resolve", missing)
    assert cli.main(["notify", "nobody", "hi"]) == 1
