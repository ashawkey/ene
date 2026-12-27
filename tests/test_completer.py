"""Tests for the terminal @-file fuzzy completer (AtFileCompleter).

Focus: correctness of the cached candidate index + fzf-style fuzzy match,
and that bulky / hidden directories stay out of results (git-sourced when
available, pruned filesystem walk otherwise).
"""

import os
import shutil
import threading
from collections import deque
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
from prompt_toolkit.buffer import Buffer, CompletionState
from prompt_toolkit.completion import Completion
from prompt_toolkit.document import Document
from prompt_toolkit.keys import Keys

from ene.terminal import (
    AtFileCompleter,
    SessionKill,
    SessionSwitch,
    SlashCommandCompleter,
    TerminalInput,
)


class _Doc:
    def __init__(self, text: str):
        self.text_before_cursor = text


def _complete(comp, text: str) -> list[str]:
    return [c.text for c in comp.get_completions(_Doc(text), None)]


def test_slash_completion_supports_kebab_case_skills():
    comp = SlashCommandCompleter({
        "monitor-jobs": "Skill — Monitor jobs.",
        "model": "Switch model.",
    })

    assert _complete(comp, "/monitor-") == ["/monitor-jobs"]


def test_slash_completion_reads_live_command_catalog():
    commands = {"model": "Switch model."}
    comp = SlashCommandCompleter(commands)
    commands["monitor-jobs"] = "Skill — Monitor jobs."

    assert _complete(comp, "/monitor-") == ["/monitor-jobs"]


def _touch(path: str) -> None:
    os.makedirs(os.path.dirname(path), exist_ok=True)
    open(path, "w").close()


def _press_enter(buffer: Buffer) -> None:
    terminal = object.__new__(TerminalInput)
    bindings = terminal._create_keybindings()
    handler = next(b.handler for b in bindings.bindings if b.keys == (Keys.ControlM,))
    handler(SimpleNamespace(current_buffer=buffer))


def test_markdown_lexer_does_not_reparse_from_start(monkeypatch):
    # PromptSession needs a real console; under pytest there is none on
    # Windows (NoConsoleScreenBufferError), so substitute the test output.
    from prompt_toolkit.output import DummyOutput

    import prompt_toolkit.output.defaults as pt_defaults

    monkeypatch.setattr(pt_defaults, "create_output", lambda *a, **k: DummyOutput())
    terminal = TerminalInput()
    lexer = terminal._session.app.layout.current_control.lexer.get_lexer()

    assert not lexer.sync_from_start()


def test_terminal_does_not_disable_cursor_position_reporting(monkeypatch):
    kwargs = {}

    class Session:
        def __init__(self, **session_kwargs):
            kwargs.update(session_kwargs)

    monkeypatch.setattr("ene.terminal.PromptSession", Session)
    TerminalInput()

    assert "output" not in kwargs


@pytest.mark.parametrize("busy", [False, True])
@pytest.mark.parametrize("text", ["draft\nprompt", "   "])
def test_ctrl_c_clears_draft_before_cancelling(busy, text):
    terminal = object.__new__(TerminalInput)
    terminal._busy = busy
    terminal._cancel = Mock()
    terminal._last_ctrl_c = 123.0
    terminal._system_message = Mock()
    bindings = terminal._create_keybindings()
    handler = next(b.handler for b in bindings.bindings if b.keys == (Keys.ControlC,))
    buffer = Buffer(document=Document(text, cursor_position=len(text)))
    app = Mock()
    event = SimpleNamespace(current_buffer=buffer, app=app)

    handler(event)

    assert buffer.text == ""
    assert buffer.cursor_position == 0
    assert terminal._last_ctrl_c == 0.0
    terminal._cancel.assert_not_called()
    terminal._system_message.assert_not_called()
    app.exit.assert_not_called()

    if busy:
        handler(event)  # Only the second press, with no draft, cancels the agent.
        terminal._cancel.assert_called_once_with()
        app.exit.assert_not_called()


def test_ctrl_c_exit_hint_uses_system_message(monkeypatch):
    system_message = Mock()
    terminal = object.__new__(TerminalInput)
    terminal._busy = False
    terminal._last_ctrl_c = 0.0
    terminal._system_message = system_message
    bindings = terminal._create_keybindings()
    handler = next(b.handler for b in bindings.bindings if b.keys == (Keys.ControlC,))
    monkeypatch.setattr("ene.terminal.run_in_terminal", lambda callback: callback())

    handler(SimpleNamespace(current_buffer=Buffer(), app=Mock()))

    system_message.assert_called_once_with("press Ctrl+C again to exit")


