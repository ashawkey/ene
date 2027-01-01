"""CLI entry point for ene: terminal-based AI agent.

Usage:
    ene [NAME] [OPTIONS]
    ene {new,resume,r,models,list,ls,l,attach,a,kill,k,star,unstar,status,clean,hub,update,lib} ...
"""

import argparse
import json
import os
import subprocess
import sys
import time
from importlib.metadata import PackageNotFoundError, distribution
from dataclasses import asdict, dataclass
from pathlib import Path
from urllib.parse import urlparse
from urllib.request import url2pathname

from rich import box
from rich.cells import cell_len
from rich.table import Table

from ene.backend import LLMAgent
from ene.backend.sessions import _session_choice_labels
from ene.config import CONFIG_PATH, conf
from ene.model_config import resolve_session_model
from ene.models import MODEL_CATALOG, REASONING_EFFORTS, ReasoningEffort, resolve_model_profile
from ene.providers import provider_names
from ene.tools.process_manager import format_background_counts
from ene.ui import AgentConsole


# ---------------------------------------------------------------------------
# CLI flags
# ---------------------------------------------------------------------------

@dataclass
class Args:
    """Terminal-based AI agent with tool-use, web access, and shell execution."""
    model: str = ""
    base_url: str | None = None
    api_key: str | None = None
    api_key_env: str | None = None
    api: str | None = None
    model_profile: str | None = None
    context_length: int | None = None
    max_output_tokens: int | None = None
    persona: str = ""  # persona to run as (see /persona; default: coder)
    verbose: bool = False
    stream: bool = True  # stream the response token-by-token as it is generated
    reasoning_effort: ReasoningEffort | None = None  # defaults to model config, then high

    resume: str | None = None  # saved session ID to resume
    name: str = ""
    port: int = 8765


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

def get_agent(args: Args) -> "LLMAgent | None":
    """Create an LLMAgent from parsed arguments, or ``None`` if misconfigured."""
    console = AgentConsole()
    openai_conf = conf.get("openai", {})
    available_providers = provider_names()

    def model_config(alias: str, purpose: str = "") -> dict:
        label = f"{purpose.capitalize()} model" if purpose else "Model"
        model_conf = openai_conf.get(alias)
        if not isinstance(model_conf, dict):
            models = ", ".join(openai_conf)
            raise ValueError(
                f"{label} '{alias}' not found in config: {CONFIG_PATH}. "
                f"Available: {models}"
            )
        provider = model_conf.get("provider", "openai")
        if provider not in available_providers:
            available = ", ".join(available_providers)
            raise ValueError(
                f"Unknown {purpose + ' ' if purpose else ''}provider '{provider}'. "
                f"Available: {available}"
            )
        return model_conf

    try:
        model_options = resolve_session_model(asdict(args), conf)
        args.model = model_options["model_alias"] or model_options["model"]
        for purpose in ("recap", "summary"):
            config_key = f"{purpose}_model"
            alias = conf.get(config_key)
            if alias is None:
                continue
            if not isinstance(alias, str) or not alias.strip():
                raise ValueError(f"'{config_key}' must be a non-empty model alias")
            model_config(alias.strip(), purpose)
    except ValueError as e:
        console.error(str(e))
        return None

    try:
        agent = LLMAgent(
            **model_options,
            verbose=args.verbose,
            stream=args.stream,
            persona=args.persona,
            console=console,
        )
    except ValueError as e:
        console.error(f"Invalid provider configuration for '{args.model}': {e}")
        return None
    return agent


def _pick_session(console: AgentConsole) -> str | None:
    """List saved sessions and let the user pick one interactively."""
    from ene.session_store import saved_session_summaries
    from ene.utils import get_ene_dir

    sessions_dir = get_ene_dir() / "sessions"
    summaries = saved_session_summaries()
    if not summaries:
        console.system(f"No saved sessions in {sessions_dir}")
        return None

    rows: list[tuple[str, object, object, str]] = [
        (
            f"{summary['name']} ({summary['id']})" if summary["name"] else summary["id"],
            summary["message_count"],
            summary["round_id"],
            summary["last_user_message"],
        )
        for summary in summaries
    ]
    entries = [summary["id"] for summary in summaries]
    choice_labels = _session_choice_labels(rows, max(1, console.width - 4))
    picked = console.select(
        message="Pick a session to resume",
        choices=choice_labels,
    )
    if picked is None:
        return None

    for i, label in enumerate(choice_labels):
        if label == picked:
            return entries[i]

    console.error("Invalid selection.")
    return None


