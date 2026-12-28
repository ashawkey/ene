# Tools

Built-in tools (availability depends on the model and persona; run `/tools` in a session to inspect active and hidden tools):

| Tool | Description |
|------|-------------|
| `read_file` | Read file contents with optional offset/limit and line-range header |
| `read_image` | Send a local PNG, JPEG, GIF, or WebP image to a multimodal model (not registered for text-only models) |
| `write_file` | Create or overwrite files, creating parent directories |
| `edit_file` | Surgical text replacement in files (whitespace-tolerant match) |
| `multi_edit` | Apply an ordered batch of edits to one file atomically (all-or-nothing) |
| `ls` | List a directory's immediate contents (gitignore-aware) |
| `exec_command` | Run foreground shell commands with real-time streaming output (120-second default timeout, configurable) |
| `glob_files` | Find files matching a glob pattern (gitignore-aware) |
| `grep_files` | Search file contents using ripgrep regex or literal strings (`files_only`, `context_lines`, `fixed_strings`; gitignore-aware) |
| `web_search` | Search the web via DuckDuckGo |
| `web_fetch` | Fetch URL content (HTML as readable text, other text as-is, binary refused); interruptible 30-second timeout; honors proxy environment variables |
| `remove_file` | Remove a file or symlink, or a directory with `recursive=true` |
| `load_skill` | Load the full prompt instructions for a skill by name |
| `start_process` | Start a managed background process with file-backed output, live status, and inbox notifications |
| `inspect_processes` | Inspect one or all managed background processes, with an optional bounded log tail for one process |
| `stop_process` | Stop a managed background process and its child process tree, without notifying |
| `list_peers` | Find reachable live sessions in this worktree (default) or across this user's workspaces (`scope="user"`) |
| `notify_peer` | Deliver a short inbox message to one live peer by full runtime UUID |
| `peer_recent` | Read excerpts of a peer's recent completed user turns without waking it |
| `subagent` | Delegate a self-contained task to an in-process Ene subagent (foreground parallel or background inbox-notified), or continue an existing `agent_id` |
| `stop_subagent` | Stop a running background subagent or close a finished subagent's retained conversation |
| `update_plan` | Publish the full task checklist (`pending` / `in_progress` / `completed`, at most one in progress), shown live in the terminal status line and Web UI |
| `ask_user` | Ask one question with 2–6 options (optional descriptions, multiple choice, and a typed answer) and wait for the answer; not offered to autonomous runs |

`web_fetch` honors `HTTP_PROXY`, `HTTPS_PROXY`, `ALL_PROXY`, `SOCKS_PROXY`, and `NO_PROXY`.

Contiguous concurrency-safe tool calls in one assistant turn (`read_file`, `read_image`, `ls`, `glob_files`, `grep_files`, `web_search`, `web_fetch`, `inspect_processes`, `list_peers`, `peer_recent`, `subagent`) run concurrently.

- All calls in the batch are shown at once; the status line lists the calls still running.
- Each result is shown as soon as its call finishes. In the terminal, results are prefixed with their call.
- Context results are committed in original call order.

Commands run by `exec_command` and `start_process` receive `ENE_PYTHON`, the interpreter running Ene. Bundled skill scripts run with it, so they work when `python` on `PATH` lacks Ene.

## Working alongside other sessions

In a live terminal or Web composer, type `#` and search by session name, directory, or ID. Selecting a row inserts `#<full-runtime-uuid>` without sending a message. For example, type `Ask #review`, pick the reviewer, then finish your question. Use `@` for files.

- `list_peers` shows reachable workers in the same Git worktree (exact directory outside Git). Use `scope="user"` to include this user's other workspaces. Discovery has a time and result limit; a missing row does not invalidate a known UUID.
- `peer_recent` and `notify_peer` accept **only the full 32-hex runtime UUID**, with or without `#`. Names may repeat; names and short IDs are search terms, not addresses. The UUID stays with the running worker across renames and conversation switches, and changes when the worker is restarted.
- `peer_recent` returns text excerpts from the last two completed user turns by default (1–5): the user's input and final assistant reply, with timestamps and truncation flags. It neither calls the model nor wakes the peer. Old turns without completion metadata are skipped. It does not include tools, intermediate messages, notifications, attachments, or reasoning. User prompts and final replies can themselves contain sensitive text; other live sessions of this user can read it.
- `notify_peer` is for a blocker, decision, or handoff. It can wake the recipient. Success means **queued**, not read; there's no broadcast or automatic reply. The sender UUID in the inbox is a self-reported return address, not proof of which worker sent the message. One-shot runs and in-process subagents have no independent address. Restart older workers to use these tools.

### Concurrent edits

- `write_file`, `edit_file`, and `multi_edit` check files this agent has already read or written. If a version changed, re-read the file and reconsider the edit; unobserved files need no preliminary read. Observations are in-memory and reset on session restore.
- This best-effort check uses file identity, size, and modification time. It is not a lock and does not guard shell writes or `remove_file`.

## Plans and questions

- **Plan:** the current plan is the last successful `update_plan` call, so `/rewind`, `/fork`, and reloading a session restore it. An empty plan clears it. Compaction carries an unfinished plan into the handoff.
- **Answering:** an `ask_user` question opens in the terminal and every attached browser at once; the first answer wins and returns as the tool result in the same round. Keys pressed in the first half second after it opens are ignored, so typing ahead cannot answer it.
- **Dismissing:** Escape or Ctrl+C on the options dismisses the question and ends the round; on a typed "Other" answer, they return to the options. Sessions waiting on a question show "Needs your answer" in session pickers, `ene ls`, and the Web UI sidebar.

## Images

