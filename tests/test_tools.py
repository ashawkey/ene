"""Tests for core file, glob, grep, and process tools."""

import base64
import os
import shlex
import shutil
import subprocess
import sys
import threading
import time
import tracemalloc
import types
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest

import ene.tools as tools
import ene.tools.commands as command_tools
import ene.tools.search as search_tools
import ene.tools.web as web_tools
from ene.bundled_skills.browser import tools as browser_tools
from ene.tools.process_manager import format_process_status, process_status_snapshot
from ene.tools import (
    ToolExecutor,
    _human_size,
    apply_edit,
    find_match,
    describe_tool_output,
    format_tool_result,
    result_text_failed,
)
from ene.utils.io import CancellationToken, EventHub, InputBroker
from ene.utils.process import (
    decode_output_text,
    windows_hidden_process_kwargs,
    windows_utf8_powershell_command,
    windows_utf8_process_env,
)
import ene.utils.process as process_utils


class _SilentConsole:
    def tool(self, *args, **kwargs):
        pass

    def print(self, *args, **kwargs):
        pass

    def warn(self, *args, **kwargs):
        pass

    @contextmanager
    def thinking(self, **kwargs):
        yield


def _executor_with_monitor(tmp_path):
    """Backward-compatible helper for an executor with core process tools."""
    return ToolExecutor(console=_SilentConsole(), work_dir=str(tmp_path))


def _executor_with_inbox(tmp_path):
    """Executor whose notifications land in a real broker."""
    te = ToolExecutor(console=_SilentConsole(), work_dir=str(tmp_path))
    broker = InputBroker(EventHub())
    te.inbox_sink = broker.post_event
    return te, broker


def _wait_until(predicate, timeout=10):
    deadline = time.monotonic() + timeout
    while not predicate():
        assert time.monotonic() < deadline, "condition not reached"
        time.sleep(0.01)


def _wait_for_exit(te, process_id, timeout=10):
    _wait_until(
        lambda: te.inspect_processes(process_id)["processes"][0]["status"] == "exited",
        timeout,
    )


def test_process_status_format():
    assert format_process_status(2, 2) == "2 running · 2 finished"
    assert format_process_status(1, 0) == "1 running · 0 finished"
    assert format_process_status(0, 4) == ""


def test_windows_utf8_subprocess_settings(monkeypatch):
    monkeypatch.setenv("PYTHONIOENCODING", "legacy")
    command = windows_utf8_powershell_command("Write-Output 'héllo 世界'")
    assert "[Console]::OutputEncoding = [System.Text.UTF8Encoding]::new($false)" in command
    assert "$OutputEncoding = [Console]::OutputEncoding" in command
    assert "Invoke-Expression $eneScript" in command
    assert "Write-Output 'héllo 世界'" not in command
    encoded = command.split("FromBase64String('", 1)[1].split("')", 1)[0]
    assert base64.b64decode(encoded).decode("utf-8") == "Write-Output 'héllo 世界'"
    env = windows_utf8_process_env()
    assert env["PYTHONIOENCODING"] == "utf-8"
    assert env["PYTHONUTF8"] == "1"


@pytest.mark.skipif(
    sys.platform != "win32", reason="PowerShell encoding is Windows-specific"
)
def test_windows_powershell_parser_errors_are_utf8():
    wrapped = windows_utf8_powershell_command("Write-Output ok && Write-Output no")
    result = subprocess.run(
        ["powershell", "-NoLogo", "-Command", wrapped],
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        check=False,
    )

    output = result.stdout.decode("utf-8")
    assert result.returncode != 0
    assert "&&" in output
    assert "\ufffd" not in output


def test_agent_process_env_injects_model_identity(monkeypatch):
    monkeypatch.setenv("PYTHONIOENCODING", "legacy")
    env = process_utils.agent_process_env("fast", "medium")
    if sys.platform == "win32":
        assert env["PYTHONIOENCODING"] == "utf-8"
        assert env["PYTHONUTF8"] == "1"
    assert env["ENE_MODEL_ALIAS"] == "fast"
    assert env["ENE_REASONING_EFFORT"] == "medium"
    bare = process_utils.agent_process_env()
    assert "ENE_MODEL_ALIAS" not in bare
    assert "ENE_REASONING_EFFORT" not in bare
    only_alias = process_utils.agent_process_env("fast")
    assert only_alias["ENE_MODEL_ALIAS"] == "fast"
    assert "ENE_REASONING_EFFORT" not in only_alias


def test_agent_process_env_names_ene_interpreter(monkeypatch):
    monkeypatch.setenv("ENE_PYTHON", "/stale/python")

    assert process_utils.agent_process_env()["ENE_PYTHON"] == sys.executable


def test_exec_command_injects_model_identity_env(tmp_path):
    te = ToolExecutor(
        console=_SilentConsole(), work_dir=str(tmp_path),
        model_alias="fast", reasoning_effort="medium",
    )
    res = te._exec_command(
        "python -c \"import os; print(os.environ.get('ENE_MODEL_ALIAS'), "
        "os.environ.get('ENE_REASONING_EFFORT'))\""
    )
    Path(res["_artifact_path"]).unlink(missing_ok=True)
    assert res["stdout"].replace("\r\n", "\n").strip() == "fast medium"


def test_exec_command_omits_model_identity_env_without_model(tmp_path):
    te = ToolExecutor(console=_SilentConsole(), work_dir=str(tmp_path))
    res = te._exec_command(
        "python -c \"import os; print(os.environ.get('ENE_MODEL_ALIAS'), "
        "os.environ.get('ENE_REASONING_EFFORT'))\""
    )
    Path(res["_artifact_path"]).unlink(missing_ok=True)
    assert res["stdout"].replace("\r\n", "\n").strip() == "None None"


def test_start_process_injects_model_identity_env(tmp_path):
    te = ToolExecutor(
        console=_SilentConsole(), work_dir=str(tmp_path),
        model_alias="fast", reasoning_effort="medium",
    )
    started = te.execute(
        "start_process",
        {"command": "python -c \"import os; print(os.environ.get('ENE_MODEL_ALIAS'), "
         "os.environ.get('ENE_REASONING_EFFORT'))\""},
    )
    try:
        _wait_for_exit(te, started["process_id"])
        process = te.inspect_processes(
            started["process_id"], log_tail_chars=200
        )["processes"][0]
        assert "fast medium" in process["log_tail"].replace("\r\n", "\n")
    finally:
        te.shutdown_processes()


def test_start_process_exports_event_file_and_reads_output_in_line_ranges(tmp_path):
    te = ToolExecutor(console=_SilentConsole(), work_dir=str(tmp_path))
    script = tmp_path / "emit.py"
    script.write_text(
        "import json, os\n"
        "path = os.environ['ENE_PROCESS_EVENTS']\n"
        "with open(path, 'a') as handle:\n"
        "    handle.write(json.dumps({'seq': 1, 'type': 'assistant_message', 'data': {'text': 'hi'}}) + '\\n')\n"
        "    handle.write('not json\\n')\n"
        "    handle.write('{\"seq\": 2')\n"
        "for index in range(200):\n"
        "    print(f'line {index:03d}')\n",
        encoding="utf-8",
    )
    started = te.execute("start_process", {"command": f"python {script.name}"})
    try:
        process_id = started["process_id"]
        _wait_for_exit(te, process_id)
        assert started["events_path"].endswith(".events.jsonl")

        snapshot = process_status_snapshot(*te.process_counts(), te.process_activity())
        item = snapshot["processes"][0]
        assert item["status"] == "exited" and item["exit_code"] == 0
        assert item["kind"] == "agent" and item["events_bytes"] > 0
        assert item["log_bytes"] == (tmp_path / started["log_path"]).stat().st_size

        # The events stream returns only complete, valid JSON objects.
        events = te.read_process_output(process_id, stream="events")
        assert [event["seq"] for event in events["events"]] == [1]
        assert events["end"] < events["size"]

        # A tail page starts at a line boundary, and an earlier page ends
        # exactly where it begins, so pages concatenate without a seam.
        tail = te.read_process_output(process_id, before=10_000_000, limit=100)
        assert tail["end"] == tail["size"]
        assert tail["text"].replace("\r\n", "\n").startswith("line ")
        earlier = te.read_process_output(process_id, before=tail["start"], limit=100)
        assert earlier["end"] == tail["start"]
        forward = te.read_process_output(process_id, offset=0, limit=50)
        assert forward["start"] == 0 and forward["end"] == 50
        resumed = te.read_process_output(process_id, offset=forward["end"])
        assert resumed["start"] == forward["end"]
        assert (forward["text"] + resumed["text"]).replace("\r\n", "\n") == "".join(
            f"line {i:03d}\n" for i in range(200)
        )

        assert not te.read_process_output("missing")["success"]
        assert not te.read_process_output(process_id, stream="other")["success"]
    finally:
        te.shutdown_processes()


def test_process_output_pages_stay_contiguous_across_long_lines(tmp_path):
    te = ToolExecutor(console=_SilentConsole(), work_dir=str(tmp_path))
    text = "hello\n" + "x" * 600_000 + "\nshort é\n"
    (tmp_path / "emit.py").write_text(
        f"import sys\nsys.stdout.buffer.write({text.encode()!r})\n", encoding="utf-8"
    )
    started = te.execute("start_process", {"command": "python emit.py"})
    try:
        process_id = started["process_id"]
        _wait_for_exit(te, process_id)
        page = te.read_process_output(process_id, before=10**9)
        pages = [page]
        while page["start"] > 0:
            page = te.read_process_output(process_id, before=page["start"])
            # Each earlier page ends exactly where the later one starts.
            assert page["end"] == pages[-1]["start"]
            pages.append(page)
        assert "".join(item["text"] for item in reversed(pages)) == text
        # Forward pages split mid-character never decode a broken character.
        cut = text.encode().index("é".encode()) + 1
        head = te.read_process_output(process_id, offset=cut - 4, limit=4)
        assert head["end"] == cut - 1 and head["text"] == "rt "
        tail = te.read_process_output(process_id, offset=head["end"])
        assert tail["text"] == "é\n"
    finally:
        te.shutdown_processes()


def test_process_output_includes_the_unfinished_line_of_a_running_process(tmp_path):
    te = ToolExecutor(console=_SilentConsole(), work_dir=str(tmp_path))
    (tmp_path / "progress.py").write_text(
        "import sys, time\n"
        "sys.stdout.write('10%\\r50%')\n"
        "sys.stdout.flush()\n"
        "time.sleep(60)\n",
        encoding="utf-8",
    )
    started = te.execute("start_process", {"command": "python progress.py"})
    try:
        process_id = started["process_id"]
        deadline = time.time() + 15
        page = {}
        while time.time() < deadline:
            page = te.read_process_output(process_id, before=10**9)
            if page["text"]:
                break
            time.sleep(0.05)
        assert page["status"] == "running"
        assert page["text"].replace("\r\n", "\n") == "10%\r50%"
        assert page["end"] == page["size"]
    finally:
        te.shutdown_processes()


def test_process_events_skip_a_line_longer_than_the_read_limit(tmp_path):
    te = ToolExecutor(console=_SilentConsole(), work_dir=str(tmp_path))
    (tmp_path / "emit.py").write_text(
        "import json, os\n"
        "with open(os.environ['ENE_PROCESS_EVENTS'], 'a') as handle:\n"
        "    handle.write(json.dumps({'seq': 1, 'type': 'debug', 'data': {'text': 'x' * 5000}}) + '\\n')\n"
        "    handle.write(json.dumps({'seq': 2, 'type': 'debug', 'data': {}}) + '\\n')\n",
        encoding="utf-8",
    )
    started = te.execute("start_process", {"command": "python emit.py"})
    try:
        process_id = started["process_id"]
        _wait_for_exit(te, process_id)
        skipped = te.read_process_output(process_id, stream="events", limit=1000)
        assert skipped["events"] == [] and skipped["end"] > 1000
        rest = te.read_process_output(process_id, stream="events", offset=skipped["end"])
        assert [event["seq"] for event in rest["events"]] == [2]
        assert rest["end"] == rest["size"]
    finally:
        te.shutdown_processes()


def test_agent_process_env_drops_an_inherited_event_file(monkeypatch):
    monkeypatch.setenv("ENE_PROCESS_EVENTS", "/tmp/outer.events.jsonl")
    from ene.utils.process import agent_process_env

    assert "ENE_PROCESS_EVENTS" not in agent_process_env()