# ---------------------------------------------------------------------------
# Commands
# ---------------------------------------------------------------------------

def _output_table(title: str) -> Table:
    """Create the shared borderless CLI table style."""
    return Table(
        title=title,
        title_style="bold",
        title_justify="left",
        box=box.SIMPLE_HEAD,
        header_style="bold",
        pad_edge=False,
    )


def cmd_models():
    console = AgentConsole()
    openai_conf = conf.get("openai", {})

    if not openai_conf:
        exists = CONFIG_PATH.exists()
        console.error(f"No models found in config: {CONFIG_PATH}")
        if not exists:
            console.print(
                f"Config file does not exist. Create it at:\n  {CONFIG_PATH}\n\n"
                "Example:\n"
                "openai:\n"
                "  my-model:\n"
                "    model: gpt-4o\n"
                "    api_key: sk-...\n"
                "    base_url: https://api.openai.com/v1"
            )
        else:
            console.print("Please add model configurations under the 'openai' key.")
        return

    table = _output_table("Available models")
    table.add_column("Name", style="cyan", no_wrap=True)
    table.add_column("Model")
    table.add_column("Provider", style="dim")
    table.add_column("API", style="dim")
    table.add_column("Base URL", style="dim")
    table.add_column("Context", style="green", justify="right")
    table.add_column("Thinking")

    for name, model_conf in openai_conf.items():
        model_id = model_conf.get("model", name)
        profile = resolve_model_profile(model_id, model_conf.get("model_profile"))
        context_length = model_conf.get("context_length", profile.context_length)
        ctx = f"{context_length // 1000}K"
        table.add_row(
            name,
            model_id,
            model_conf.get("provider", "openai"),
            "responses" if model_conf.get("provider") == "openai-codex"
            else model_conf.get("api", "chat_completions"),
            model_conf.get("base_url", "N/A"),
            ctx,
            f"{profile.reasoning or '-'} / {model_conf.get('reasoning_effort', 'high')}",
        )

    console.table(table)


def cmd_storage():
    """Show allocated disk usage for each entry in the project .ene directory."""
    from ene.utils.storage import ene_storage_dir, format_size, storage_entries

    console = AgentConsole()
    root = ene_storage_dir()
    entries = storage_entries()
    if not entries:
        console.system(f"No storage found in {root}")
        return

    table = _output_table(f"Project storage: {root}")
    table.add_column("Entry", style="cyan")
    table.add_column("Type", style="dim")
    table.add_column("Size", justify="right", style="green")
    table.add_column("Default clean", style="dim")
    for entry in entries:
        table.add_row(
            entry.name,
            "directory" if entry.is_dir else "file",
            format_size(entry.size),
            "yes" if entry.default_clean else "no",
        )
    table.add_section()
    table.add_row("Total", "", format_size(sum(entry.size for entry in entries)), "", style="bold")
    console.table(table)


def cmd_clean(
    names: list[str] | None = None, *, history: bool = False, dry_run: bool = False,
):
    """Remove disposable storage, selected entries, or conversation history."""
    from ene.utils.storage import (
        clean_storage,
        cleanable_entries,
        format_size,
        ene_storage_dir,
        storage_entries,
    )

    console = AgentConsole()
    if names:
        available = {entry.name: entry for entry in storage_entries(names=names)}
        unknown = sorted(set(names) - available.keys())
        if unknown:
            raise ValueError(f"Storage entry not found: {', '.join(unknown)}")
        entries = [available[name] for name in dict.fromkeys(names)]
    else:
        entries = cleanable_entries()

    if history and "sessions" not in (names or []):
        entries.extend(storage_entries(names={"sessions"}))

    if not entries:
        console.system(f"Nothing to clean in {ene_storage_dir()}")
        return

    size = clean_storage(entries=entries, dry_run=dry_run)
    cleaned = ", ".join(entry.name for entry in entries)
    action = "Would clean" if dry_run else "Cleaned"
    console.system(f"{action} {format_size(size)} ({cleaned}) from {ene_storage_dir()}")


def _editable_source() -> Path | None:
    """Return the source directory for a PEP 610 editable install."""
    try:
        direct_url_text = distribution("ene-agent").read_text("direct_url.json")
    except PackageNotFoundError:
        return None
    if not direct_url_text:
        return None

    direct_url = json.loads(direct_url_text)
    if not direct_url.get("dir_info", {}).get("editable", False):
        return None

    parsed = urlparse(direct_url["url"])
    if parsed.scheme != "file":
        raise RuntimeError(f"Unsupported editable install URL: {direct_url['url']}")
    return Path(url2pathname(parsed.path))