@pytest.mark.parametrize("persistent", [False, True])
@pytest.mark.parametrize("undo_keys", [
    (Keys.ControlZ,),
    (Keys.Escape, *"[122;9u"),
])
def test_undo_input_edits(persistent, undo_keys):
    terminal = object.__new__(TerminalInput)
    terminal._persistent = persistent
    bindings = terminal._create_keybindings()
    undo = next(b for b in bindings.bindings if b.keys == undo_keys)
    buffer = Buffer()
    event = SimpleNamespace(current_buffer=buffer)

    # Undo itself must not create another snapshot.
    assert not undo.save_before(event)
    undo.handler(event)
    assert buffer.text == ""

    buffer.save_to_undo_stack()
    buffer.insert_text("hello\nworld")
    buffer.save_to_undo_stack()
    buffer.delete_before_cursor(count=5)

    undo.handler(event)
    assert buffer.text == "hello\nworld"
    assert buffer.cursor_position == len(buffer.text)
    undo.handler(event)
    assert buffer.text == ""
    assert buffer.cursor_position == 0
    undo.handler(event)
    assert buffer.text == ""

    buffer.save_to_undo_stack()
    buffer.insert_text("new prompt")
    buffer.reset()
    undo.handler(event)
    assert buffer.text == ""  # A new prompt cannot restore a previous message.


def test_fork_draft_arriving_before_editor_opens_is_restored_once():
    from prompt_toolkit import PromptSession
    from prompt_toolkit.input import create_pipe_input
    from prompt_toolkit.output import DummyOutput

    terminal = object.__new__(TerminalInput)
    terminal._editor_drafts = deque(maxlen=1)
    terminal._message = "> "
    with create_pipe_input() as pipe:
        terminal._session = PromptSession(input=pipe, output=DummyOutput())
        terminal.restore_draft("selected prompt")
        pipe.send_text(" edited\r")
        assert terminal.prompt() == "selected prompt edited"
        pipe.send_text("next\r")
        assert terminal.prompt() == "next"


def test_undo_bindings_leave_history_search_unchanged(monkeypatch):
    terminal = object.__new__(TerminalInput)
    bindings = terminal._create_keybindings()
    keys = {
        (Keys.ControlZ,), (Keys.Escape, *"[122;9u"),
    }
    layout = SimpleNamespace(is_searching=False)
    monkeypatch.setattr(
        "prompt_toolkit.filters.app.get_app", lambda: SimpleNamespace(layout=layout)
    )
    for binding in bindings.bindings:
        if binding.keys in keys:
            assert binding.filter()
            layout.is_searching = True
            assert not binding.filter()
            layout.is_searching = False


@pytest.mark.parametrize("persistent", [False, True])
def test_no_redo_bindings_override_history_search(persistent):
    terminal = object.__new__(TerminalInput)
    terminal._persistent = persistent
    bindings = terminal._create_keybindings()

    assert not any(b.keys in {
        (Keys.ControlR,), (Keys.Escape, *"[114;9u"),
    } for b in bindings.bindings)
    if persistent:
        binding = next(b for b in bindings.bindings if b.keys == (Keys.ControlS,))
        app = Mock()
        binding.handler(SimpleNamespace(app=app))
        app.exit.assert_called_once_with(exception=SessionSwitch)


@pytest.mark.parametrize("undo", ["\x1a", "\x1b[122;9u"])
def test_undo_terminal_sequences(undo):
    import asyncio

    from prompt_toolkit import PromptSession
    from prompt_toolkit.input import create_pipe_input
    from prompt_toolkit.output import DummyOutput

    async def run():
        terminal = object.__new__(TerminalInput)
        terminal._busy = False
        with create_pipe_input() as pipe:
            session = PromptSession(
                input=pipe, output=DummyOutput(),
                key_bindings=terminal._create_keybindings(),
            )
            # Undo a paste and replace it. This checks actual parsing and
            # dispatch, not just direct handler calls.
            pipe.send_text("\x1b[200~discard\x1b[201~" + undo)
            pipe.send_text("\x1b[200~hello\nworld\x1b[201~\r")
            return await asyncio.wait_for(session.prompt_async(), timeout=5)

    assert asyncio.run(run()) == "hello\nworld"