def test_windows_hidden_process_kwargs():
    kwargs = windows_hidden_process_kwargs(
        subprocess.CREATE_NEW_PROCESS_GROUP if sys.platform == "win32" else 0
    )
    if sys.platform != "win32":
        assert kwargs == {}
        return
    assert kwargs["creationflags"] & subprocess.CREATE_NEW_PROCESS_GROUP
    assert kwargs["creationflags"] & subprocess.CREATE_NO_WINDOW
    startupinfo = kwargs["startupinfo"]
    assert startupinfo.dwFlags & subprocess.STARTF_USESHOWWINDOW
    assert startupinfo.wShowWindow == subprocess.SW_HIDE


def test_start_process_label_is_returned_and_used_for_descriptions(tmp_path):
    te = _executor_with_monitor(tmp_path)
    assert "label" in te.registry.get("start_process").schema["function"]["parameters"]["properties"]
    command = "python -c 'import time; time.sleep(30)'"
    started = te.execute(
        "start_process",
        {"command": command, "label": "  inspect   parser failures  "},
    )
    try:
        assert started["label"] == "inspect parser failures"
        inspected = te.inspect_processes(started["process_id"])["processes"][0]
        assert inspected["label"] == "inspect parser failures"
        assert tools.describe_tool_call(
            "start_process", {"command": command, "label": "inspect parser failures"}
        ) == 'start_process "inspect parser failures"'
        assert "inspect parser failures" in tools.describe_tool_output(
            "start_process", started
        )
        assert command not in tools.describe_tool_output("start_process", started)
    finally:
        te.shutdown_processes()


def test_start_process_rejects_empty_label(tmp_path):
    te = _executor_with_monitor(tmp_path)
    result = te.execute("start_process", {"command": "true", "label": "  "})
    assert result == {"error": "label must not be empty", "success": False}


def test_process_activity_lists_all_processes_with_last_line(tmp_path):
    te = _executor_with_monitor(tmp_path)
    plain = te.execute(
        "start_process",
        {"command": "python -u -c \"import time; print('worker'); time.sleep(30)\""},
    )
    labeled = te.execute(
        "start_process",
        {
            "command": "python -u -c \"import time; print('hello'); print('world'); time.sleep(30)\"",
            "label": "  review   parser  ",
        },
    )
    try:
        deadline = time.monotonic() + 5
        while True:
            activity = te.process_activity()
            lines = {item["process_id"]: item["last_line"] for item in activity}
            if lines.get(plain["process_id"]) == "worker" and lines.get(labeled["process_id"]) == "world":
                break
            assert time.monotonic() < deadline, "process logs did not reach expected lines"
            time.sleep(0.02)
        assert [item["process_id"] for item in activity] == ["1", "2"]
        assert plain["process_id"] == "1"
        assert labeled["process_id"] == "2"
        assert activity[1]["label"] == "review parser"
        assert activity[1]["status"] == "running"
        assert activity[1]["elapsed_seconds"] >= 0
        assert activity[1]["log_path"].endswith(".log")
    finally:
        te.shutdown_processes()


def test_format_process_status_shows_one_line_per_running_process():
    activity = [
        {
            "process_id": "1",
            "pid": 42,
            "label": "review parser",
            "status": "running",
            "elapsed_seconds": 12.9,
            "last_line": "\x1b[32mreading\x1b[0m src/parse.py\x00",
            "watching": True,
        },
        {
            "process_id": "2",
            "pid": 43,
            "label": "plan refactor",
            "status": "running",
            "elapsed_seconds": 3,
            "last_line": "",
        },
        {"process_id": "3", "pid": 44, "label": "done child", "status": "exited", "last_line": "stale line"},
    ]
    assert format_process_status(2, 1, activity) == (
        "2 running (↻1 ⚙1) · 1 finished\n"
        "├ ↻ 1 [review parser] (13s) reading src/parse.py\n"
        "└ ⚙ 2 [plan refactor] (3s)"
    )
    assert process_status_snapshot(2, 1, activity) == {
        "running": 2,
        "finished": 1,
        "processes": [
            {
                "process_id": "1",
                "label": "review parser",
                "command": "",
                "elapsed_seconds": 12.9,
                "last_line": "reading src/parse.py",
                "watching": True,
                "status": "running",
                "exit_code": None,
                "log_bytes": 0,
                "events_bytes": 0,
                "kind": "shell",
            },
            {
                "process_id": "2",
                "label": "plan refactor",
                "command": "",
                "elapsed_seconds": 3.0,
                "last_line": "",
                "watching": False,
                "status": "running",
                "exit_code": None,
                "log_bytes": 0,
                "events_bytes": 0,
                "kind": "shell",
            },
            {
                "process_id": "3",
                "label": "done child",
                "command": "",
                "elapsed_seconds": 0.0,
                "last_line": "stale line",
                "watching": False,
                "status": "exited",
                "exit_code": None,
                "log_bytes": 0,
                "events_bytes": 0,
                "kind": "shell",
            },
        ],
    }
    assert format_process_status(0, 3, activity) == ""


def test_process_status_snapshot_keeps_full_command_text():
    command = "source env.sh; srun --mem=64G \\\n  python train.py " + "--flag " * 100
    activity = [{"process_id": 1, "command": command, "status": "running"}]
    item = process_status_snapshot(1, 0, activity)["processes"][0]
    assert item["command"] == command.strip()
    assert item["label"] == " ".join(command.split())[:40]

    long = [{"process_id": 2, "command": "x" * 9000, "status": "running"}]
    assert process_status_snapshot(1, 0, long)["processes"][0]["command"] == "x" * 8000 + "…"


def test_format_process_status_converts_minutes_and_hours():
    activity = [
        {
            "process_id": "1",
            "pid": 42,
            "label": "minute job",
            "status": "running",
            "elapsed_seconds": 75,
            "last_line": "",
        },
        {
            "process_id": "2",
            "pid": 43,
            "label": "hour job",
            "status": "running",
            "elapsed_seconds": 3661,
            "last_line": "",
        },
    ]
    assert format_process_status(2, 0, activity) == (
        "2 running (⚙2) · 0 finished\n"
        "├ ⚙ 1 [minute job] (1m 15s)\n"
        "└ ⚙ 2 [hour job] (1h 01m 01s)"
    )


def test_native_tool_resource_cleanup(tmp_path):
    te = ToolExecutor(console=_SilentConsole(), work_dir=str(tmp_path))
    closed = []

    te.register_tool_resource("browser", lambda: closed.append("first"))
    te.register_tool_resource("browser", lambda: closed.append("second"))
    assert closed == ["first"]

    te.shutdown_tool_resources(clear=True)
    assert closed == ["first", "second"]
    assert te._tool_resource_cleanups == {}


def test_browser_connection_reused_for_same_cdp_server(monkeypatch, tmp_path):
    te = ToolExecutor(console=_SilentConsole(), work_dir=str(tmp_path))

    class Connection:
        endpoint = "ws://127.0.0.1:9222/devtools/browser/session-id"

    connection = Connection()
    te._browser_connection = connection
    monkeypatch.setattr(
        browser_tools,
        "_resolve_endpoint",
        lambda _: pytest.fail("same CDP server should reuse the existing connection"),
    )

    assert browser_tools._connection(te, "http://127.0.0.1:9222") is connection


class _NavigationConnection:
    """Fake CDP connection replaying readiness answers after Page.navigate."""

    endpoint = "ws://127.0.0.1:9222/devtools/browser/session-id"

    def __init__(self, states, *, loader_id=True):
        self.states = list(states)
        self.loader_id = loader_id
        self.sent = []

    def current_target(self):
        return {"targetId": "tab-1"}

    def session(self):
        return "session-1"

    def select(self, target_id):
        self.sent.append(("select", target_id))

    def send(self, method, params=None, session_id=None, timeout=15):
        self.sent.append((method, params))
        if method == "Target.createTarget":
            return {"targetId": "tab-2"}
        assert method == "Page.navigate"
        return {"frameId": "frame", **({"loaderId": "loader"} if self.loader_id else {})}

    def evaluate(self, expression, *, await_promise=False):
        if expression.startswith("window.__eneNavigation = "):
            return None  # Tagging the outgoing document.
        state = self.states.pop(0)
        if isinstance(state, Exception):
            raise state
        return state


def _browser_executor(tmp_path, connection):
    te = ToolExecutor(console=_SilentConsole(), work_dir=str(tmp_path))
    te._browser_connection = connection
    return te


def test_browser_open_waits_for_the_new_document_to_load(monkeypatch, tmp_path):
    monkeypatch.setattr(browser_tools.time, "sleep", lambda _: None)
    # Outgoing document, a torn-down context, then the new document loading.
    connection = _NavigationConnection(
        ["loading", RuntimeError("Uncaught"), "interactive", "complete"]
    )

    result = browser_tools.browser_open(
        _browser_executor(tmp_path, connection), "http://localhost:5173/"
    )

    assert result["ready_state"] == "complete"
    assert connection.states == []
    assert browser_tools._describe_open_output(result) == (
        "Navigated current tab: http://localhost:5173/"
    )


def test_browser_open_returns_last_state_when_load_times_out(monkeypatch, tmp_path):
    monkeypatch.setattr(browser_tools, "_LOAD_TIMEOUT_SECONDS", 0)
    connection = _NavigationConnection(["interactive"])

    result = browser_tools.browser_open(
        _browser_executor(tmp_path, connection), "http://localhost:5173/"
    )

    assert result["success"] and result["ready_state"] == "interactive"
    assert browser_tools._describe_open_output(result).endswith("(still loading)")


def test_browser_open_same_document_and_new_tab(tmp_path):
    fragment = _NavigationConnection(["complete"], loader_id=False)
    result = browser_tools.browser_open(_browser_executor(tmp_path, fragment), "#details")
    assert result["ready_state"] == "complete"

    tab = _NavigationConnection(["complete"])
    result = browser_tools.browser_open(
        _browser_executor(tmp_path, tab), "http://localhost:5173/", new_tab=True
    )
    assert result["tab_id"] == "tab-2" and result["ready_state"] == "complete"
    assert tab.sent[:2] == [
        ("Target.createTarget", {"url": "about:blank"}),
        ("select", "tab-2"),
    ]


# ----- apply_edit ----------------------------------------------------------

@pytest.fixture
def glob_tree(tmp_path):
    (tmp_path / "a.py").write_text("")
    (tmp_path / ".hidden.py").write_text("")
    (tmp_path / "note.txt").write_text("")
    (tmp_path / "!important").write_text("")
    (tmp_path / "ignored.py").write_text("")
    (tmp_path / ".gitignore").write_text("ignored.py\nignored/\n")
    (tmp_path / "src").mkdir()
    (tmp_path / "src" / "b.py").write_text("")
    (tmp_path / "src" / "nested-ignored.py").write_text("")
    (tmp_path / "src" / ".gitignore").write_text("nested-ignored.py\n")
    (tmp_path / "ignored").mkdir()
    (tmp_path / "ignored" / "c.py").write_text("")
    (tmp_path / "node_modules").mkdir()
    (tmp_path / "node_modules" / "d.py").write_text("")
    return tmp_path


def _assert_glob_semantics(te):
    def matches(pattern, **kwargs):
        # ripgrep returns OS-native separators (backslashes on Windows);
        # compare against canonical forward-slash paths.
        return [m.replace("\\", "/") for m in te._glob_files(pattern, **kwargs)["matches"]]

    assert matches("*.py") == [".hidden.py", "a.py", "src/b.py"]
    assert matches("src/**/*.py") == ["src/b.py"]
    assert matches("!important") == ["!important"]
    assert matches("*.py", recursive=False) == [".hidden.py", "a.py"]
    assert "ignored.py" in matches("*.py", include_ignored=True)
    assert "ignored/c.py" in matches("*.py", include_ignored=True)
    assert "node_modules/d.py" not in matches("*.py", include_ignored=True)
    assert not te._glob_files("**/*.py", recursive=False)["success"]


# ----- file / ls / glob / multi_edit tools --------------------------------


def test_glob_ripgrep_semantics(glob_tree):
    if not shutil.which("rg"):
        pytest.skip("ripgrep is not installed")
    _assert_glob_semantics(ToolExecutor(console=_SilentConsole(), work_dir=str(glob_tree)))