def cmd_update() -> int:
    console = AgentConsole()
    source = _editable_source()

    if source is not None:
        console.system(f"Updating editable install in {source}")
        command = ["git", "-C", str(source), "pull"]
        action = "git pull"
        commands = [command]
    else:
        console.system("Replacing installed ene with the latest source")
        action = "ene update"
        commands = [
            [sys.executable, "-m", "pip", "uninstall", "-y", "ene-agent"],
            [
                sys.executable,
                "-m",
                "pip",
                "install",
                "ene-agent @ git+https://github.com/ashawkey/ene.git",
            ],
        ]

    for command in commands:
        result = subprocess.run(command)
        if result.returncode != 0:
            console.error(f"{action} failed (exit code {result.returncode}).")
            return result.returncode

    console.system("ene updated successfully.")
    return 0


def cmd_hub(args: Args):
    """Run the standalone web hub (owns the public port)."""
    console = AgentConsole()
    from ene.hub import Hub, discover_hub

    running = discover_hub(args.port)
    if running and int(running.get("port", 0)) == args.port:
        console.error(
            f"A hub is already running at "
            f"http://{running.get('host', '127.0.0.1')}:{running.get('port')}"
        )
        return

    try:
        hub = Hub(port=args.port, token=conf.get("ene_web_token"), console=console)
        hub.start()
    except Exception as exc:
        console.error(f"Could not start hub: {exc}")
        return

    console.system("ene hub running at:")
    console.system(f"  IPv4: {hub.ipv4_url}")
    console.system(f"  FQDN: {hub.fqdn_url}")
    console.local(f"[bold yellow]Web access token:[/bold yellow] {hub.token}")
    console.system("Create, attach, and detach sessions from the browser.")
    console.system("Press Ctrl+C to stop the hub.")
    try:
        while True:
            time.sleep(1)
    except KeyboardInterrupt:
        pass
    finally:
        hub.stop()
        console.system("Hub stopped.")


def _live_state(record: dict) -> str:
    if record.get("awaiting_input"):
        return "input"
    if record.get("busy"):
        return "working"
    if record.get("needs_attention", not record.get("busy")):
        return "done"
    return "waiting"


_LIVE_STATE_LABELS = {
    "input": "? needs answer",
    "working": "● working",
    "done": "✓ done",
    "waiting": "○ waiting",
}


def _background_marker(record: dict) -> str:
    """``↻`` watchers that can wake the session, ``⚙`` silent processes."""
    def count(key: str) -> int:
        value = record.get(key)
        return value if isinstance(value, int) and not isinstance(value, bool) else 0

    marker = format_background_counts(count("watchers"), count("background"))
    return f" {marker}" if marker else ""


def _live_status_label(record: dict) -> str:
    return _LIVE_STATE_LABELS[_live_state(record)] + _background_marker(record)


def _live_picker_sort_key(record: dict) -> tuple[int, float]:
    """Put completed work first, newest status transitions first."""
    return (
        0 if _live_state(record) == "done" else 1,
        -float(record.get("state_changed_at", record.get("created_at", 0))),
    )


def _live_choice_labels(rows: list[tuple[str, str, str]], identifiers: list[str]) -> list[str]:
    """Format live-session choices as aligned, borderless rows."""
    name_width = max(cell_len(name) for name, _, _ in rows)
    state_width = max(cell_len(state) for _, state, _ in rows)
    labels = [
        f"{name}{' ' * (name_width - cell_len(name))}  "
        f"{state}"
        f"{' ' * (state_width - cell_len(state)) + '  ' + workspace if workspace else ''}"
        for name, state, workspace in rows
    ]
    # The selector returns the rendered string, not the row index.
    if len(set(labels)) != len(labels):
        return [f"{label}  [{key}]" if key else label for label, key in zip(labels, identifiers, strict=True)]
    return labels