def test_ctrl_k_kills_persistent_session():
    terminal = object.__new__(TerminalInput)
    terminal._persistent = True
    bindings = terminal._create_keybindings()
    handler = next(b.handler for b in bindings.bindings if b.keys == (Keys.ControlK,))
    app = Mock()

    handler(SimpleNamespace(app=app))

    app.exit.assert_called_once_with(exception=SessionKill)


def test_ctrl_k_keeps_default_behavior_outside_persistent_session():
    terminal = object.__new__(TerminalInput)
    terminal._persistent = False
    bindings = terminal._create_keybindings()

    assert not any(b.keys == (Keys.ControlK,) for b in bindings.bindings)


def _message_terminal(*, pending=None, status=None):
    terminal = object.__new__(TerminalInput)
    terminal._busy = True
    terminal._status = list(status or [])
    terminal._process_status = ""
    terminal._session_label = ""
    terminal._status_lock = threading.Lock()
    terminal._pending_text = lambda: pending
    terminal._prompt_label = "> "
    terminal._session = SimpleNamespace(app=SimpleNamespace(
        output=SimpleNamespace(
            get_size=lambda: SimpleNamespace(columns=80)
        )
    ))
    return terminal


def test_busy_prompt_shows_only_working_status_without_pending_message():
    terminal = _message_terminal()

    message = terminal._message()
    text = "".join(fragment for _, fragment in message)

    assert "Working..." in text
    assert "messages are queued" not in text
    assert "/commands run now" not in text
    assert "pending:" not in text
    assert "queue> " not in text
    assert ("class:separator.busy", "─" * 79) in message
    assert ("class:prompt.busy", "> ") in message


def test_multiline_process_status_is_appended_to_working_status():
    terminal = _message_terminal()
    terminal._process_status = (
        "1 process running · 2 finished\n"
        "└ 42 [review parser] (12 s) reading src/parse.py"
    )

    text = "".join(fragment for _, fragment in terminal._message())

    assert "Working... · 1 process running · 2 finished" in text
    assert "\n└ 42 [review parser] (12 s) reading src/parse.py\n" in text


def test_detailed_status_overrides_busy_fallback_and_shows_pending_message():
    terminal = _message_terminal(
        pending="follow up",
        status=[("class:status.text", "Authenticating...")],
    )

    text = "".join(fragment for _, fragment in terminal._message())

    assert "Authenticating..." in text
    assert "Working..." not in text
    assert "\npending: follow up · runs next\n" in text


def test_pending_message_uses_new_line_after_processes():
    terminal = _message_terminal(pending="follow up")
    terminal._process_status = (
        "1 process running · 0 finished\n"
        "└ 42 [review parser] (12 s) reading src/parse.py"
    )

    text = "".join(fragment for _, fragment in terminal._message())

    assert "reading src/parse.py\npending: follow up · runs next\n" in text


def test_enter_applies_selected_completion():
    document = Document("@term")
    completions = [
        Completion("@other.py", start_position=-5),
        Completion("@ene/terminal.py", start_position=-5),
    ]
    buffer = Buffer(document=document)
    buffer.complete_state = CompletionState(document, completions, complete_index=1)
    buffer.go_to_completion(1)

    _press_enter(buffer)

    assert buffer.text == "@ene/terminal.py"
    assert buffer.complete_state is None


def test_enter_applies_first_completion_when_none_selected():
    document = Document("@term")
    completion = Completion("@ene/terminal.py", start_position=-5)
    buffer = Buffer(document=document)
    buffer.complete_state = CompletionState(document, [completion])

    _press_enter(buffer)

    assert buffer.text == "@ene/terminal.py"
    assert buffer.complete_state is None


def test_up_preserves_normal_multiline_navigation():
    terminal = object.__new__(TerminalInput)
    terminal._pending_text = lambda: "pending"
    terminal._edit_pending = Mock()
    bindings = terminal._create_keybindings()
    handler = next(b.handler for b in bindings.bindings if b.keys == (Keys.Up,))
    buffer = Buffer(document=Document("first\nsecond", cursor_position=12))

    handler(SimpleNamespace(current_buffer=buffer, arg=1))

    assert buffer.document.cursor_position_row == 0
    terminal._edit_pending.assert_not_called()