def test_search_tools_require_ripgrep(glob_tree, monkeypatch):
    monkeypatch.setattr(search_tools.shutil, "which", lambda _: None)
    te = ToolExecutor(console=_SilentConsole(), work_dir=str(glob_tree))
    assert "requires ripgrep" in te._glob_files("*.py")["error"]
    assert "requires ripgrep" in te._grep_files("x")["error"]


def test_ls_filters_locally_without_recursive_scan(glob_tree):
    result = ToolExecutor(console=_SilentConsole(), work_dir=str(glob_tree))._ls()
    assert result["success"]
    assert "src/" in result["content"]
    assert "ignored.py" not in result["content"]
    assert "ignored/" not in result["content"]
    assert "node_modules/" not in result["content"]


def test_glob_truncates_without_returning_extra_match(tmp_path, monkeypatch):
    for index in range(4):
        (tmp_path / f"{index}.txt").write_text("")
    monkeypatch.setattr(search_tools, "MAX_GLOB_RESULTS", 3)
    result = ToolExecutor(console=_SilentConsole(), work_dir=str(tmp_path))._glob_files("*.txt")
    assert result["success"] and result["truncated"]
    assert len(result["matches"]) == 3


def test_relative_paths_resolve_against_work_dir(tmp_path, monkeypatch):
    process_cwd = tmp_path / "cwd"
    work_dir = tmp_path / "work"
    process_cwd.mkdir()
    work_dir.mkdir()
    monkeypatch.chdir(process_cwd)
    te = ToolExecutor(console=_SilentConsole(), work_dir=str(work_dir))

    assert te._write_file("nested/a.txt", "one")["success"]
    assert (work_dir / "nested/a.txt").read_text() == "one"
    assert not (process_cwd / "nested/a.txt").exists()
    assert te._edit_file("nested/a.txt", "one", "two")["success"]
    assert te._multi_edit(
        "nested/a.txt", [{"old_text": "two", "new_text": "three"}]
    )["success"]
    assert te._read_file("nested/a.txt")["content"] == "three"
    assert "a.txt" in te._ls("nested")["content"]
    assert te._glob_files("*.txt", base_dir="nested")["count"] == 1
    assert te._grep_files("three", path="nested")["count"] == 1
    # exec_command runs via PowerShell on Windows, bash elsewhere.
    pwd = "(pwd).Path" if os.name == "nt" else "pwd"
    assert te._exec_command(pwd, cwd="nested")["stdout"].strip() == str(
        work_dir / "nested"
    )
    assert te._remove_file("nested/a.txt")["success"]
    assert not (work_dir / "nested/a.txt").exists()


def test_web_fetch_rejects_non_public_destinations():
    te = ToolExecutor(console=_SilentConsole())
    for url in (
        "file:///etc/passwd",
        "http://127.0.0.1/",
        "http://2130706433/",
        "http://[::1]/",
        "http://169.254.169.254/latest/meta-data/",
    ):
        result = te._web_fetch(url)
        assert not result["success"], url


def test_web_fetch_uses_shell_proxy(monkeypatch):
    class ProxyHandler(BaseHTTPRequestHandler):
        requested_path = ""

        def do_GET(self):
            type(self).requested_path = self.path
            body = b"<html><title>Proxy response</title><body>proxied</body></html>"
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, format, *args):
            pass

    for name in list(os.environ):
        if name.lower().endswith("_proxy"):
            monkeypatch.delenv(name)

    server = ThreadingHTTPServer(("127.0.0.1", 0), ProxyHandler)
    thread = threading.Thread(target=server.serve_forever)
    thread.start()
    try:
        monkeypatch.setenv("http_proxy", f"http://127.0.0.1:{server.server_port}")
        def unexpected_resolution(host, port):
            pytest.fail("proxy-routed target should not be resolved locally")

        monkeypatch.setattr(
            web_tools,
            "_resolve_public_addresses",
            unexpected_resolution,
        )

        result = ToolExecutor(console=_SilentConsole())._web_fetch(
            "http://example.test/page"
        )
    finally:
        server.shutdown()
        server.server_close()
        thread.join()

    assert result["success"]
    assert "proxied" in result["content"]
    assert ProxyHandler.requested_path == "http://example.test/page"


def test_web_fetch_proxy_still_rejects_private_literal_targets(monkeypatch):
    for name in list(os.environ):
        if name.lower().endswith("_proxy"):
            monkeypatch.delenv(name)
    monkeypatch.setenv("all_proxy", "http://127.0.0.1:1")

    executor = ToolExecutor(console=_SilentConsole())
    for url in (
        "http://127.0.0.1/",
        "http://2130706433/",
        "http://[::1]/",
        "http://localhost/",
    ):
        result = executor._web_fetch(url)
        assert not result["success"], url
        assert "non-public address" in result["error"]


def test_web_fetch_has_overall_timeout(monkeypatch):
    monkeypatch.setattr(web_tools, "WEB_FETCH_TIMEOUT_SECONDS", 0.05)
    executor = ToolExecutor(console=_SilentConsole())
    monkeypatch.setattr(
        executor,
        "_web_fetch_blocking",
        lambda url, stopped: stopped.wait(5),
    )

    started = time.monotonic()
    result = executor._web_fetch("https://example.com")

    assert time.monotonic() - started < 1
    assert not result["success"]
    assert "timed out after 0.05 seconds" in result["error"]


def test_web_fetch_honors_cancellation(monkeypatch):
    cancellation = CancellationToken(EventHub())
    operation_id = cancellation.begin("web fetch")
    executor = ToolExecutor(console=_SilentConsole(), cancellation=cancellation)
    monkeypatch.setattr(
        executor,
        "_web_fetch_blocking",
        lambda url, stopped: stopped.wait(5),
    )
    timer = threading.Timer(0.05, lambda: cancellation.cancel(operation_id))
    timer.start()
    try:
        started = time.monotonic()
        result = executor._web_fetch("https://example.com")
    finally:
        timer.cancel()

    assert time.monotonic() - started < 1
    assert not result["success"]
    assert result["interrupted"]


def test_web_fetch_proxy_selection_respects_fallbacks_and_no_proxy(monkeypatch):
    for name in list(os.environ):
        if name.lower().endswith("_proxy"):
            monkeypatch.delenv(name)

    monkeypatch.setenv("socks_proxy", "socks5://localhost:1080")
    assert (
        web_tools._proxy_for_url("https", "example.com", None)
        == "socks5://localhost:1080"
    )

    monkeypatch.setenv("all_proxy", "http://localhost:8888")
    assert (
        web_tools._proxy_for_url("https", "example.com", None)
        == "http://localhost:8888"
    )

    monkeypatch.setenv("https_proxy", "http://localhost:8080")
    assert (
        web_tools._proxy_for_url("https", "example.com", None)
        == "http://localhost:8080"
    )

    monkeypatch.setenv("no_proxy", ".example.com")
    assert web_tools._proxy_for_url("https", "www.example.com", None) is None


def test_read_image_returns_data_url(tmp_path):
    data = b"\x89PNG\r\n\x1a\n" + b"test"
    image = tmp_path / "image.png"
    image.write_bytes(data)
    te = ToolExecutor(console=_SilentConsole(), work_dir=str(tmp_path))

    result = te.execute("read_image", {"file": "image.png"})

    assert result["success"]
    assert result["mime_type"] == "image/png"
    assert result["path"] == str(image)
    assert result["image_url"] == (
        "data:image/png;base64," + base64.b64encode(data).decode("ascii")
    )


def test_read_image_rejects_oversized_file(tmp_path, monkeypatch):
    import ene.tools.files as files_mod

    monkeypatch.setattr(files_mod, "MAX_IMAGE_BYTES", 16)
    image = tmp_path / "big.png"
    image.write_bytes(b"\x89PNG\r\n\x1a\n" + b"x" * 64)
    te = ToolExecutor(console=_SilentConsole(), work_dir=str(tmp_path))

    result = te.execute("read_image", {"file": "big.png"})

    assert not result["success"]
    assert "too large" in result["error"]


def test_multi_edit_atomic_failure(tmp_path):
    f = tmp_path / "m.py"
    f.write_text("one\ntwo\n")
    te = ToolExecutor(work_dir=str(tmp_path))
    res = te._multi_edit(str(f), edits=[
        {"old_text": "one", "new_text": "1"},
        {"old_text": "MISSING", "new_text": "x"},
    ])
    assert not res["success"] and f.read_text() == "one\ntwo\n"


def test_exec_format_appends_status_without_labeling_output():
    text = format_tool_result({
        "success": False,
        "stdout": "ordinary output\nerror output\n",
        "exit_code": 1,
    })
    assert text == (
        "ordinary output\nerror output\n"
        "[exit_code: 1, interrupted: false, timed_out: false]"
    )
    assert result_text_failed(text)


def test_exec_command_merges_output_and_is_noninteractive(tmp_path):
    te = ToolExecutor(console=_SilentConsole(), work_dir=str(tmp_path))
    res = te._exec_command(
        "python -c \"import sys; print('out', flush=True); "
        "print('err', file=sys.stderr, flush=True); "
        "print('stdin=' + sys.stdin.read(), flush=True)\""
    )
    Path(res["_artifact_path"]).unlink(missing_ok=True)
    # Windows shells emit \r\n; normalize so the merged stream is comparable.
    assert res["stdout"].replace("\r\n", "\n") == "out\nerr\nstdin=\n"
    assert "stderr" not in res


def test_exec_command_decodes_utf8_when_windows_locale_is_legacy(tmp_path, monkeypatch):
    host_platform = sys.platform
    monkeypatch.setattr(command_tools.sys, "platform", "win32")
    monkeypatch.setattr(command_tools.locale, "getpreferredencoding", lambda: "cp1252")
    assert command_tools._command_output_encoding() == "utf-8"
    # Exercise the reader locally without entering the Windows launch branch.
    monkeypatch.setattr(command_tools.sys, "platform", host_platform)
    monkeypatch.setattr(command_tools, "_command_output_encoding", lambda: "utf-8")
    te = ToolExecutor(console=_SilentConsole(), work_dir=str(tmp_path))
    command = (
        f'"{sys.executable}" -c "import sys; '
        "sys.stdout.buffer.write('héllo 世界\\n'.encode('utf-8'))\""
    )
    if sys.platform == "win32":
        # PowerShell treats a quoted path at statement start as an expression;
        # the call operator is required to invoke it.
        command = "& " + command
    res = te._exec_command(command)
    Path(res["_artifact_path"]).unlink(missing_ok=True)
    assert res["stdout"].replace("\r\n", "\n") == "héllo 世界\n"


def test_decode_output_text_falls_back_to_legacy_codepage(monkeypatch):
    monkeypatch.setattr(
        process_utils, "_output_fallback_encoding", lambda: "cp936"
    )
    # PowerShell host errors (e.g. a parse error for bash-only `&&`) are written
    # in the OEM codepage before the UTF-8 wrapper runs; GBK must decode to
    # readable text instead of mojibake.
    error = "标记“&&”不是此版本中的有效语句分隔符".encode("cp936")
    assert decode_output_text(error) == "标记“&&”不是此版本中的有效语句分隔符"
    # Valid UTF-8 output must pass through untouched.
    assert decode_output_text("héllo 世界\n".encode("utf-8")) == "héllo 世界\n"
    # A tail read can start or end inside a UTF-8 character. Preserve the
    # remaining valid text rather than re-decoding the whole fragment as GBK.
    utf8 = "结果: 世界你好, 检查完成".encode("utf-8")
    assert decode_output_text(utf8[1:]).endswith("果: 世界你好, 检查完成")
    assert decode_output_text(utf8[:-1]).endswith("检查完�")


def test_process_log_tail_preserves_utf8_when_byte_offset_splits_character(tmp_path):
    te = _executor_with_monitor(tmp_path)
    started = te.execute("start_process", {"command": "python -c \"pass\""})
    try:
        _wait_for_exit(te, started["process_id"])
        text = "结果: 世界你好, 检查完成"
        te._resolve_path(started["log_path"]).write_bytes(text.encode("utf-8"))
        process = te.inspect_processes(started["process_id"], log_tail_chars=8)["processes"][0]
        assert process["log_tail"] == text[-8:]
    finally:
        te.shutdown_processes()