def _pick_live_record(
    console: AgentConsole,
    *,
    exclude: str = "",
    allow_cancel: bool = False,
    current_record: dict | None = None,
) -> dict | None:
    from ene.live import list_records

    records = sorted(
        (
            record for record in list_records()
            if record.get("runtime_id") != exclude
            and record.get("status", "ready") == "ready"
            and not record.get("attached")
        ),
        key=_live_picker_sort_key,
    )
    if not records:
        console.system("No detached live sessions available.")
        return None
    rows = [
        (
            record.get("name") or str(record["runtime_id"])[:8],
            _live_status_label(record),
            record.get("workspace", ""),
        )
        for record in records
    ]
    if allow_cancel:
        if current_record:
            current_name = (
                current_record.get("name")
                or str(current_record.get("runtime_id", ""))[:8]
            )
            rows.append(("Cancel", f"stay in {current_name}", ""))
        else:
            rows.append(("Cancel", "", ""))
    identifiers = [r["runtime_id"] for r in records]
    choices = _live_choice_labels(rows, identifiers + ([""] if allow_cancel else []))
    cancel_choice = choices[-1] if allow_cancel else ""
    message = "Switch to a session" if current_record else "Attach to a session"
    picked = console.select_terminal(message, choices)
    if picked is None or (allow_cancel and picked == cancel_choice):
        return None
    return records[choices.index(picked)]


def _attach_live(record: dict) -> None:
    from ene.live import start_session
    from ene.live_terminal import LiveTerminal

    switched = False
    while record is not None:
        def start_new(name: str) -> dict:
            options = dict(record.get("options", {}))
            if options.get("base_url") is not None:
                # A temporary connection belongs only to its original live session.
                for key in ("model", "base_url", "api", "model_profile", "context_length", "max_output_tokens"):
                    options.pop(key, None)
            options["resume"] = None
            return start_session(
                name=name, workspace=record["workspace"], options=options
            )

        terminal = LiveTerminal(
            record,
            switch_picker=lambda: _pick_live_record(
                AgentConsole(),
                exclude=str(record.get("runtime_id", "")),
                allow_cancel=True,
                current_record=record,
            ),
            new_session=start_new,
        )
        terminal.force_startup_panel = switched
        action, name = terminal.run()
        if action == "switch":
            record = terminal.switch_record
            switched = True
        elif action == "new":
            record = terminal.new_record
            switched = False
        else:
            return


def cmd_chat(args: Args):
    from ene.live import LiveError, start_session

    console = AgentConsole()
    session_id: str | None = args.resume
    if session_id == "":
        session_id = _pick_session(console)
        if session_id is None:
            return
    options = {
        "model": args.model,
        "persona": args.persona,
        "verbose": args.verbose,
        "stream": args.stream,
        "reasoning_effort": args.reasoning_effort,
        "resume": session_id,
    }
    overrides = {
        key: getattr(args, key)
        for key in ("base_url", "api_key", "api_key_env", "api", "model_profile", "context_length", "max_output_tokens")
        if getattr(args, key) is not None
    }
    options.update(overrides)
    try:
        if overrides:
            # Validate overrides before spawning; resolve an environment key only in memory.
            model_options = resolve_session_model(options, conf)
            options.pop("api_key_env", None)
            if args.base_url is not None:
                options["api_key"] = model_options["api_key"]
        record = start_session(name=args.name, workspace=os.getcwd(), options=options)
        _attach_live(record)
    except (LiveError, ValueError) as exc:
        console.error(str(exc))


def cmd_live_list() -> None:
    from ene.live import list_records
    from ene.starred import starred_keys

    console = AgentConsole()
    records = list_records()
    if not records:
        console.system("No live sessions.")
        return
    starred = starred_keys()
    table = _output_table("Live sessions")
    table.add_column("Name", style="cyan")
    table.add_column("ID", style="dim")
    table.add_column("State")
    table.add_column("Model")
    table.add_column("Conversation", style="dim")
    table.add_column("Workspace", style="dim")
    for record in records:
        if record.get("status", "ready") != "ready":
            state = f"… {record.get('status', 'starting')}"
        elif record.get("attached"):
            owner = record.get("attached_by") or "terminal"
            activity = (
                "? needs answer" if record.get("awaiting_input")
                else "● working" if record.get("busy") else "○ waiting"
            )
            state = f"{activity}{_background_marker(record)} · attached ({owner})"
        else:
            state = _live_status_label(record)
        name = record.get("name") or "-"
        if (record.get("workspace", ""), record.get("conversation_id", "")) in starred:
            name = f"★ {name}"
        table.add_row(
            name, str(record.get("runtime_id", ""))[:8], state,
            record.get("model") or "-", record.get("conversation_id") or "-",
            record.get("workspace") or "-",
        )
    console.table(table)


