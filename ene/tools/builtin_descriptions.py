"""Call descriptions owned by ene's built-in tools."""

from typing import Any, Callable

from .constants import EXEC_DEFAULT_TIMEOUT_SECONDS, MAX_READ_LINES
from .formatting import ToolCallDescription, quote_tool_call_value


def _description(name: str, primary: str = "", *qualifiers: str) -> ToolCallDescription:
    return ToolCallDescription(name, primary, tuple(item for item in qualifiers if item))


def _describe_exec(args: dict[str, Any]) -> ToolCallDescription:
    """exec_command is special: the user must see the full command they are
    about to run, so the command is never truncated (unlike other tools' compact
    values), and realtime output is streamed separately while it runs.
    """
    qualifiers = []
    if args.get("cwd"):
        qualifiers.append(f"cwd {args['cwd']}")
    if "timeout" in args and args["timeout"] != EXEC_DEFAULT_TIMEOUT_SECONDS:
        qualifiers.append("no timeout" if args["timeout"] is None else f"timeout {args['timeout']}s")
    return _description(
        "exec_command", quote_tool_call_value(args["command"], compact=False), *qualifiers
    )


def _describe_start_process(args: dict[str, Any]) -> ToolCallDescription:
    primary = args.get("label") or args["command"]
    notify = args.get("notify") or "exit"
    if notify == "output" and args.get("pattern"):
        notify = f"output /{args['pattern']}/"
    return _description(
        "start_process",
        quote_tool_call_value(primary),
        f"cwd {args['cwd']}" if args.get("cwd") else "",
        f"notify {notify}" if notify != "exit" else "",
    )


def _describe_inspect_processes(args: dict[str, Any]) -> ToolCallDescription:
    return _description(
        "inspect_processes",
        str(args.get("process_id") or "all"),
        f"tail {args['log_tail_chars']:,} chars" if args.get("log_tail_chars") else "",
    )


def _describe_read_file(args: dict[str, Any]) -> ToolCallDescription:
    start = max(1, args.get("offset") or 1)
    limit = args.get("limit")
    effective_limit = limit if limit is not None else MAX_READ_LINES
    return _description("read_file", str(args["file"]), f"lines {start}–{start + effective_limit - 1}")


def _describe_edit(args: dict[str, Any]) -> ToolCallDescription:
    return _description("edit_file", str(args["file"]), "replace all" if args.get("replace_all") else "")


def _describe_ls(args: dict[str, Any]) -> ToolCallDescription:
    return _description("ls", str(args.get("path") or "."), "include ignored" if args.get("all") else "")


def _describe_glob(args: dict[str, Any]) -> ToolCallDescription:
    return _description(
        "glob_files",
        quote_tool_call_value(args["pattern"]),
        f"in {args['base_dir']}" if args.get("base_dir") else "",
        "non-recursive" if args.get("recursive") is False else "",
        "include ignored" if args.get("include_ignored") else "",
    )


def _describe_grep(args: dict[str, Any]) -> ToolCallDescription:
    context_lines = args.get("context_lines")
    return _description(
        "grep_files",
        quote_tool_call_value(args["pattern"]),
        f"in {args['path']}" if args.get("path") else "",
        f"glob {args['file_glob']}" if args.get("file_glob") else "",
        "files only" if args.get("files_only") else "",
        f"context {context_lines}" if context_lines and not args.get("files_only") else "",
        "fixed strings" if args.get("fixed_strings") else "",
        "ignore case" if args.get("case_insensitive") else "",
    )


def _describe_process_output(result: dict[str, Any]) -> str:
    processes = result.get("processes") or [result]
    lines = []
    for process in processes:
        status = str(process.get("status", "unknown"))
        if status == "exited":
            status += f" ({process.get('exit_code', '?')})"
        display = process.get("label") or process.get("command", "")
        display = " ".join(str(display).split())
        if len(display) > 80:
            display = display[:79] + "…"
        line = f"{process.get('process_id', '?')} · {status} · pid {process.get('pid', '?')}"
        if display:
            line += f" · {display}"
        lines.append(line)
    count = result.get("count", len(processes))
    if not lines:
        return "No managed processes"
    if count > len(lines):
        lines.append(f"… {count - len(lines)} more processes")
    process = processes[0] if len(processes) == 1 else None
    if process is not None and "log_tail" in process:
        tail = str(process.get("log_tail", ""))
        state = "truncated tail" if process.get("log_tail_truncated") else "log tail"
        lines.append(f"{state}: {len(tail):,} chars · {process.get('log_path', '?')}")
        tail_lines = tail.rstrip().splitlines()
        for line in tail_lines[-2:]:
            lines.append(line if len(line) <= 120 else "…" + line[-119:])
    return "\n".join(lines)


def _describe_update_plan(args: dict[str, Any]) -> ToolCallDescription:
    plan = args["plan"]
    done = sum(isinstance(item, dict) and item.get("status") == "completed" for item in plan)
    return _description("update_plan", f"{done}/{len(plan)}")


def _describe_ask_user(args: dict[str, Any]) -> ToolCallDescription:
    return _description(
        "ask_user",
        quote_tool_call_value(args["question"]),
        f"{len(args.get('options') or [])} options",
        "multiple" if args.get("multiple") else "",
    )