def test_windows_tool_schemas_note_powershell(monkeypatch):
    import ene.tools.schemas as schemas

    rebuilt = {
        name: {
            "type": "function",
            "function": {"name": name, "description": f"Run {name}.", "parameters": {}},
        }
        for name in ("exec_command", "start_process", "read_file")
    }
    monkeypatch.setattr(schemas.sys, "platform", "win32")
    schemas._apply_platform_notes(rebuilt)
    assert "PowerShell" in rebuilt["exec_command"]["function"]["description"]
    assert "&&" in rebuilt["start_process"]["function"]["description"]
    assert rebuilt["read_file"]["function"]["description"] == "Run read_file."

    # Non-Windows platforms leave the descriptions untouched.
    monkeypatch.setattr(schemas.sys, "platform", "linux")
    pristine = {"exec_command": {"type": "function", "function": {
        "name": "exec_command", "description": "Run exec_command.", "parameters": {}}}}
    schemas._apply_platform_notes(pristine)
    assert pristine["exec_command"]["function"]["description"] == "Run exec_command."


def test_exec_command_timeout_and_null_override(tmp_path):
    te = ToolExecutor(console=_SilentConsole(), work_dir=str(tmp_path))
    timed_out = te._exec_command("sleep 1", timeout=0.05)
    Path(timed_out["_artifact_path"]).unlink(missing_ok=True)
    assert timed_out["timed_out"] and not timed_out["success"]
    assert "timed_out: true" in format_tool_result(timed_out)

    completed = te._exec_command(
        "python -c \"import time; time.sleep(0.05); print('done', end='')\"",
        timeout=None,
    )
    Path(completed["_artifact_path"]).unlink(missing_ok=True)
    assert completed["success"] and completed["stdout"] == "done"


@pytest.mark.skipif(os.name != "posix", reason="POSIX process-group signaling")
def test_exec_command_timeout_force_kills_term_ignoring_descendant(tmp_path):
    te = ToolExecutor(console=_SilentConsole(), work_dir=str(tmp_path))
    child_pid_file = tmp_path / "child.pid"
    child_code = (
        "import os,pathlib,signal,time; "
        "signal.signal(signal.SIGTERM, signal.SIG_IGN); "
        f"pathlib.Path({str(child_pid_file)!r}).write_text(str(os.getpid())); "
        "time.sleep(30)"
    )
    launcher = (
        "import subprocess,sys,time; "
        f"subprocess.Popen([sys.executable, '-c', {child_code!r}]); "
        "time.sleep(30)"
    )

    result = te._exec_command(
        f"python -c {shlex.quote(launcher)}",
        timeout=0.5,
    )
    Path(result["_artifact_path"]).unlink(missing_ok=True)

    assert result["timed_out"]
    assert child_pid_file.exists()
    child_pid = int(child_pid_file.read_text())
    with pytest.raises(ProcessLookupError):
        os.kill(child_pid, 0)


def test_exec_command_captures_full_output_artifact(tmp_path):
    te = ToolExecutor(console=_SilentConsole(), work_dir=str(tmp_path))
    res = te._exec_command(
        "python -c \"print('HEAD'); print('x' * 30000); print('TAIL')\""
    )
    artifact = Path(res["_artifact_path"])
    try:
        captured = artifact.read_text()
        assert "HEAD" in captured and "TAIL" in captured
        assert len(captured) > len(res["stdout"])
        assert res["original_output_chars"] > 24_000
    finally:
        artifact.unlink(missing_ok=True)


def test_exec_command_output_is_not_parsed_as_markup(tmp_path):
    """Command output is data: rich markup in it must not be interpreted."""
    from ene.ui import AgentConsole

    console = AgentConsole()
    console._console.file = open(os.devnull, "w")
    try:
        te = ToolExecutor(console=console, work_dir=str(tmp_path))
        # "[/bad]" is a closing tag with no opening tag: parsed as markup it
        # raises MarkupError, and "[dim]" would silently vanish from display.
        res = te._exec_command(
            "python -c \"print('one\\n[/bad] markup\\n[dim]tag\\ntwo')\""
        )
    finally:
        console._console.file.close()
    assert res["exit_code"] == 0
    # Windows shells emit \r\n; normalize so the merged stream is comparable.
    assert res["stdout"].replace("\r\n", "\n") == "one\n[/bad] markup\n[dim]tag\ntwo\n"


def test_exec_command_display_is_batched(tmp_path, monkeypatch):
    """Output is rendered in batches, not once per line."""
    calls = []

    class _CountingConsole(_SilentConsole):
        def print(self, *args, **kwargs):
            calls.append(args[0] if args else "")

    te = ToolExecutor(console=_CountingConsole(), work_dir=str(tmp_path))
    res = te._exec_command(
        "python -c \"print('\\n'.join(str(i) for i in range(1, 5001)))\""
    )
    assert res["exit_code"] == 0
    # One print per line would be 5000 calls; batching keeps it far lower while
    # still emitting something for the user to watch.
    assert 0 < len(calls) < 200
    assert res["original_output_chars"] > 20_000


def test_grep_stops_reading_at_match_cap(tmp_path):
    """grep streams and terminates ripgrep at the cap instead of buffering all output."""
    if not shutil.which("rg"):
        pytest.skip("ripgrep is required")
    # Far more matches than the cap, so the search must stop early.
    big = tmp_path / "big.txt"
    big.write_text("needle\n" * 20_000, encoding="utf-8")

    te = ToolExecutor(console=_SilentConsole(), work_dir=str(tmp_path))
    res = te._grep_files("needle")
    assert res["success"] and res["truncated"]
    assert res["count"] <= search_tools.MAX_GREP_MATCHES
    assert res["truncation_reason"] in ("item cap", "character cap")


def test_read_file_reads_only_the_requested_window(tmp_path):
    """A bounded read must not materialize the whole file.

    Regression: readlines() loaded every line before slicing, so reading 20
    lines out of a large log cost memory proportional to the file.
    """
    path = tmp_path / "big.txt"
    with path.open("w", encoding="utf-8") as f:
        for i in range(1, 200_001):
            f.write(f"line{i}\n")

    te = ToolExecutor(console=_SilentConsole(), work_dir=str(tmp_path))

    tracemalloc.start()
    try:
        result = te._read_file("big.txt", offset=10, limit=5)
        _, peak = tracemalloc.get_traced_memory()
    finally:
        tracemalloc.stop()
    # The file is ~2.3 MB; a bounded read must stay far below holding it all.
    assert peak < 500_000, f"read_file allocated {peak} bytes for 5 lines"

    assert result["content"].startswith("line10\nline11\n")
    assert result["lines_read"] == 5
    assert result["truncated"] and result["truncation_reason"] == "line cap"
    # The notice still reports the true total, which requires counting the rest.
    assert "of 200000 lines shown" in result["content"]

    # Reading past the end yields nothing rather than failing.
    assert te._read_file("big.txt", offset=999_999)["content"] == ""
    # An exact-limit read is not falsely marked truncated.
    assert not te._read_file("big.txt", offset=199_996, limit=5)["truncated"]


def test_read_file_handles_missing_trailing_newline(tmp_path):
    path = tmp_path / "noeol.txt"
    path.write_text("a\nb\nc", encoding="utf-8")
    te = ToolExecutor(console=_SilentConsole(), work_dir=str(tmp_path))
    assert te._read_file("noeol.txt")["content"] == "a\nb\nc"
    limited = te._read_file("noeol.txt", limit=2)
    assert limited["truncated"] and "of 3 lines shown" in limited["content"]


def _slow_silent_rg(tmp_path: Path) -> Path:
    """A stand-in ripgrep that runs long while emitting nothing on stdout."""
    fake = tmp_path / "bin"
    fake.mkdir()
    script = fake / "rg"
    script.write_text("#!/bin/sh\nsleep 30\n", encoding="utf-8")
    script.chmod(0o755)
    return fake


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX shell stub")
def test_grep_timeout_applies_while_ripgrep_is_silent(tmp_path, monkeypatch):
    """A search that matches nothing must still honour its deadline.

    Regression: the deadline used to be checked only when ripgrep emitted a
    line, so a long scan with no matches blocked until the process finished.
    """
    monkeypatch.setenv("PATH", str(_slow_silent_rg(tmp_path)) + os.pathsep + os.environ["PATH"])
    monkeypatch.setattr(search_tools, "GREP_TIMEOUT_SECONDS", 1)

    te = ToolExecutor(console=_SilentConsole(), work_dir=str(tmp_path))
    started = time.monotonic()
    res = te._grep_files("anything")
    assert not res["success"] and "timed out" in res["error"]
    assert time.monotonic() - started < 10


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX shell stub")
def test_grep_cancellation_applies_while_ripgrep_is_silent(tmp_path, monkeypatch):
    """Escape must abort a search that has produced no output yet."""
    monkeypatch.setenv("PATH", str(_slow_silent_rg(tmp_path)) + os.pathsep + os.environ["PATH"])
    monkeypatch.setattr(search_tools, "GREP_TIMEOUT_SECONDS", 30)

    cancellation = CancellationToken(EventHub())
    cancellation.watch_keyboard = False
    operation = cancellation.begin("grep")
    te = ToolExecutor(
        console=_SilentConsole(), work_dir=str(tmp_path), cancellation=cancellation
    )
    timer = threading.Timer(0.3, lambda: cancellation.cancel(operation))
    timer.start()
    try:
        started = time.monotonic()
        res = te._grep_files("anything")
    finally:
        timer.cancel()
    assert res["interrupted"] and not res["success"]
    assert time.monotonic() - started < 10


def test_search_honors_gitignore_outside_a_git_repository(tmp_path):
    """glob/grep must respect .gitignore even when the tree is not a git repo.

    ripgrep applies .gitignore only inside a repository unless told otherwise,
    which silently disagreed with `ls` and with both tools' documented contract.
    """
    if not shutil.which("rg"):
        pytest.skip("ripgrep is required")
    (tmp_path / "a.txt").write_text("needle\n", encoding="utf-8")
    (tmp_path / "hidden.txt").write_text("needle\n", encoding="utf-8")
    (tmp_path / ".gitignore").write_text("hidden.txt\n", encoding="utf-8")
    assert not (tmp_path / ".git").exists()

    te = ToolExecutor(console=_SilentConsole(), work_dir=str(tmp_path))
    assert te._glob_files("*.txt")["matches"] == ["a.txt"]
    assert [m["file"] for m in te._grep_files("needle")["matches"]] == ["a.txt"]
    # Opting in still reaches the ignored file.
    assert "hidden.txt" in te._glob_files("*.txt", include_ignored=True)["matches"]


def test_background_counts_separate_watchers_from_silent_processes(tmp_path):
    te, _broker = _executor_with_inbox(tmp_path)
    changes = []
    te.background_callback = lambda: changes.append(te.background_counts())
    sleeper = 'python -c "import time; time.sleep(30)"'
    try:
        te.execute("start_process", {"command": sleeper})
        te.execute("start_process", {"command": sleeper, "notify": "none"})
        assert te.background_counts() == (1, 1)
        assert changes[-1] == (1, 1)
        assert [item["watching"] for item in te.process_activity()] == [True, False]
        assert te.process_counts()[0] == 2
        te.shutdown_processes()
        _wait_until(lambda: te.background_counts() == (0, 0))
        _wait_until(lambda: changes[-1] == (0, 0))
    finally:
        te.shutdown_processes()


def test_retired_wait_tools_are_not_registered(tmp_path):
    te = _executor_with_monitor(tmp_path)
    assert te.registry.get("wait") is None
    assert te.registry.get("wait_processes") is None


def test_inspect_processes_no_longer_accepts_wait(tmp_path):
    te = _executor_with_monitor(tmp_path)
    schema = te.registry.get("inspect_processes").schema
    assert "wait" not in schema["function"]["parameters"]["properties"]

    result = te.execute("inspect_processes", {"wait": 0.01})
    assert not result["success"]
    assert "unexpected keyword argument 'wait'" in result["error"]


@pytest.mark.skipif(not sys.platform.startswith("linux"), reason="Linux supervisor")
def test_process_supervisor_rejects_stale_owner_before_starting_command(tmp_path):
    marker = tmp_path / "started"
    supervisor = Path(tools.__file__).parent / "process_supervisor.py"
    result = subprocess.run(
        [
            sys.executable,
            str(supervisor),
            "999999999",
            f"touch {shlex.quote(str(marker))}",
        ],
        capture_output=True,
        text=True,
        timeout=5,
    )

    assert result.returncode != 0
    assert not marker.exists()