def _starred_state_label(item: dict, live_by_id: dict[str, dict]) -> str:
    if item.get("live"):
        record = live_by_id.get(item.get("runtime_id", ""))
        if record is not None:
            if record.get("status", "ready") != "ready":
                return f"… {record.get('status', 'starting')}"
            if record.get("attached"):
                owner = record.get("attached_by") or "terminal"
                return f"● running · attached ({owner})"
            return f"● running ({_live_status_label(record)})"
        return "● running"
    if not item.get("available"):
        return "✕ missing"
    return "○ stopped"


def cmd_starred_list() -> None:
    from ene.live import list_records
    from ene.starred import describe_starred

    console = AgentConsole()
    live_records = list_records()
    items = describe_starred(live_records=live_records)
    if not items:
        console.system("No starred sessions.")
        return
    live_by_id = {str(r.get("runtime_id", "")): r for r in live_records}
    table = _output_table("Starred sessions")
    table.add_column("Name", style="cyan")
    table.add_column("State")
    table.add_column("Model")
    table.add_column("Conversation", style="dim")
    table.add_column("Workspace", style="dim")
    for item in items:
        table.add_row(
            item.get("name") or "-",
            _starred_state_label(item, live_by_id),
            item.get("model") or "-",
            item.get("conversation_id") or "-",
            item.get("workspace") or "-",
        )
    console.table(table)


def _pick_starred_session(
    console: AgentConsole, items: list[dict], live_records: list[dict], *, message: str
) -> dict | None:
    if not items:
        console.system("No starred sessions.")
        return None
    live_by_id = {str(r.get("runtime_id", "")): r for r in live_records}
    choices = _live_choice_labels([
        (
            item.get("name") or item["conversation_id"],
            _starred_state_label(item, live_by_id),
            item.get("workspace", ""),
        )
        for item in items
    ], [item["conversation_id"] for item in items])
    picked = console.select_terminal(message, choices)
    if picked is None:
        return None
    return items[choices.index(picked)]


def _launch_starred(
    args: Args, entry: dict, live_records: list[dict], console: AgentConsole
) -> None:
    from ene.live import LiveError, start_session
    from ene.starred import StarredError, build_resume_launch, sync_starred_metadata

    if entry.get("live"):
        live_record = next(
            (
                r for r in live_records
                if str(r.get("runtime_id", "")) == entry.get("runtime_id")
            ),
            None,
        )
        if live_record is not None:
            if live_record.get("status", "ready") != "ready":
                console.error(
                    f"Live session is still {live_record.get('status', 'starting')}."
                )
                return
            _attach_live(live_record)
            return

    overrides: dict = {
        "model": args.model,
        "persona": args.persona,
        "verbose": args.verbose,
        "stream": args.stream,
        "reasoning_effort": args.reasoning_effort,
        "name": args.name,
    }
    temp_overrides = {
        key: getattr(args, key)
        for key in (
            "base_url", "api_key", "api_key_env", "api",
            "model_profile", "context_length", "max_output_tokens",
        )
        if getattr(args, key) is not None
    }
    overrides.update(temp_overrides)
    try:
        name, workspace, options = build_resume_launch(entry, overrides=overrides)
        if temp_overrides:
            model_options = resolve_session_model(options, conf)
            options.pop("api_key_env", None)
            if args.base_url is not None:
                options["api_key"] = model_options["api_key"]
        record = start_session(name=name, workspace=workspace, options=options)
        sync_starred_metadata(workspace, entry["conversation_id"], resumed=True)
        _attach_live(record)
    except (StarredError, LiveError, ValueError) as exc:
        console.error(str(exc))


def cmd_resume_starred(args: Args, identifier: str | None) -> None:
    from ene.live import list_records
    from ene.starred import StarredError, describe_starred, resolve_starred

    console = AgentConsole()
    live_records = list_records()
    items = describe_starred(live_records=live_records)
    if identifier:
        try:
            entry = resolve_starred(identifier, entries=items)
        except StarredError as exc:
            console.error(str(exc))
            return
    else:
        entry = _pick_starred_session(
            console, items, live_records, message="Pick a starred session to resume"
        )
        if entry is None:
            return
    _launch_starred(args, entry, live_records, console)