def _describe_ask_output(result: dict[str, Any]) -> str:
    answers = list(result.get("selected") or [])
    if result.get("other"):
        answers.append(str(result["other"]))
    return "Answer: " + "; ".join(answers)


def _describe_read_output(result: dict[str, Any]) -> str:
    message = f"{result.get('lines_read', 0)} lines read"
    reason = result.get("truncation_reason")
    if result.get("truncated") and reason != "line cap":
        message += f" · truncated{f' ({reason})' if reason else ''}"
    return message


def _describe_search_output(result: dict[str, Any], noun: str) -> str:
    message = f"{result.get('count', 0)} {noun}"
    if result.get("truncated"):
        reason = result.get("truncation_reason")
        message += f" · truncated{f' ({reason})' if reason else ''}"
    return message


def _describe_subagent(args: dict[str, Any]) -> ToolCallDescription:
    primary = args.get("label") or args["prompt"]
    return _description(
        "subagent",
        quote_tool_call_value(primary),
        f"continue {args['agent_id']}" if args.get("agent_id") else "",
        str(args["persona"]) if args.get("persona") else "",
        "background" if args.get("background") else "",
        f"cwd {args['cwd']}" if args.get("cwd") else "",
    )


def _describe_subagent_output(result: dict[str, Any]) -> str:
    agent_id = result.get("agent_id", "?")
    status = str(result.get("outcome") or result.get("status") or "unknown")
    if result.get("status") == "running":
        status = "running"
    parts = [f"{agent_id} · {status}"]
    if result.get("persona"):
        parts.append(str(result["persona"]))
    usage = result.get("token_usage")
    if isinstance(usage, dict) and usage.get("total"):
        parts.append(f"{int(usage['total']):,} tokens")
    if result.get("label"):
        label = " ".join(str(result["label"]).split())
        if len(label) > 80:
            label = label[:79] + "…"
        parts.append(label)
    return " · ".join(parts)


def _describe_stop_subagent_output(result: dict[str, Any]) -> str:
    parts = [f"{result.get('agent_id', '?')} · {result.get('status', 'exited')}"]
    if result.get("label"):
        parts.append(str(result["label"]))
    return " · ".join(parts)


BUILTIN_CALL_DESCRIBERS: dict[str, Callable[[dict[str, Any]], ToolCallDescription]] = {
    "start_process": _describe_start_process,
    "inspect_processes": _describe_inspect_processes,
    "stop_process": lambda a: _description("stop_process", str(a["process_id"])),
    "exec_command": _describe_exec,
    "read_file": _describe_read_file,
    "read_image": lambda a: _description("read_image", str(a["file"])),
    "write_file": lambda a: _description("write_file", str(a["file"])),
    "edit_file": _describe_edit,
    "multi_edit": lambda a: _description("multi_edit", str(a["file"]), f"{len(a.get('edits') or [])} edits"),
    "ls": _describe_ls,
    "remove_file": lambda a: _description(
        "remove_file", str(a["file"]), "recursive" if a.get("recursive") else ""
    ),
    "glob_files": _describe_glob,
    "grep_files": _describe_grep,
    "load_skill": lambda a: _description("load_skill", str(a["name"])),
    "web_search": lambda a: _description("web_search", quote_tool_call_value(a["query"])),
    "web_fetch": lambda a: _description("web_fetch", str(a["url"])),
    "update_plan": _describe_update_plan,
    "ask_user": _describe_ask_user,
    "list_peers": lambda a: _description("list_peers", str(a.get("scope", "worktree"))),
    "peer_recent": lambda a: _description("peer_recent", str(a["peer_id"]), f"{a.get('turns', 2)} turns"),
    "notify_peer": lambda a: _description("notify_peer", str(a["peer_id"])),
    "subagent": _describe_subagent,
    "stop_subagent": lambda a: _description("stop_subagent", str(a["agent_id"])),
}


BUILTIN_OUTPUT_DESCRIBERS: dict[str, Callable[[dict[str, Any]], str]] = {
    "exec_command": lambda r: (
        f"exit code {r.get('exit_code', '?')}"
        + (" · interrupted" if r.get("interrupted") else "")
        + (" · timed out" if r.get("timed_out") else "")
    ),
    "start_process": _describe_process_output,
    "inspect_processes": _describe_process_output,
    "stop_process": _describe_process_output,
    "read_file": _describe_read_output,
    "read_image": lambda r: str(r["message"]),
    "write_file": lambda r: str(r["message"]),
    "edit_file": lambda r: str(r["message"]).splitlines()[0],
    "multi_edit": lambda r: str(r["message"]),
    "ls": lambda r: _describe_search_output(r, "entries"),
    "remove_file": lambda r: str(r["message"]),
    "glob_files": lambda r: _describe_search_output(r, "files matched"),
    "grep_files": lambda r: _describe_search_output(
        r, "files matched" if r.get("files_only") else "matches"
    ),
    "load_skill": lambda r: f"Skill {r['name']} loaded.",
    "update_plan": lambda r: str(r["plan_summary"]),
    "ask_user": _describe_ask_output,
    "list_peers": lambda r: f"{len(r['peers'])} live peers",
    "notify_peer": lambda r: "Queued in peer inbox",
    "peer_recent": lambda r: f"{len(r['rounds'])} completed turns",
    "subagent": _describe_subagent_output,
    "stop_subagent": _describe_stop_subagent_output,
}