def test_process_exit_posts_inbox_notification(tmp_path):
    te, broker = _executor_with_inbox(tmp_path)
    started = te.execute(
        "start_process",
        {"command": "python -c \"print('done'); raise SystemExit(3)\"", "label": "job"},
    )
    try:
        assert started["notify"] == "exit"
        _wait_until(lambda: broker.inbox_size == 1)
        events, _ = broker.drain_events()
        assert events[0].source == f"process:{started['process_id']} job"
        assert "Exited with code 3" in events[0].text
        assert "Last output line: done" in events[0].text
        assert not te.has_pending_notifications()
    finally:
        te.shutdown_processes()


def test_stopped_process_does_not_notify(tmp_path):
    te, broker = _executor_with_inbox(tmp_path)
    started = te.execute(
        "start_process", {"command": "python -c 'import time; time.sleep(30)'"}
    )
    try:
        assert te.has_pending_notifications()
        te.execute("stop_process", {"process_id": started["process_id"]})
        time.sleep(0.1)
        assert broker.inbox_size == 0
        assert not te.has_pending_notifications()
    finally:
        te.shutdown_processes()


def test_stopped_process_output_does_not_notify(tmp_path):
    te, broker = _executor_with_inbox(tmp_path)
    script = tmp_path / "chatty.py"
    script.write_text(
        "import time\n"
        "while True:\n"
        "    print('tick', flush=True)\n"
        "    time.sleep(0.01)\n",
        encoding="utf-8",
    )
    started = te.execute(
        "start_process", {"command": f"python -u {script.name}", "notify": "output"}
    )
    try:
        _wait_until(lambda: broker.inbox_size > 0)
        # A stop whose wait gave up while the process kept writing.
        te._processes[started["process_id"]]["stop_requested"] = True
        broker.clear_events()
        time.sleep(0.2)
        assert broker.inbox_size == 0
    finally:
        te.shutdown_processes()


def test_failed_notification_still_posts_exit(tmp_path):
    te, broker = _executor_with_inbox(tmp_path)

    def sink(text, source):
        if text == "tail":
            raise RuntimeError("sink failed")
        broker.post_event(text, source)

    te.inbox_sink = sink
    te.execute(
        "start_process",
        {"command": "python -c \"import sys; sys.stdout.write('tail')\"", "notify": "output"},
    )
    try:
        _wait_until(lambda: not te.has_pending_notifications())
        events, _ = broker.drain_events()
        assert len(events) == 1 and "Exited with code 0" in events[0].text
    finally:
        te.shutdown_processes()


def test_output_notifications_follow_pattern(tmp_path):
    te, broker = _executor_with_inbox(tmp_path)
    script = "print('step 1'); print('ERROR: disk full'); print('step 2')"
    started = te.execute(
        "start_process",
        {"command": f'python -u -c "{script}"', "notify": "output", "pattern": "ERROR"},
    )
    try:
        _wait_for_exit(te, started["process_id"])
        _wait_until(lambda: not te.has_pending_notifications())
        events, _ = broker.drain_events()
        assert [event.text for event in events][0] == "ERROR: disk full"
        assert len(events) == 2 and "Exited with code 0" in events[1].text
    finally:
        te.shutdown_processes()


def test_output_notifications_show_the_final_carriage_return_redraw(tmp_path):
    te, broker = _executor_with_inbox(tmp_path)
    script = tmp_path / "progress.py"
    script.write_text(
        "import sys\n"
        "for pct in range(0, 101, 10):\n"
        "    sys.stdout.write(f'\\r{pct}%')\n"
        "    sys.stdout.flush()\n"
        "sys.stdout.write('\\r\\n')\n"
        "print('done')\n",
        encoding="utf-8",
    )
    started = te.execute(
        "start_process", {"command": f"python -u {script.name}", "notify": "output"}
    )
    try:
        _wait_for_exit(te, started["process_id"])
        _wait_until(lambda: not te.has_pending_notifications())
        events, _ = broker.drain_events()
        assert [event.text for event in events[:2]] == ["100%", "done"]
    finally:
        te.shutdown_processes()


def test_jsonl_notifications_only_accept_json_objects(tmp_path):
    te, broker = _executor_with_inbox(tmp_path)
    script = tmp_path / "emit.py"
    script.write_text(
        "import json, sys\n"
        "print('connecting')\n"
        "print(json.dumps([1, 2]))\n"
        "print(json.dumps({'text': 'hello'}))\n"
        "sys.stdout.write(json.dumps({'text': 'tail'}))\n",
        encoding="utf-8",
    )
    started = te.execute(
        "start_process", {"command": f"python -u {script.name}", "notify": "jsonl"}
    )
    try:
        _wait_until(lambda: not te.has_pending_notifications())
        events, _ = broker.drain_events()
        texts = [event.text for event in events]
        assert texts[:2] == ['{"text": "hello"}', '{"text": "tail"}']
        assert len(texts) == 3 and "Exited" in texts[2]
    finally:
        te.shutdown_processes()


def test_jsonl_survives_deeply_nested_output(tmp_path):
    te, broker = _executor_with_inbox(tmp_path)
    script = tmp_path / "emit.py"
    # json.loads raises RecursionError, not ValueError, for this line.
    script.write_text(
        "print('[' * 5000)\nprint('{\"text\": \"after\"}')\n", encoding="utf-8"
    )
    te.execute("start_process", {"command": f"python -u {script.name}", "notify": "jsonl"})
    try:
        _wait_until(lambda: not te.has_pending_notifications())
        events, _ = broker.drain_events()
        assert [event.text for event in events][0] == '{"text": "after"}'
        assert "Exited with code 0" in events[1].text
    finally:
        te.shutdown_processes()


@pytest.mark.parametrize("text", ["x" * 9000, "界" * 3000, "x" * 80000])
def test_large_jsonl_notification_preserves_complete_record(tmp_path, text):
    import json

    te, broker = _executor_with_inbox(tmp_path)
    payload = {"type": "slack_message", "text": text}
    (tmp_path / "payload.json").write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
    (tmp_path / "emit.py").write_text(
        "import sys, time\n"
        "from pathlib import Path\n"
        "data = Path('payload.json').read_bytes()\n"
        "for offset in range(0, len(data), 4096):\n"
        "    sys.stdout.buffer.write(data[offset:offset+4096])\n"
        "    sys.stdout.buffer.flush()\n"
        "    time.sleep(0.001)\n",  # EOF also finishes the record.
        encoding="utf-8",
    )
    try:
        te.execute("start_process", {"command": "python -u emit.py", "notify": "jsonl"})
        _wait_until(lambda: not te.has_pending_notifications())
        events, _ = broker.drain_events()
        assert len(events) == 2
        reference = json.loads(events[0].text)
        assert reference["type"] == "process_output_file"
        artifact = tmp_path / reference["path"]
        assert json.loads(artifact.read_text(encoding="utf-8")) == payload
        if sys.platform != "win32":
            assert artifact.stat().st_mode & 0o777 == 0o600
    finally:
        te.shutdown_processes()


def test_oversized_jsonl_line_reports_loss_and_preserves_next_frame(tmp_path, monkeypatch):
    monkeypatch.setattr("ene.tools.process_manager._JSONL_LINE_MAX_BYTES", 256)
    te, broker = _executor_with_inbox(tmp_path)
    (tmp_path / "emit.py").write_text(
        "import json\n"
        "print(json.dumps({'text': 'x' * 100000}))\n"
        "print(json.dumps({'text': 'next'}))\n",
        encoding="utf-8",
    )
    try:
        te.execute("start_process", {"command": "python -u emit.py", "notify": "jsonl"})
        _wait_until(lambda: not te.has_pending_notifications())
        events, _ = broker.drain_events()
        assert len(events) == 3
        assert '"type": "process_output_too_large"' in events[0].text
        assert events[1].text == '{"text": "next"}'
    finally:
        te.shutdown_processes()


def test_jsonl_artifact_storage_is_bounded_per_process(tmp_path, monkeypatch):
    monkeypatch.setattr("ene.tools.process_manager.MAX_PROCESS_LOG_BYTES", 10000)
    te, broker = _executor_with_inbox(tmp_path)
    (tmp_path / "emit.py").write_text(
        "import json\n"
        "for _ in range(3): print(json.dumps({'text': 'x' * 9000}))\n"
        "print(json.dumps({'text': 'small'}))\n",
        encoding="utf-8",
    )
    try:
        te.execute("start_process", {"command": "python -u emit.py", "notify": "jsonl"})
        _wait_until(lambda: not te.has_pending_notifications())
        events, _ = broker.drain_events()
        assert '"type": "process_output_file"' in events[0].text
        assert all('"type": "process_output_storage_limit"' in event.text for event in events[1:3])
        assert events[3].text == '{"text": "small"}'
        assert len(list((tmp_path / ".ene/processes").glob("*-event-*.json"))) == 1
    finally:
        te.shutdown_processes()


def test_notify_none_and_bare_executor_never_notify(tmp_path):
    te, broker = _executor_with_inbox(tmp_path)
    quiet = te.execute("start_process", {"command": "python -c pass", "notify": "none"})
    bare = _executor_with_monitor(tmp_path)
    unattached = bare.execute("start_process", {"command": "python -c pass"})
    try:
        assert quiet["notify"] == "none" and unattached["notify"] == "none"
        _wait_for_exit(te, quiet["process_id"])
        time.sleep(0.05)
        assert broker.inbox_size == 0
        assert not te.has_pending_notifications()
    finally:
        te.shutdown_processes()
        bare.shutdown_processes()


@pytest.mark.parametrize(
    "arguments",
    [
        {"command": "true", "notify": "sometimes"},
        {"command": "true", "notify": "exit", "pattern": "x"},
        {"command": "true", "notify": "output", "pattern": "("},
        {"command": "true", "notify": "output", "pattern": ""},
    ],
)
def test_start_process_rejects_invalid_notify_arguments(tmp_path, arguments):
    te, _broker = _executor_with_inbox(tmp_path)
    assert not te.execute("start_process", arguments)["success"]
    assert te.inspect_processes()["count"] == 0


def test_process_status_notifications_are_delivered_in_order(tmp_path):
    te = _executor_with_monitor(tmp_path)
    counts = [(1, 0)]
    updates = []
    entered = threading.Event()
    release = threading.Event()
    te.process_counts = lambda: counts[0]

    def listener(running, finished):
        if (running, finished) == (1, 0):
            entered.set()
            release.wait(timeout=2)
        updates.append((running, finished))

    te.add_process_listener(listener, notify=False)
    first = threading.Thread(target=te._notify_process_status)
    first.start()
    assert entered.wait(timeout=2)

    counts[0] = (0, 1)
    second = threading.Thread(target=te._notify_process_status)
    second.start()
    time.sleep(0.05)
    assert updates == []

    release.set()
    first.join(timeout=2)
    second.join(timeout=2)
    assert updates == [(1, 0), (0, 1)]


def test_process_status_listener_tracks_start_and_finish(tmp_path):
    te = _executor_with_monitor(tmp_path)
    updates = []
    te.add_process_listener(lambda running, finished: updates.append((running, finished)))
    started = te.execute(
        "start_process",
        {"command": "python -c 'print(123)'"},
    )
    try:
        for _ in range(100):
            if updates and updates[-1] == (0, 1):
                break
            time.sleep(0.05)
        assert (1, 0) in updates
        assert updates[-1] == (0, 1)
        assert te.process_counts() == (0, 1)
        assert started["process_id"]
    finally:
        te.shutdown_processes()


def test_managed_background_process_lifecycle(tmp_path):
    te = _executor_with_monitor(tmp_path)
    started = te.execute(
        "start_process",
        {"command": "python -u -c \"import time; print('ready'); time.sleep(30)\""},
    )
    process_id = started["process_id"]
    log_path = tmp_path / started["log_path"]
    try:
        assert started["status"] == "running"
        assert log_path.is_file()
        for _ in range(100):
            if "ready" in log_path.read_text():
                break
            time.sleep(0.05)
        assert "ready" in log_path.read_text()

        inspected = te.execute("inspect_processes", {"process_id": process_id})
        assert inspected["success"]
        assert inspected["processes"][0]["status"] == "running"
        by_pid = te.inspect_processes(process_id=str(started["pid"]))
        assert not by_pid["success"]

        stopped = te.execute("stop_process", {"process_id": process_id})
        assert stopped["success"]
        assert stopped["status"] == "exited"
        assert stopped["exit_code"] is not None
    finally:
        te.shutdown_processes()