def cmd_star(identifier: str | None) -> None:
    from ene.live import LiveError, LiveNotFoundError, is_runtime_id, list_records, resolve
    from ene.session_store import saved_session_summaries
    from ene.starred import StarredError, star_from_record, star_session, starred_keys

    console = AgentConsole()
    if identifier:
        try:
            record = resolve(identifier, fuzzy_name=True)
        except LiveNotFoundError as live_exc:
            if is_runtime_id(identifier.strip()):
                console.error(str(live_exc))
                return
            summaries = saved_session_summaries()
            exact = [
                s for s in summaries
                if s["id"] == identifier or (s["name"] and s["name"] == identifier)
            ]
            if len(exact) == 1:
                summary = exact[0]
                try:
                    entry, created = star_session(
                        workspace=os.getcwd(),
                        conversation_id=summary["id"],
                        name=summary.get("name", ""),
                    )
                except StarredError as exc:
                    console.error(str(exc))
                    return
                label = entry.get("name") or entry["conversation_id"]
                console.system(
                    f"Starred '{label}'." if created else f"'{label}' is already starred."
                )
                return
            console.error(str(live_exc))
            return
        except LiveError as exc:
            console.error(str(exc))
            return
        try:
            entry, created = star_from_record(record)
        except StarredError as exc:
            console.error(str(exc))
            return
        label = entry.get("name") or entry["conversation_id"]
        console.system(
            f"Starred '{label}'." if created else f"'{label}' is already starred."
        )
        return

    starred = starred_keys()
    records = sorted(
        (
            r for r in list_records()
            if r.get("status", "ready") == "ready"
            and r.get("conversation_id")
            and (r.get("workspace", ""), r.get("conversation_id", "")) not in starred
        ),
        key=_live_picker_sort_key,
    )
    if not records:
        console.system("No unstarred live sessions available.")
        return
    choices = _live_choice_labels([
        (
            r.get("name") or str(r["runtime_id"])[:8],
            _live_status_label(r),
            r.get("workspace", ""),
        )
        for r in records
    ], [r["runtime_id"] for r in records])
    picked = console.select_terminal("Pick a session to star", choices)
    if picked is None:
        return
    record = records[choices.index(picked)]
    try:
        entry, _ = star_from_record(record)
    except StarredError as exc:
        console.error(str(exc))
        return
    label = entry.get("name") or entry["conversation_id"]
    console.system(f"Starred '{label}'.")


def cmd_unstar(identifier: str | None) -> None:
    from ene.live import LiveError, is_runtime_id, list_records, resolve
    from ene.starred import (
        StarredError,
        StarredNotFoundError,
        describe_starred,
        resolve_starred,
        unstar_session,
    )

    console = AgentConsole()
    live_records = list_records()
    if identifier and is_runtime_id(identifier.strip()):
        address = identifier.strip().lower()
        entry = next((r for r in live_records if r["runtime_id"] == address), None)
        if entry is None:
            console.error(f"Live session not found: {address}")
            return
    elif identifier:
        try:
            entry = resolve_starred(identifier, entries=describe_starred(live_records=live_records))
        except StarredNotFoundError:
            try:
                entry = resolve(identifier, fuzzy_name=True)
            except LiveError as exc:
                console.error(str(exc))
                return
        except StarredError as exc:
            console.error(str(exc))
            return
    else:
        items = describe_starred(live_records=live_records)
        entry = _pick_starred_session(
            console, items, live_records, message="Pick a starred session to remove"
        )
        if entry is None:
            return
    conversation_id = entry.get("conversation_id", "")
    if conversation_id and unstar_session(entry["workspace"], conversation_id):
        label = entry.get("name") or conversation_id
        console.system(f"Unstarred '{label}'.")
    else:
        console.error(f"Session is not starred: {identifier or conversation_id}")


def cmd_attach(identifier: str | None) -> None:
    from ene.live import LiveError, resolve

    try:
        record = (
            resolve(identifier, fuzzy_name=True)
            if identifier else _pick_live_record(AgentConsole())
        )
        if record is not None:
            _attach_live(record)
    except LiveError as exc:
        AgentConsole().error(str(exc))


def _pick_live_records_to_kill(console: AgentConsole) -> list[dict]:
    from ene.live import list_records

    records = sorted(
        (r for r in list_records() if r.get("status", "ready") == "ready"),
        key=_live_picker_sort_key,
    )
    if not records:
        console.system("No live sessions available.")
        return []
    choices = _live_choice_labels([
        (
            record.get("name") or str(record["runtime_id"])[:8],
            _live_status_label(record),
            record.get("workspace", ""),
        )
        for record in records
    ], [r["runtime_id"] for r in records])
    picked = console.checkbox_terminal("Kill sessions", choices)
    if not picked:
        return []
    return [records[choices.index(choice)] for choice in picked]