def test_up_with_empty_buffer_withdraws_pending_message():
    terminal = object.__new__(TerminalInput)
    terminal._pending_text = lambda: "pending"
    terminal._edit_pending = Mock(return_value="pending")
    bindings = terminal._create_keybindings()
    handler = next(b.handler for b in bindings.bindings if b.keys == (Keys.Up,))
    buffer = Buffer()

    handler(SimpleNamespace(current_buffer=buffer, arg=1))

    assert buffer.text == "pending"
    terminal._edit_pending.assert_called_once_with()


def _visual_event(buffer: Buffer, width: int = 10):
    class ProcessedLine:
        source_to_display = staticmethod(lambda col: col)
        display_to_source = staticmethod(lambda col: col)

    positions = {
        (0, col): (col // width, col % width)
        for col in range(len(buffer.text) + 1)
    }
    info = SimpleNamespace(_rowcol_to_yx=positions)
    control = SimpleNamespace(_last_get_processed_line=lambda row: ProcessedLine())
    layout = SimpleNamespace(
        current_control=control,
        current_window=SimpleNamespace(render_info=info),
    )
    return SimpleNamespace(
        current_buffer=buffer,
        arg=1,
        app=SimpleNamespace(layout=layout),
    )


def _terminal_binding(key):
    terminal = object.__new__(TerminalInput)
    terminal._pending_text = None
    terminal._edit_pending = None
    bindings = terminal._create_keybindings()
    return next(b.handler for b in bindings.bindings if b.keys == (key,))


def test_up_navigates_soft_wrapped_new_input_before_history():
    buffer = Buffer(document=Document("0123456789abcdefgh", cursor_position=15))

    _terminal_binding(Keys.Up)(_visual_event(buffer))

    assert buffer.cursor_position == 5


def test_down_navigates_soft_wrapped_new_input():
    buffer = Buffer(document=Document("0123456789abcdefgh", cursor_position=3))

    _terminal_binding(Keys.Down)(_visual_event(buffer))

    assert buffer.cursor_position == 13


def test_home_and_end_use_soft_wrapped_visual_line():
    home_buffer = Buffer(document=Document("0123456789abcdefgh", cursor_position=15))
    end_buffer = Buffer(document=Document("0123456789abcdefgh", cursor_position=3))

    _terminal_binding(Keys.Home)(_visual_event(home_buffer))
    _terminal_binding(Keys.End)(_visual_event(end_buffer))

    assert home_buffer.cursor_position == 10
    assert end_buffer.cursor_position == 10


def test_fuzzy_finds_nested_file(tmp_path):
    _touch(str(tmp_path / "src" / "a" / "b" / "widget.txt"))
    comp = AtFileCompleter(tmp_path)
    res = _complete(comp, "@widget")
    assert "@src/a/b/widget.txt" in res


def test_fuzzy_char_sequence_match(tmp_path):
    _touch(str(tmp_path / "pkg" / "dottedthing.txt"))
    comp = AtFileCompleter(tmp_path)
    # "dott" matches as a char-sequence / substring
    res = _complete(comp, "@dott")
    assert "@pkg/dottedthing.txt" in res


def test_fuzzy_path_match_continues_after_separator(tmp_path):
    _touch(str(tmp_path / "src" / "components" / "widget.txt"))
    comp = AtFileCompleter(tmp_path)

    assert "@src/components/" in _complete(comp, "@components/")
    assert "@src/components/widget.txt" in _complete(comp, "@components/widget")


def test_skip_dirs_are_pruned(tmp_path):
    _touch(str(tmp_path / "node_modules" / "pkg" / "index.js"))
    _touch(str(tmp_path / "src" / "index.js"))
    comp = AtFileCompleter(tmp_path)
    res = _complete(comp, "@index")
    assert "@src/index.js" in res
    assert not any("node_modules" in r for r in res)


def test_hidden_dirs_and_files_skipped(tmp_path):
    _touch(str(tmp_path / ".git" / "config"))
    _touch(str(tmp_path / ".secret_config"))
    comp = AtFileCompleter(tmp_path)
    res = _complete(comp, "@config")
    assert res == []


def test_results_are_capped(tmp_path):
    for i in range(100):
        _touch(str(tmp_path / "src" / f"match_{i}.py"))
    comp = AtFileCompleter(tmp_path)
    res = _complete(comp, "@match")
    assert len(res) == AtFileCompleter.MAX_COMPLETIONS


def test_index_is_cached_across_keystrokes(tmp_path):
    # After the first build, subsequent keystrokes reuse the cached index
    # rather than re-walking the filesystem.
    _touch(str(tmp_path / "src" / "widget.txt"))
    comp = AtFileCompleter(tmp_path)
    _complete(comp, "@w")
    built_at = comp._index_built_at
    assert built_at > 0.0
    _complete(comp, "@wi")
    assert comp._index_built_at == built_at  # not rebuilt


def test_candidate_cap_bounds_work(tmp_path):
    # Force a tiny candidate cap and a larger tree; index build terminates.
    comp = AtFileCompleter(tmp_path)
    comp._MAX_CANDIDATES = 50
    for i in range(500):
        _touch(str(tmp_path / "src" / f"m{i % 10}" / f"file{i}.py"))
    res = _complete(comp, "@file")
    assert isinstance(res, list)


def test_bare_at_lists_top_level(tmp_path):
    _touch(str(tmp_path / "readme.md"))
    os.makedirs(tmp_path / "src", exist_ok=True)
    comp = AtFileCompleter(tmp_path)
    res = _complete(comp, "@")
    assert "@readme.md" in res
    assert "@src/" in res


def test_no_at_yields_nothing(tmp_path):
    comp = AtFileCompleter(tmp_path)
    assert _complete(comp, "hello world") == []


def test_git_index_honors_gitignore(tmp_path):
    import subprocess

    if not shutil.which("git"):
        pytest.skip("git not available")
    subprocess.run(["git", "init", "-q"], cwd=tmp_path, check=True)
    _touch(str(tmp_path / "src" / "keep.py"))
    _touch(str(tmp_path / "build" / "ignored.py"))
    (tmp_path / ".gitignore").write_text("build/\n")

    comp = AtFileCompleter(tmp_path)
    # Untracked-but-not-ignored files are included via --others.
    res = _complete(comp, "@keep")
    assert "@src/keep.py" in res
    # Ignored files must not appear even though they exist on disk.
    res = _complete(comp, "@ignored")
    assert not any("ignored" in r for r in res)


def test_expired_index_is_served_while_rebuilding_in_background(tmp_path):
    _touch(str(tmp_path / "src" / "widget.txt"))
    comp = AtFileCompleter(tmp_path)
    assert "@src/widget.txt" in _complete(comp, "@widget")
    _touch(str(tmp_path / "src" / "gadget.txt"))
    comp._index_built_at -= comp._INDEX_TTL  # expire
    # The stale index answers immediately; the refresh runs off-thread.
    assert _complete(comp, "@gadget") == []
    comp._refresh.join(timeout=5)
    assert "@src/gadget.txt" in _complete(comp, "@gadget")


def test_warm_builds_the_index_before_the_first_query(tmp_path):
    _touch(str(tmp_path / "widget.txt"))
    comp = AtFileCompleter(tmp_path)
    comp.warm()
    assert "@widget.txt" in _complete(comp, "@wid")


def test_narrowed_queries_rank_like_fresh_queries(tmp_path):
    for name in ("alpha_beta.py", "a/b/c.py", "abc.md", "x/abacus.txt", "ab_c/readme"):
        _touch(str(tmp_path / name))
    typed = AtFileCompleter(tmp_path)
    for size in range(1, 4):
        query = "abc"[:size]
        fresh = AtFileCompleter(tmp_path)
        assert typed.find(query) == fresh.find(query)
    # Deleting a character restarts from the whole index.
    assert typed.find("ab") == AtFileCompleter(tmp_path).find("ab")


def test_unfinished_plan_gets_its_own_status_line():
    terminal = _message_terminal()
    terminal._session = SimpleNamespace(app=SimpleNamespace(
        is_running=False, output=terminal._session.app.output,
    ))
    terminal.set_plan([
        {"step": "Read", "status": "completed"},
        {"step": "Write the fix " + "x" * 60, "status": "in_progress"},
    ])

    text = "".join(fragment for _, fragment in terminal._message())

    assert "\n☰ 1/2 · Write the fix " in text and "…" in text
    terminal.set_plan([{"step": "Read", "status": "completed"}])
    assert "☰" not in "".join(fragment for _, fragment in terminal._message())