@pytest.mark.skipif(not sys.platform.startswith("linux"), reason="Linux process semantics")
def test_managed_background_process_survives_spawning_thread_exit(tmp_path):
    te = _executor_with_monitor(tmp_path)
    started = []

    def spawn():
        started.append(te.execute(
            "start_process",
            {"command": "python -c 'import time; time.sleep(30)'"},
        ))

    thread = threading.Thread(target=spawn)
    thread.start()
    thread.join(timeout=2)
    assert not thread.is_alive()
    try:
        time.sleep(0.2)
        process = te.inspect_processes(started[0]["process_id"])["processes"][0]
        assert process["status"] == "running"
    finally:
        te.shutdown_processes()


@pytest.mark.skipif(not sys.platform.startswith("linux"), reason="Linux subreaper semantics")
def test_managed_background_process_stops_detached_descendant(tmp_path):
    te = _executor_with_monitor(tmp_path)
    child_pid_file = tmp_path / "detached.pid"
    child_code = (
        "import os,pathlib,time; os.setsid(); "
        f"pathlib.Path({str(child_pid_file)!r}).write_text(str(os.getpid())); "
        "time.sleep(30)"
    )
    launcher = f"import subprocess,sys; subprocess.Popen([sys.executable, '-c', {child_code!r}])"
    started = te.execute("start_process", {"command": f"python -c {shlex.quote(launcher)}"})
    for _ in range(100):
        if child_pid_file.exists():
            break
        time.sleep(0.05)
    assert child_pid_file.exists()

    te.execute("stop_process", {"process_id": started["process_id"]})

    child_pid = int(child_pid_file.read_text())
    with pytest.raises(ProcessLookupError):
        os.kill(child_pid, 0)


class _RecordingConsole(_SilentConsole):
    def __init__(self):
        self.labels = []

    def tool(self, msg, *args, **kwargs):
        self.labels.append(msg)


@pytest.mark.parametrize("arguments", [None, [], "text", 42, True])
def test_executor_rejects_nonobject_arguments_before_logging(tmp_path, arguments):
    console = _RecordingConsole()
    executor = ToolExecutor(console=console, work_dir=str(tmp_path))

    result = executor.execute("write_file", arguments)

    assert result["success"] is False
    assert "expected a JSON object" in result["error"]
    assert console.labels == []
    assert list(tmp_path.iterdir()) == []


@pytest.mark.parametrize(
    "name, args",
    [
        ("read_file", {"file": "a.txt"}),
        ("read_file", {"file": "a.txt", "offset": 5, "limit": 20}),
        ("write_file", {"file": "a.txt", "content": "hi\n"}),
        ("edit_file", {"file": "a.txt", "old_text": "hi", "new_text": "yo"}),
        ("multi_edit", {"file": "a.txt", "edits": [{"old_text": "hi", "new_text": "yo"}]}),
        ("remove_file", {"file": "a.txt"}),
        ("ls", {}),
        ("ls", {"path": "sub", "all": True}),
        ("glob_files", {"pattern": "*.txt"}),
        ("glob_files", {"pattern": "*.txt", "recursive": False}),
        ("glob_files", {"pattern": "*.txt", "base_dir": "sub", "include_ignored": True}),
        ("grep_files", {"pattern": "needle"}),
        ("grep_files", {"pattern": "needle", "path": "sub", "file_glob": "*.py", "case_insensitive": True}),
        ("load_skill", {"name": "monitor"}),
    ],
)
def test_replayed_tool_calls_render_like_live_ones(tmp_path, name, args):
    """A replayed call must print the label the live handler prints."""
    (tmp_path / "a.txt").write_text("hi\n")
    (tmp_path / "sub").mkdir()
    console = _RecordingConsole()
    te = ToolExecutor(console=console, work_dir=str(tmp_path))
    te.execute(name, dict(args))

    assert console.labels == [tools.describe_tool_call(name, args)]


def test_unknown_and_malformed_calls_still_describe_compactly():
    describe = tools.describe_tool_call
    assert describe("browser_click", {"index": 3}) == "browser_click · index=3"
    assert describe("browser_stop", {}) == "browser_stop"
    assert describe("edit_file", {"file": "a.txt"}) == "edit_file a.txt"
    # Missing required arguments fall back instead of failing the render.
    assert describe("edit_file", {"path": "a.txt"}) == "edit_file · path=a.txt"
    long_value = describe("web_fetch", {"note": "x " * 60})
    assert long_value.endswith("…") and len(long_value) < 120


def test_tool_call_descriptions_use_one_visual_grammar():
    describe = tools.describe_tool_call
    assert describe("grep_files", {
        "pattern": "needle", "path": "src", "file_glob": "*.py", "case_insensitive": True,
    }) == 'grep_files "needle" · in src · glob *.py · ignore case'
    assert describe("glob_files", {
        "pattern": "**/*.py", "base_dir": "src", "recursive": False, "include_ignored": True,
    }) == 'glob_files "**/*.py" · in src · non-recursive · include ignored'
    assert describe("read_file", {"file": "a.py", "offset": 5, "limit": 20}) == "read_file a.py · lines 5–24"
    assert describe("multi_edit", {"file": "a.py", "edits": [{}, {}]}) == "multi_edit a.py · 2 edits"
    assert describe("write_file", {"file": "a.py", "content": "secret"}) == "write_file a.py"


def test_exec_command_describe_shows_full_command():
    """exec_command must show the complete shell command, never truncate it."""
    import json

    from ene.tools.constants import EXEC_DEFAULT_TIMEOUT_SECONDS
    from ene.tools.formatting import build_tool_call_description

    describe = tools.describe_tool_call
    command = "python -m pytest tests -q --tb=short " + "x" * 200  # > 60-char cap
    desc = build_tool_call_description(
        "exec_command", {"command": command, "cwd": "src"}
    )
    assert json.loads(desc.primary) == command
    assert "…" not in desc.primary
    assert "cwd src" in desc.qualifiers

    # Default timeout is omitted; non-default and null timeouts are shown.
    default_desc = build_tool_call_description(
        "exec_command", {"command": "echo hi", "timeout": EXEC_DEFAULT_TIMEOUT_SECONDS}
    )
    assert default_desc.qualifiers == ()
    custom_desc = build_tool_call_description(
        "exec_command", {"command": "echo hi", "timeout": 300}
    )
    assert custom_desc.qualifiers == ("timeout 300s",)
    none_desc = build_tool_call_description(
        "exec_command", {"command": "echo hi", "timeout": None}
    )
    assert none_desc.qualifiers == ("no timeout",)

    # Other tools keep the compact label so the terminal stays readable.
    long_query = "q " * 50
    assert "…" in describe("web_search", {"query": long_query})


def test_exec_command_default_timeout_is_synchronized():
    """Default timeout stays in sync across constant, handler signature, and schema."""
    import inspect

    from ene.tools.commands import CommandToolsMixin
    from ene.tools.constants import EXEC_DEFAULT_TIMEOUT_SECONDS
    from ene.tools.schemas import BUILTIN_TOOL_SCHEMAS

    assert EXEC_DEFAULT_TIMEOUT_SECONDS == 120
    sig = inspect.signature(CommandToolsMixin._exec_command)
    assert sig.parameters["timeout"].default == EXEC_DEFAULT_TIMEOUT_SECONDS

    exec_schema = BUILTIN_TOOL_SCHEMAS["exec_command"]["function"]
    assert f"{EXEC_DEFAULT_TIMEOUT_SECONDS} seconds by default" in exec_schema["description"]
    assert f"default: {EXEC_DEFAULT_TIMEOUT_SECONDS}" in exec_schema["parameters"]["properties"]["timeout"]["description"]


def test_exec_command_streams_full_output(tmp_path):
    """Every line of streamed output reaches the console; nothing is dropped."""
    printed = []

    class _CountingConsole(_SilentConsole):
        def print(self, *args, **kwargs):
            printed.append(args[0] if args else "")

    te = ToolExecutor(console=_CountingConsole(), work_dir=str(tmp_path))
    res = te._exec_command(
        "python -c \"print('\\n'.join('L%d' % i for i in range(300)))\""
    )
    assert res["exit_code"] == 0
    shown = "\n".join(printed)
    assert "not shown" not in shown
    assert len(printed) >= 2  # batched in print calls, not dropped
    for i in range(300):
        assert f"L{i}" in shown


def test_executor_logs_skill_tool_once_and_redacts_text_arguments(tmp_path):
    console = _RecordingConsole()
    te = ToolExecutor(console=console, work_dir=str(tmp_path))
    te.register_skill_tools("demo", [{
        "run": lambda executor, text: {"success": True},
        "schema": {
            "type": "function",
            "function": {
                "name": "demo_type",
                "description": "Type text.",
                "parameters": {
                    "type": "object",
                    "properties": {"text": {"type": "string"}},
                    "required": ["text"],
                },
            },
        },
    }])

    assert te.execute("demo_type", {"text": "top secret"})["success"]
    assert console.labels == ["demo_type · text=<10 chars>"]


def test_skill_owned_tool_description_is_used(tmp_path):
    console = _RecordingConsole()
    te = ToolExecutor(console=console, work_dir=str(tmp_path))
    te.register_skill_tools("demo", [{
        "run": lambda executor, process_id, wait=0: {"success": True},
        "describe": lambda args: tools.ToolCallDescription(
            "inspect_demo", args["process_id"], (f"wait {args['wait']}s",),
        ),
        "schema": {
            "type": "function",
            "function": {
                "name": "inspect_demo",
                "description": "Inspect a demo process.",
                "parameters": {
                    "type": "object",
                    "properties": {
                        "process_id": {"type": "string"},
                        "wait": {"type": "number"},
                    },
                    "required": ["process_id"],
                },
            },
        },
    }])

    assert te.execute("inspect_demo", {"process_id": "p-1", "wait": 5})["success"]
    assert console.labels == ["inspect_demo p-1 · wait 5s"]


def test_skill_owned_tool_output_description_is_used(tmp_path):
    te = ToolExecutor(console=_SilentConsole(), work_dir=str(tmp_path))
    te.register_skill_tools("demo", [{
        "run": lambda executor, value: {"value": value, "success": True},
        "describe_output": lambda result: f"Returned {result['value']}",
        "schema": {
            "type": "function",
            "function": {
                "name": "demo_output",
                "description": "Return a value.",
                "parameters": {
                    "type": "object",
                    "properties": {"value": {"type": "string"}},
                    "required": ["value"],
                },
            },
        },
    }])

    result = te.execute("demo_output", {"value": "useful"})
    spec = te.registry.get("demo_output")
    assert describe_tool_output("demo_output", result, spec.describe_output) == "Returned useful"


def test_load_skill_output_description_hides_instructions():
    result = {"content": "long skill instructions", "name": "lean", "success": True}
    assert describe_tool_output("load_skill", result) == "Skill lean loaded."


def test_read_file_output_description_only_warns_for_unintentional_truncation():
    line_cap = {
        "lines_read": 100,
        "truncated": True,
        "truncation_reason": "line cap",
        "success": True,
    }
    char_cap = {
        "lines_read": 42,
        "truncated": True,
        "truncation_reason": "character cap",
        "success": True,
    }

    assert describe_tool_output("read_file", line_cap) == "100 lines read"
    assert describe_tool_output("read_file", char_cap) == "42 lines read · truncated (character cap)"


def test_builtin_process_output_description_is_informative():
    result = {
        "processes": [{
            "process_id": "1",
            "pid": 42,
            "status": "running",
            "exit_code": None,
            "command": "python worker.py",
            "log_path": ".ene/processes/1.log",
            "log_tail": "hello\n",
            "log_tail_truncated": False,
        }],
        "count": 1,
        "success": True,
    }

    assert describe_tool_output("inspect_processes", result) == (
        "1 · running · pid 42 · python worker.py\n"
        "log tail: 6 chars · .ene/processes/1.log\n"
        "hello"
    )


def test_failed_tool_output_uses_error_instead_of_success_describer():
    result = {"error": "boom", "success": False}
    assert describe_tool_output("inspect_processes", result) == "Error: boom"