def cmd_kill(identifier: str | None) -> None:
    from ene.live import LiveError, kill_session, resolve

    console = AgentConsole()
    if identifier:
        try:
            records = [resolve(identifier)]
        except LiveError as exc:
            console.error(str(exc))
            return
    else:
        records = _pick_live_records_to_kill(console)

    for record in records:
        label = record.get("name") or str(record.get("runtime_id", ""))[:8]
        try:
            kill_session(record)
            console.system(f"Killed session '{label}'.")
        except LiveError as exc:
            console.error(f"Could not kill session '{label}': {exc}")


def cmd_notify(identifier: str, text: str | None, source: str) -> int:
    from ene.live import LiveError, notify_session, resolve

    console = AgentConsole()
    if text is None or text == "-":
        text = sys.stdin.read()
    try:
        notify_session(resolve(identifier), text, source)
    except LiveError as exc:
        console.error(str(exc))
        return 1
    return 0


# ---------------------------------------------------------------------------
# Entry point
# ---------------------------------------------------------------------------

def _add_session_options(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("--model", default="", help="configured alias, or server model ID with --base-url")
    parser.add_argument("--base-url", help="temporary OpenAI-compatible endpoint (include /v1 if required)")
    credentials = parser.add_mutually_exclusive_group()
    credentials.add_argument("--api-key", help="temporary endpoint API key (prefer --api-key-env)")
    credentials.add_argument("--api-key-env", metavar="VAR", help="environment variable containing the endpoint API key")
    parser.add_argument("--api", choices=("chat_completions", "responses"), help="temporary endpoint API (default: chat_completions)")
    parser.add_argument("--model-profile", choices=[name for name, _ in MODEL_CATALOG], help="use an exact catalog profile instead of inferring from the model ID")
    parser.add_argument("--context-length", type=int, help="override the context window in tokens (positive integer)")
    parser.add_argument("--max-output-tokens", type=int, help="override the output token limit (positive integer)")
    parser.add_argument("--persona", default="", help="persona name or unique prefix to run as")
    parser.add_argument("--verbose", action="store_true", help="show detailed output")
    stream = parser.add_mutually_exclusive_group()
    stream.add_argument("--stream", dest="stream", action="store_true", help="stream responses (default)")
    stream.add_argument("--no-stream", dest="stream", action="store_false", help="do not stream responses")
    parser.set_defaults(stream=True)
    parser.add_argument("--reasoning-effort", choices=REASONING_EFFORTS)


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="ene", description="Terminal AI agent with an optional synchronized Web UI"
    )
    commands = parser.add_subparsers(dest="command")

    new = commands.add_parser("new", help="start a new session")
    new.add_argument("name", nargs="?", default="", metavar="NAME")
    _add_session_options(new)
    resume = commands.add_parser(
        "resume", aliases=["r"], help="resume a saved session"
    )
    resume.add_argument("session", nargs="?", metavar="SESSION_ID")
    resume.add_argument(
        "--starred",
        action="store_true",
        help="resume a starred session from any workspace",
    )
    _add_session_options(resume)
    commands.add_parser("models", help="list configured models")
    ls_cmd = commands.add_parser("list", aliases=["ls", "l"], help="list live sessions")
    ls_cmd.add_argument(
        "--starred",
        action="store_true",
        help="list starred sessions (including stopped ones)",
    )
    attach = commands.add_parser(
        "attach", aliases=["a"], help="attach to a live session"
    )
    attach.add_argument("session", nargs="?", metavar="NAME_OR_ID")
    kill = commands.add_parser(
        "kill", aliases=["k"], help="terminate a live session"
    )
    kill.add_argument("session", nargs="?", metavar="NAME_OR_ID")
    star = commands.add_parser("star", help="star a session for quick resume from anywhere")
    star.add_argument("session", nargs="?", metavar="NAME_OR_ID")
    unstar = commands.add_parser("unstar", help="remove a session from starred sessions")
    unstar.add_argument("session", nargs="?", metavar="NAME_OR_ID")
    notify = commands.add_parser(
        "notify", help="send an inbox notification to a live session"
    )
    notify.add_argument("session", metavar="NAME_OR_ID")
    notify.add_argument("text", nargs="?", metavar="TEXT", help="message (default: read stdin)")
    notify.add_argument("--source", default="", help="label shown as notify:<SOURCE>")
    commands.add_parser("status", help="show project .ene storage usage")
    clean = commands.add_parser("clean", help="clean disposable project .ene storage")
    clean.add_argument(
        "entries", nargs="*", metavar="ENTRY",
        help="target these .ene entries instead of the defaults",
    )
    clean.add_argument(
        "--dry-run", action="store_true", help="preview the selection without deleting anything",
    )
    clean.add_argument(
        "--history",
        action="store_true",
        help="also remove saved conversation sessions",
    )
    hub = commands.add_parser("hub", help="run the shared web hub")
    hub.add_argument("--port", type=int, default=8765, help="listener port (default: 8765)")
    commands.add_parser("update", help="update ene from its source repository")
    commands.add_parser("lib", help="manage the Git-backed resource library", add_help=False)
    return parser