- `read_image` retains images across turns and saved sessions; the original file is not needed to resume.
- Images remain until compaction, rewind, or clearing removes their messages. They are not user prompts in previews or replay.
- Image-capable requests resend retained images and incur their token costs. Text-only models receive placeholders; switching back restores image access.

### Limits and recovery

- **24 MiB inline-image budget per request.** Older images become outgoing text placeholders; saved bytes remain intact.
- The newest image is kept. Resize or compress any image larger than 24 MiB.
- `content_length_limit` or HTTP 413 triggers one recovery attempt: shrink older image payloads, or compact context if they cannot shrink. The reduced budget persists in the live context, preserving the newest image.
- If recovery fails, reduce attachments or use `/clear`. Increasing `context_length` cannot raise a gateway's byte limit.
- Context sizing uses reported prompt usage plus a **2,048-token allowance** per added or unmeasured image. Actual costs vary; image costs are separate from text calibration and count toward compaction.

## Background processes

- Model tools, `/ps`, and terminal/Web UI status share one registry. Persona policy limits model tools, not `/ps` or live status.
- Processes survive detach and session switching; explicit exit or `ene kill` terminates them.
- Status shows each running process's session-local ID (`1`, `2`, …), label, runtime, and latest log line. The terminal also shows running/finished counts; the Web UI uses composer-dock rows.
- Logs: `.ene/processes/<process-id>-<unique-suffix>.log`.
- Subagents (`a1`, `a2`, …) run in-process, record structured events to sibling `.events.jsonl` files, and appear alongside managed processes in `/ps` and the Web UI [conversation viewer](web-ui.md#process-output).
- Each shell process also receives `ENE_PROCESS_EVENTS` pointing to its sibling `.events.jsonl` file.

| Command | Action |
|---|---|
| `/ps` | List jobs and latest output |
| `/ps <label\|process-id> [tail-chars]` | Inspect details and recent output |
| `/ps stop <label\|process-id>` | Stop a job |

Use the bundled `monitor` skill for active monitoring.

## Inbox notifications

The agent never blocks waiting for background work. Notifications queue in an inbox and wake the session:

- **Idle:** after a 0.5-second batching window, a new round starts with every queued notification in one message.
- **Working:** notifications are inserted before the next model call.
- User messages run before queued notifications. Terminal and Web UI input keeps working throughout.

| Source | Notifies when |
|---|---|
| `start_process(notify="exit")` (default) | The process exits on its own; `stop_process` never notifies |
| `start_process(notify="output", pattern=REGEX)` | An output line matches, then on exit |
| `start_process(notify="jsonl")` | An output line is a JSON object, then on exit |
| `subagent(background=true)` | The subagent finishes its turn; `stop_subagent` never notifies |
| `notify_peer` | Another live session sends a targeted handoff |
| `ene notify NAME_OR_ID [TEXT]` | Another program sends a message ([command](commands.md#top-level-commands)) |

- For a delayed check, start a timer process such as `sleep 600` with a `label` saying what to check.
- Use `notify="none"` for processes whose exit does not matter.
- The inbox keeps at most 50 events per source and 200 overall. Overflow counts are bounded and may be grouped under `[other sources]` to fit a delivery.
- JSONL objects larger than 8 KiB arrive as `process_output_file` notifications. Read their `path` for the complete JSON, saved under `.ene/processes/`. Lines over 1 MiB produce an explicit size-limit notice; the process log may contain more, subject to its own limit.
- JSON notification files have a separate 100 MiB budget per process. Once exhausted, large objects produce a storage-limit notice; small objects still arrive normally.
- Delivered notifications are inbox messages, not user prompts: `/context inbox` lists them, and `/rewind`, `/fork`, and `/retry` treat notification rounds as part of the preceding user turn.
- Keep `pattern` simple; it runs on every output line.
- A line rewritten with carriage returns, such as a progress bar, notifies with its final redraw.
- Starting or resuming a session stops managed processes and discards queued notifications. `/fork` leaves the current session's processes running.

### One-shot runs

- `run_agent()` stays open while a process can still notify, and delivers each notification as another round.
- The last delivery asks the model to restate its complete answer, which becomes the result; a round with no reply keeps the earlier answer.
- After `notify_timeout` seconds without a notification, remaining processes stop and the model gives its final answer. Already queued notifications are delivered even if their batching window has not elapsed.
- ESC or Ctrl+C stops the wait and returns `TurnOutcome.USER_INTERRUPTED` with the latest answer.

Set the default timeout in `~/.ene.yaml`, or pass `run_agent(..., notify_timeout=SECONDS)`:

```yaml
notify_timeout: 3600  # seconds; the default
```

## Skill-provided tools

**Install only trusted skills:** a root `tools.py` executes Python in Ene's process.

- Define a module-level `TOOLS` list with `{schema, run, describe, describe_output, concurrency_safe}` entries; the descriptors and `concurrency_safe` (default `false`) are optional.
- `describe(arguments)` returns a `ToolCallDescription` label.
- `describe_output(result)` returns a short success summary for live/replay display; failures use the standard formatter. The model receives the full result.
- Tools register on first skill load and remain for the session. A collision or broken `tools.py` fails the load without partial registration.
- `/skills reload` removes tools only for skills no longer discovered. Use `/clear` or restart to reload edited Python.

The [batch skill](https://github.com/ashawkey/ene/blob/main/ene/bundled_skills/batch/SKILL.md) adds parallel, tool-free requests through the configured provider, without exposing credentials to the skill. It supports structured output and resumable JSONL results.

| Tool | Description |
|------|-------------|
| `run_batch` | Map one direct LLM transformation over independent text or image items, appending results to a resumable JSONL file |