def test_monitor_skill_owns_its_tool_descriptions(tmp_path):
    console = _RecordingConsole()
    te = _executor_with_monitor(tmp_path)
    te.console = console

    te.execute("inspect_processes", {"process_id": "1", "log_tail_chars": 1000})
    te.execute("stop_process", {"process_id": "1"})

    assert console.labels == [
        "inspect_processes 1 · tail 1,000 chars",
        "stop_process 1",
    ]


def test_browser_skill_owns_sensitive_tool_descriptions(tmp_path):
    console = _RecordingConsole()
    te = ToolExecutor(console=console, work_dir=str(tmp_path))
    te.register_skill_tools("browser", browser_tools.TOOLS)

    # Execution may fail without an attached browser, but logging happens first.
    te.execute("browser_type", {"index": 3, "text": "top secret", "clear": False})
    te.execute("browser_scroll", {"direction": "down", "pages": 2})

    assert console.labels == [
        "browser_type #3 · 10 chars · keep existing text",
        "browser_scroll page · down 2 pages",
    ]
    assert "top secret" not in " ".join(console.labels)


def test_replay_only_calls_a_result_failed_when_it_is_formatted_as_one():
    failed = tools.result_text_failed
    assert failed(format_tool_result({"success": False, "error": "boom"}))
    assert failed(format_tool_result({"success": False, "error": "boom", "stdout": "out"}))
    assert not failed("grep hit: raise ValueError('error')")
    assert not failed("")


# ----- line endings, bounded reads, symlinks, web content types --------------


def test_edits_preserve_crlf_bom_and_mode(tmp_path):
    te = ToolExecutor(console=_SilentConsole(), work_dir=str(tmp_path))
    target = tmp_path / "crlf.txt"
    target.write_bytes(b"\xef\xbb\xbfa\r\nb\r\nc\r\n")
    target.chmod(0o755)

    assert te._edit_file("crlf.txt", "b\n", "B\nB2\n")["success"]
    assert target.read_bytes() == b"\xef\xbb\xbfa\r\nB\r\nB2\r\nc\r\n"
    assert te._multi_edit("crlf.txt", [{"old_text": "a", "new_text": "A"}])["success"]
    assert target.read_bytes() == b"\xef\xbb\xbfA\r\nB\r\nB2\r\nc\r\n"
    if os.name != "nt":
        assert target.stat().st_mode & 0o777 == 0o755

    lf = tmp_path / "lf.txt"
    lf.write_bytes(b"a\nb\n")
    assert te._edit_file("lf.txt", "b", "B")["success"]
    assert lf.read_bytes() == b"a\nB\n"


def test_whitespace_tolerant_match_handles_trailing_newline():
    content = "foo  \nbar"
    spans = find_match(content, "foo\n")
    assert spans == [(0, 6)]
    assert apply_edit(content, "foo\n", "baz\n", False)[0] == "baz\nbar"
    # A trailing newline must still be followed by a line break in the file.
    assert find_match("bar\nfoo  ", "foo\n") == []


def test_read_file_ignores_undecodable_bytes_outside_window(tmp_path):
    target = tmp_path / "mixed.txt"
    target.write_bytes(b"".join(b"line %d\r\n" % i for i in range(10)) + b"\xff\xfe\n")
    te = ToolExecutor(console=_SilentConsole(), work_dir=str(tmp_path))

    result = te._read_file("mixed.txt", limit=5)
    assert result["success"]
    assert result["content"].startswith("line 0\nline 1\n")
    assert "5 of 11 lines shown" in result["content"]
    assert not te._read_file("mixed.txt", offset=11)["success"]


def test_write_failure_leaves_no_change_record(tmp_path):
    tracker = types.SimpleNamespace(records=[])
    tracker.track_write = lambda *args: tracker.records.append(args) or args
    tracker.discard = lambda record: tracker.records.remove(record)
    te = ToolExecutor(
        console=_SilentConsole(), work_dir=str(tmp_path),
        change_tracker=tracker, get_round_id=lambda: 1,
    )
    (tmp_path / "dir").mkdir()

    with pytest.raises(OSError):
        te._write_file("dir", "text")
    assert tracker.records == []
    assert te._write_file("ok.txt", "text")["success"]
    assert len(tracker.records) == 1


@pytest.mark.skipif(os.name == "nt", reason="symlinks need privileges on Windows")
def test_remove_file_removes_symlinks_themselves(tmp_path):
    te = ToolExecutor(console=_SilentConsole(), work_dir=str(tmp_path))
    (tmp_path / "real").mkdir()
    (tmp_path / "real" / "keep.txt").write_text("x")
    (tmp_path / "dir-link").symlink_to(tmp_path / "real")
    (tmp_path / "dangling").symlink_to(tmp_path / "missing")

    assert te._remove_file("dir-link")["success"]
    assert te._remove_file("dangling")["success"]
    assert not os.path.lexists(tmp_path / "dir-link")
    assert not os.path.lexists(tmp_path / "dangling")
    assert (tmp_path / "real" / "keep.txt").exists()


def test_glob_in_subdirectory_honors_parent_gitignore(tmp_path):
    if not shutil.which("rg"):
        pytest.skip("ripgrep is not installed")
    (tmp_path / ".gitignore").write_text("secret.py\n")
    (tmp_path / "sub").mkdir()
    (tmp_path / "sub" / "secret.py").write_text("")
    (tmp_path / "sub" / "ok.py").write_text("")
    te = ToolExecutor(console=_SilentConsole(), work_dir=str(tmp_path))

    assert te._glob_files("*.py", base_dir="sub")["matches"] == ["ok.py"]


def test_exec_command_bounds_output_without_newlines(tmp_path, monkeypatch):
    monkeypatch.setattr(command_tools, "MAX_PENDING_LINE_CHARS", 1000)
    monkeypatch.setattr(command_tools, "MAX_STREAMING_BUFFER_CHARS", 5000)
    blocks = []

    class _StreamingConsole(_SilentConsole):
        def stream_output(self, block):
            blocks.append(block)

    te = ToolExecutor(console=_StreamingConsole(), work_dir=str(tmp_path))
    res = te._exec_command("python -c \"import sys; sys.stdout.write('x' * 200000)\"")
    artifact = Path(res["_artifact_path"])
    try:
        assert len(artifact.read_text()) == 200_000
    finally:
        artifact.unlink(missing_ok=True)
    assert res["original_output_chars"] == 200_000
    assert res["stdout"].endswith("x" * 1000)
    # Partial lines are passed on in bounded pieces rather than held whole.
    assert max(len(line) for block in blocks for line in block.split("\n")) < 10_000


@contextmanager
def _proxied_response(monkeypatch, body: bytes, headers: dict):
    """Serve *body* with *headers* for any URL fetched through a local proxy."""

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            self.send_response(200)
            for name, value in headers.items():
                self.send_header(name, value)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, format, *args):
            pass

    for name in list(os.environ):
        if name.lower().endswith("_proxy"):
            monkeypatch.delenv(name)
    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=server.serve_forever)
    thread.start()
    try:
        monkeypatch.setenv("http_proxy", f"http://127.0.0.1:{server.server_port}")
        yield lambda: ToolExecutor(console=_SilentConsole())._web_fetch("http://example.test/x")
    finally:
        server.shutdown()
        server.server_close()
        thread.join()


@pytest.mark.parametrize("content_type", ["application/json", "text/x-python", "text/plain"])
def test_web_fetch_passes_non_html_text_through(monkeypatch, content_type):
    source = "if a<b and b>0:\n    print('<p>')\n"
    with _proxied_response(monkeypatch, source.encode(), {"Content-Type": content_type}) as fetch:
        result = fetch()
    assert result["success"]
    assert result["content"] == source


def test_web_fetch_html_keeps_line_breaks(monkeypatch):
    page = b"<html><title>T</title><body><p>one</p>\n\n<p>two</p><script>x()</script></body></html>"
    with _proxied_response(monkeypatch, page, {"Content-Type": "text/html"}) as fetch:
        result = fetch()
    assert result["content"] == "# T\n\none\ntwo"


@pytest.mark.parametrize("content_type", ["image/png", "application/pdf", "application/zip"])
def test_web_fetch_rejects_declared_binary_content(monkeypatch, content_type):
    with _proxied_response(monkeypatch, b"%PDF-1.7 binary", {"Content-Type": content_type}) as fetch:
        result = fetch()
    assert not result["success"]
    assert content_type in result["error"]
    assert "exec_command" in result["error"]


@pytest.mark.parametrize("content_type", [None, "application/octet-stream"])
def test_web_fetch_sniffs_untyped_content(monkeypatch, content_type):
    headers = {"Content-Type": content_type} if content_type else {}
    with _proxied_response(monkeypatch, b"\x89PNG\r\n\x1a\n\0\0\0\rIHDR", headers) as fetch:
        assert not fetch()["success"]
    with _proxied_response(monkeypatch, b"plain source\n", headers) as fetch:
        result = fetch()
    assert result["success"]
    assert result["content"] == "plain source\n"


def test_web_fetch_bounds_decompressed_size(monkeypatch):
    import gzip

    text = "hello gzip\n"
    with _proxied_response(
        monkeypatch, gzip.compress(text.encode()),
        {"Content-Type": "text/plain", "Content-Encoding": "gzip"},
    ) as fetch:
        assert fetch()["content"] == text

    bomb = gzip.compress(b"\0" * (tools.MAX_WEB_FETCH_BYTES * 4))
    with _proxied_response(
        monkeypatch, bomb, {"Content-Type": "text/plain", "Content-Encoding": "gzip"},
    ) as fetch:
        tracemalloc.start()
        try:
            result = fetch()
            _, peak = tracemalloc.get_traced_memory()
        finally:
            tracemalloc.stop()
    assert not result["success"]
    assert "exceeds" in result["error"]
    assert peak < tools.MAX_WEB_FETCH_BYTES * 3


def test_grep_files_files_only_fixed_strings_and_context_lines(tmp_path):
    (tmp_path / "b.py").write_text(
        "line1\nline2\ntarget = arr[0] + (a*b)\nline4\nline5\n",
        encoding="utf-8",
    )
    (tmp_path / "a.py").write_text(
        "intro\narr[0] + (a*b)\noutro\n",
        encoding="utf-8",
    )
    (tmp_path / "c.py").write_text("unrelated\n", encoding="utf-8")

    te = ToolExecutor(console=_SilentConsole(), work_dir=str(tmp_path))

    # Literal regex metacharacters with fixed_strings=True and files_only=True.
    files = te._grep_files("arr[0] + (a*b)", files_only=True, fixed_strings=True)
    assert files["success"]
    assert files["files_only"] is True
    assert files["matches"] == ["a.py", "b.py"]
    assert files["count"] == 2
    assert describe_tool_output("grep_files", files) == "2 files matched"

    # Context lines attach numbered before/after snippets per match.
    ctx = te._grep_files(
        "arr[0] + (a*b)", path="b.py", fixed_strings=True, context_lines=2
    )
    assert ctx["success"]
    assert ctx["count"] == 1
    match = ctx["matches"][0]
    assert match["line"] == 3
    assert match["before"] == ["1: line1", "2: line2"]
    assert match["after"] == ["4: line4", "5: line5"]

    # Out-of-range context_lines fails cleanly.
    bad = te._grep_files("line", context_lines=6)
    assert not bad["success"]
    assert "0 and 5" in bad["error"]
    assert not te._grep_files("line", context_lines=True)["success"]

    # Call description reflects the new flags.
    label = tools.describe_tool_call(
        "grep_files",
        {"pattern": "x[0]", "files_only": True, "fixed_strings": True, "context_lines": 2},
    )
    assert "files only" in label and "fixed strings" in label and "context 2" not in label
    ctx_label = tools.describe_tool_call(
        "grep_files", {"pattern": "x", "context_lines": 2}
    )
    assert "context 2" in ctx_label