def _normalize_invocation(raw_args: list[str]) -> list[str]:
    """Make a bare invocation an alias of ``ene new``."""
    if not raw_args:
        return ["new"]
    if raw_args[0] in {
        "new", "resume", "r", "models", "list", "ls", "l", "attach", "a", "kill", "k",
        "star", "unstar", "notify", "status", "clean", "hub", "update", "lib",
    } or raw_args[0] in {"-h", "--help"}:
        return raw_args
    return ["new", *raw_args]


def main(argv: list[str] | None = None) -> int:
    raw_args = list(sys.argv[1:] if argv is None else argv)
    if raw_args and raw_args[0] == "lib":
        from ene import library_cli
        return library_cli.main(raw_args[1:])
    if raw_args and raw_args[0] == "chat":
        build_parser().error("'chat' was removed; use 'ene [NAME]' or 'ene new [NAME]'")
    args = build_parser().parse_args(_normalize_invocation(raw_args))

    if args.command == "models":
        cmd_models()
    elif args.command in {"list", "ls", "l"}:
        if args.starred:
            cmd_starred_list()
        else:
            cmd_live_list()
    elif args.command in {"attach", "a"}:
        cmd_attach(args.session)
    elif args.command in {"kill", "k"}:
        cmd_kill(args.session)
    elif args.command == "star":
        cmd_star(args.session)
    elif args.command == "unstar":
        cmd_unstar(args.session)
    elif args.command == "notify":
        return cmd_notify(args.session, args.text, args.source)
    elif args.command in {"status", "clean"}:
        try:
            if args.command == "status":
                cmd_storage()
            else:
                cmd_clean(args.entries, history=args.history, dry_run=args.dry_run)
        except (ValueError, OSError) as error:
            AgentConsole().error(str(error))
            return 1
    elif args.command == "hub":
        cmd_hub(Args(port=args.port))
    elif args.command == "update":
        return cmd_update()
    elif args.command in {"new", "resume", "r"}:
        session_id = None
        name = ""
        if args.command in {"resume", "r"}:
            session_id = args.session or ""
        else:
            name = args.name
        chat_args = Args(
            model=args.model,
            base_url=args.base_url,
            api_key=args.api_key,
            api_key_env=args.api_key_env,
            api=args.api,
            model_profile=args.model_profile,
            context_length=args.context_length,
            max_output_tokens=args.max_output_tokens,
            persona=args.persona,
            name=name,
            verbose=args.verbose,
            stream=args.stream,
            reasoning_effort=args.reasoning_effort,
            resume=session_id,
        )
        if args.command in {"resume", "r"} and args.starred:
            cmd_resume_starred(chat_args, args.session)
            return 0
        if args.command in {"resume", "r"} and args.session:
            local_history = (
                Path.cwd() / ".ene" / "sessions" / args.session / "history.jsonl"
            )
            if not local_history.is_file():
                from ene.live import list_records
                from ene.starred import (
                    StarredAmbiguousError,
                    StarredNotFoundError,
                    describe_starred,
                    resolve_starred,
                )

                live_records = list_records()
                items = describe_starred(live_records=live_records)
                try:
                    entry = resolve_starred(args.session, entries=items)
                except StarredNotFoundError:
                    pass
                except StarredAmbiguousError as exc:
                    AgentConsole().error(str(exc))
                    return 0
                else:
                    label = entry.get("name") or entry["conversation_id"]
                    AgentConsole().system(
                        f"Resuming starred session '{label}' in {entry['workspace']}"
                    )
                    _launch_starred(chat_args, entry, live_records, AgentConsole())
                    return 0
        cmd_chat(chat_args)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