def test_read_file_line_range_metadata_and_formatted_header(tmp_path):
    (tmp_path / "sample.txt").write_text("alpha\nbeta\ngamma\ndelta\n", encoding="utf-8")
    (tmp_path / "empty.txt").write_text("", encoding="utf-8")

    te = ToolExecutor(console=_SilentConsole(), work_dir=str(tmp_path))

    whole = te._read_file("sample.txt")
    assert whole["start_line"] == 1
    assert whole["end_line"] == 4
    assert whole["total_lines"] == 4
    assert whole["total_lines_exact"] is True
    assert whole["content"] == "alpha\nbeta\ngamma\ndelta\n"
    assert format_tool_result(whole).startswith("[sample.txt: lines 1-4 of 4]\nalpha\n")

    window = te._read_file("sample.txt", offset=2, limit=2)
    assert (window["start_line"], window["end_line"], window["total_lines"]) == (2, 3, 4)
    assert format_tool_result(window).startswith("[sample.txt: lines 2-3 of 4]\nbeta\ngamma\n")

    past_eof = te._read_file("sample.txt", offset=50)
    assert (past_eof["start_line"], past_eof["end_line"], past_eof["total_lines"]) == (50, 0, 4)
    assert format_tool_result(past_eof) == "[sample.txt: no lines at offset 50 (total 4 lines)]"

    empty = te._read_file("empty.txt")
    assert (empty["start_line"], empty["end_line"], empty["total_lines"]) == (1, 0, 0)
    assert format_tool_result(empty) == "[empty.txt: empty file (0 lines)]"


def test_remove_file_requires_recursive_for_directories(tmp_path):
    sub = tmp_path / "folder"
    sub.mkdir()
    (sub / "inside.txt").write_text("keep", encoding="utf-8")
    empty_dir = tmp_path / "empty"
    empty_dir.mkdir()

    te = ToolExecutor(console=_SilentConsole(), work_dir=str(tmp_path))

    refused = te._remove_file("folder")
    assert not refused["success"]
    assert "recursive=true" in refused["error"]
    assert (sub / "inside.txt").exists()

    refused_empty = te._remove_file("empty")
    assert not refused_empty["success"]
    assert empty_dir.exists()

    removed = te._remove_file("folder", recursive=True)
    assert removed["success"]
    assert not sub.exists()
    assert "recursive" in tools.describe_tool_call(
        "remove_file", {"file": "folder", "recursive": True}
    )


def test_process_exit_notification_includes_multiline_tail(tmp_path):
    te, broker = _executor_with_inbox(tmp_path)
    script = tmp_path / "fail.py"
    script.write_text(
        "for i in range(1, 26):\n"
        "    print(f'\\x1b[31mline {i}\\x1b[0m')\n"
        "raise SystemExit(1)\n",
        encoding="utf-8",
    )
    started = te.execute(
        "start_process",
        {"command": f"python {script.name}", "label": "failing-job"},
    )
    try:
        _wait_until(lambda: broker.inbox_size == 1)
        events, _ = broker.drain_events()
        text = events[0].text
        assert "Exited with code 1" in text
        assert "Last 20 output lines:" in text
        # Kept the newest 20 lines (6..25) with ANSI stripped.
        assert "line 5\n" not in text
        assert "line 6" in text and "line 25" in text
        assert "\x1b[" not in text
    finally:
        te.shutdown_processes()


def test_output_watcher_exit_notification_does_not_repeat_tail(tmp_path):
    te, broker = _executor_with_inbox(tmp_path)
    script = tmp_path / "lines.py"
    script.write_text("for i in range(5):\n    print(f'line {i}')\n", encoding="utf-8")
    started = te.execute(
        "start_process", {"command": f"python -u {script.name}", "notify": "output"}
    )
    try:
        record = te._processes[started["process_id"]]
        _wait_until(lambda: record["exit_handled"])
        events, _ = broker.drain_events()
        exit_text = next(e.text for e in events if "Exited with code" in e.text)
        assert "output lines:" not in exit_text
        assert "Last output line: line 4" in exit_text
    finally:
        te.shutdown_processes()


def test_cancel_watcher_shares_one_keyboard_monitor_across_threads(monkeypatch):
    from ene.utils import interrupt

    started = threading.Event()
    release = threading.Event()
    watch_calls = 0

    def fake_watch(stop: threading.Event) -> bool:
        nonlocal watch_calls
        watch_calls += 1
        started.set()
        release.wait(2)
        return not stop.is_set()

    monkeypatch.setattr(interrupt, "_can_watch", lambda: True)
    monkeypatch.setattr(interrupt, "_watch_for_cancel", fake_watch)

    with interrupt.CancelWatcher() as w1, interrupt.CancelWatcher() as w2:
        assert started.wait(1)
        assert watch_calls == 1
        release.set()
        _wait_until(lambda: w1.is_cancelled and w2.is_cancelled)
    assert watch_calls == 1


# -- update_plan / ask_user ------------------------------------------------


def _interactive_executor(tmp_path):
    from ene.ui import AgentConsole
    from ene.utils.io import PromptBroker

    hub = EventHub()
    events = []
    hub.add_listener(events.append)
    console = AgentConsole(hub, render_terminal=False)
    console.prompt_broker = PromptBroker(hub)
    return ToolExecutor(console=console, work_dir=str(tmp_path)), events


def _plan(*statuses):
    return [{"step": f"Step {index}", "status": status} for index, status in enumerate(statuses, 1)]


def test_update_plan_publishes_the_plan_and_summarizes_the_change(tmp_path):
    from ene.tools.formatting import describe_tool_output

    te, events = _interactive_executor(tmp_path)
    first = te.execute("update_plan", {"plan": _plan("in_progress", "pending", "pending")})
    assert first["content"] == "Plan updated (0/3 completed)."
    second = te.execute("update_plan", {
        "plan": _plan("completed", "in_progress", "pending"), "explanation": " Found  it ",
    })
    assert second["plan_summary"] == "✓ Step 1 · → Step 2 (1/3)"
    assert describe_tool_output("update_plan", second) == "✓ Step 1 · → Step 2 (1/3)"
    assert te.plan == _plan("completed", "in_progress", "pending")
    updates = [event.data for event in events if event.type == "plan_update"]
    assert updates[-1] == {"plan": te.plan, "explanation": "Found it", "replay": False}


def test_update_plan_clears_with_an_empty_plan(tmp_path):
    te, events = _interactive_executor(tmp_path)
    te.execute("update_plan", {"plan": _plan("in_progress", "pending")})
    result = te.execute("update_plan", {"plan": []})
    assert result["success"] is True
    assert result["content"] == "Plan updated (cleared)."
    assert result["plan_summary"] == "Plan cleared"
    assert te.plan == []
    assert [event.data["plan"] for event in events if event.type == "plan_update"][-1] == []


@pytest.mark.parametrize(
    ("plan", "message"),
    [
        ("steps", "must be a list"),
        (_plan("in_progress", "in_progress"), "At most one"),
        ([{"step": " ", "status": "pending"}], "non-empty step"),
        ([{"step": "A", "status": "done"}], "status must be one of"),
        ([{"step": "A", "status": "pending"}, {"step": "A", "status": "pending"}], "duplicates"),
        ([{"step": "x" * 201, "status": "pending"}], "exceeds"),
        (_plan(*["pending"] * 21), "at most 20"),
    ],
)
def test_update_plan_rejects_invalid_plans_without_changing_state(tmp_path, plan, message):
    te, events = _interactive_executor(tmp_path)
    result = te.execute("update_plan", {"plan": plan})
    assert result["success"] is False and message in result["error"]
    assert te.plan == []
    assert not [event for event in events if event.type == "plan_update"]


def _answer_when_open(broker, answer):
    def run():
        deadline = time.monotonic() + 5
        while broker.active is None and time.monotonic() < deadline:
            time.sleep(0.01)
        prompt = broker.active
        if answer is None:
            broker.cancel(prompt.id)
        else:
            broker.resolve(prompt.id, answer)

    thread = threading.Thread(target=run)
    thread.start()
    return thread


def test_ask_user_cannot_run_in_an_autonomous_executor(tmp_path):
    te, events = _interactive_executor(tmp_path)
    te.interactive = False
    result = te.execute("ask_user", {"question": "Which?", "options": ["A", "B"]})
    assert result == {"error": "Unknown tool: ask_user", "success": False}
    assert not [event for event in events if event.type == "prompt_open"]


def test_ask_user_returns_the_validated_answer(tmp_path):
    from ene.tools.formatting import describe_tool_output, format_tool_result
    from ene.utils.io import encode_choice_answer

    te, events = _interactive_executor(tmp_path)
    thread = _answer_when_open(
        te.console.prompt_broker, encode_choice_answer(["Blocking"], "and log it")
    )
    result = te.execute("ask_user", {
        "question": "Which design?",
        "options": [
            {"label": " Blocking ", "description": "reuse the broker"},
            {"label": "Ending"},
        ],
        "multiple": True,
    })
    thread.join(timeout=5)
    assert result["success"] is True
    assert result["selected"] == ["Blocking"] and result["other"] == "and log it"
    assert format_tool_result(result) == "User selected: Blocking\nUser answered: and log it"
    assert describe_tool_output("ask_user", result) == "Answer: Blocking; and log it"
    opened = next(event.data for event in events if event.type == "prompt_open")
    assert opened["kind"] == "choice"
    assert opened["options"][0] == {"label": "Blocking", "description": "reuse the broker"}
    assert opened["allow_other"] is True


def test_ask_user_dismissal_interrupts_the_turn(tmp_path):
    te, _ = _interactive_executor(tmp_path)
    thread = _answer_when_open(te.console.prompt_broker, None)
    result = te.execute("ask_user", {"question": "Q?", "options": ["A", "B"]})
    thread.join(timeout=5)
    assert result["success"] is False and result["interrupted"] is True
    assert "dismissed" in result["error"]


@pytest.mark.parametrize(
    ("args", "message"),
    [
        ({"question": "", "options": ["A", "B"]}, "question"),
        ({"question": "Q?", "options": ["A"]}, "2-6"),
        ({"question": "Q?", "options": ["A", "B", "C", "D", "E", "F", "G"]}, "2-6"),
        ({"question": "Q?", "options": ["A", "A"]}, "duplicates"),
        ({"question": "Q?", "options": [{"label": ""}, "B"]}, "label"),
    ],
)
def test_ask_user_validates_before_asking(tmp_path, args, message):
    te, events = _interactive_executor(tmp_path)
    result = te.execute("ask_user", args)
    assert result["success"] is False and message in result["error"]
    assert not [event for event in events if event.type == "prompt_open"]


def test_ask_user_without_a_broker_reports_no_user(tmp_path):
    te = ToolExecutor(console=_SilentConsole(), work_dir=str(tmp_path))
    result = te.execute("ask_user", {"question": "Q?", "options": ["A", "B"]})
    assert result["success"] is False and "No user" in result["error"]


def test_ask_user_is_not_advertised_to_autonomous_runs():
    from ene.tools.registry import ToolRegistry

    registry = ToolRegistry()

    def names(**kwargs):
        return {
            schema["function"]["name"]
            for schema in registry.advertised(persona_tools=None, supports_image=False, **kwargs)
        }

    assert {"ask_user", "update_plan"} <= names()
    assert "ask_user" not in names(interactive=False)
    assert "update_plan" in names(interactive=False)
    assert not registry.get("ask_user").concurrency_safe


def test_registry_inspect_reports_advertised_and_hidden_reasons():
    from ene.tools.registry import ToolRegistry

    registry = ToolRegistry()
    registry.register_skill("demo", [{
        "schema": {
            "type": "function",
            "function": {
                "name": "demo_ping",
                "description": "Ping demo.",
                "parameters": {"type": "object", "properties": {}},
            },
        },
        "run": lambda _ex: {"success": True},
    }])

    entries = {
        spec.name: (advertised, reasons)
        for spec, advertised, reasons in registry.inspect(
            persona_tools=frozenset({"read_file", "read_image", "ask_user"}),
            supports_image=False,
            interactive=False,
            delegation=False,
            peers=False,
        )
    }

    assert entries["read_file"] == (True, ())
    assert entries["read_image"] == (False, ("model does not support images",))
    assert entries["ask_user"] == (False, ("exec mode",))
    assert entries["exec_command"] == (False, ("blocked by persona",))
    assert entries["subagent"] == (False, ("blocked by persona", "delegation disabled"))
    assert entries["list_peers"] == (False, ("blocked by persona", "no peer inbox"))
    assert entries["demo_ping"] == (False, ("blocked by persona",))

    advertised_names = {
        schema["function"]["name"]
        for schema in registry.advertised(
            persona_tools=frozenset({"read_file", "read_image", "ask_user"}),
            supports_image=False,
            interactive=False,
            delegation=False,
            peers=False,
        )
    }
    assert advertised_names == {"read_file"}
