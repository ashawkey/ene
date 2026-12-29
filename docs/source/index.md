# Getting Started

Ene is a Python-first AI coding agent built around detachable live sessions, transparent context, and reusable skills. Work from your terminal, attach from any browser with the built-in [Web UI](web-ui.md), or automate tasks through the Python API.

![Ene Web UI showing multi-session sidebar, inline diffs, live task plan, round metrics, and Git workspace inspector](assets/webui-overview-light.webp)

## Key capabilities

- **Shared terminal & Web UI:** start a session in your terminal, detach (`Ctrl+D`), and open it in `ene hub` with Git diffs, a workspace file explorer, persistent browser terminals, process viewers, and per-round charts. See [Web UI](web-ui.md).
- **Persistent, rewindable sessions:** live workers keep running when you close your terminal or tab. Queue prompts mid-round, `/fork` explorations, and `/rewind` both conversation history and tracked file edits.
- **Transparent context:** inspect the exact system prompt (`/system_prompt`) and messages (`/context`) with no hidden memory. Append-only history keeps prompt cache hit rates high, with automatic `/models` context discovery and full-handoff [compaction](commands.md#context-compaction).
- **Non-blocking background work:** run managed shell commands (`start_process`) and parallel or background `subagent` tasks that wake the session via [inbox notifications](tools.md#inbox-notifications).
- **Reusable skills, personas & Git library:** load [Agent Skills](skills.md) on demand (13 [bundled workflows](bundled-skills.md) plus custom `SKILL.md` / `tools.py`), switch declarative [personas](personas.md), and sync them across machines with [`ene lib`](library.md).

## Install

Requires Python 3.10+.

```bash
pip install ene-agent
ene --help
```

## Configure a model

Ene reads model and global settings from `~/.ene.yaml`:

### OpenAI-compatible APIs

Add one entry under `openai` for each model alias. Use the model ID, API key, and base URL supplied by your service:

```yaml
openai:
  fast:
    model: deepseek-v4-flash
    api_key: replace-with-your-api-key
    base_url: https://api.deepseek.com

  my_model:
    model: provider-model
    api_key: replace-with-your-api-key
    base_url: https://provider.example/v1
    reasoning_effort: high # optional; defaults to high
```

- **Select an alias:** `--model fast`, `/model fast`, or `run_agent(model_alias="fast")`.
- **Unique prefixes work:** `gpt-6` selects `gpt-6-astra` if unambiguous. Matching is case-sensitive; exact aliases win, and ambiguous prefixes list their matches.
- **Defaults follow the model ID**, not the alias. Model-family matching is case-insensitive and accepts provider prefixes.
- Omitting `model` sends the alias as the ID; unknown IDs fall back to **1,000,000 context tokens** and **32,000 output tokens** when serving limits are unavailable.
- **Override budgets and profiles** per model with `context_length`, `max_output_tokens`, `model_profile`, and `reasoning_efforts` (a list of allowed effort levels, or `[]` to disable effort controls).

#### Automatic model capabilities

- At session start (and on `/model` switches in live sessions), Ene queries `/models` (or `/codex/models` for `openai-codex`) using the endpoint's credentials. The startup header's **Model** row shows the effective context limit and maximum output budget.
- Positive integer `max_model_len` or `context_window` fields on the exact model ID supply the serving context limit, including vLLM's `--max-model-len` setting.
- Chat Completions sends `max_completion_tokens` for OpenAI o-series and GPT-5+ model IDs and `max_tokens` for other models. If an endpoint rejects the field as unsupported, Ene retries once with the other name and remembers it for that model.
- When the catalog advertises `supported_reasoning_levels` (or `supported_reasoning_efforts` / `reasoning_efforts`), Ene uses those exact effort levels for `/effort` and the Web UI picker and sends selected values verbatim instead of remapping through static rules.
- Discovery runs once per session model; `/model` resets it. Direct chat and batch calls without session initialization discover capabilities before their first request.
- With a discovered or explicitly configured context, the default output budget is `min(profile output limit, context / 4)`. A 32,768-token server gets an 8,192-token output budget.
- Explicit context limits and output limits are preserved; discovery is skipped only when both context length and profile/effort controls are pinned explicitly. Missing metadata, unsupported endpoints, or failed discovery fall back to profile defaults. Discovery requests use a five-second timeout without retries.
- A context-overflow error stating a smaller maximum context length updates an inferred limit and allows one corrected retry. Explicit context overrides are not replaced.
- `/models` fields are not standardized across gateways. Set `context_length`, `model_profile`, or `reasoning_efforts` in `~/.ene.yaml` when your gateway omits them. A separate output-token hard cap cannot be inferred from the context window.
- `ene models` lists configured/profile defaults without contacting endpoints; active-session status shows detected limits.

#### Reasoning detection

- Ene displays thinking returned in `reasoning_content` or `reasoning`, independently of whether the model profile supports effort control.
- Without configured effort control, the startup header shows **auto (server default)**. `/effort` reports **detected (server default)** after a response includes reasoning text or reports nonzero reasoning-token usage.
- When `/models` omits reasoning capabilities, Ene falls back to the model profile (or explicit `reasoning_efforts` in `~/.ene.yaml`) and never guesses thinking toggles or generates probe responses.
- Thinking must be enabled on the served checkpoint or server. For [Qwen3-VL](commands.md#temporary-endpoints-and-model-profiles), `--reasoning-effort` does not switch thinking on or off.
- Raw `<think>` text inside `content` remains ordinary answer text. Configure the server's reasoning parser to expose thinking separately.

#### Recent model budgets

- [Astra](https://developers.openai.com/api/docs/models/gpt-6-astra), [Sol](https://developers.openai.com/api/docs/models/gpt-6-sol), and [Luna](https://developers.openai.com/api/docs/models/gpt-6-luna): **1,050,000 total context tokens**, **128,000 output tokens**, and 922,000 maximum input tokens.
- [GPT-6.1 Sol](https://developers.openai.com/api/docs/models/gpt-6.1-sol): **1,050,000 context tokens** and **128,000 output tokens**. Thinking is always on; `none` and `minimal` map to `low`. Tool calls require `api: responses`.
- [Claude Opus 5.5](https://platform.claude.com/docs/en/models/opus-5-5) (`claude-opus-5-5`): **1,000,000 context tokens** and **128,000 output tokens**. Thinking is always on; `none` and `minimal` map to `low`.
- See [context compaction](commands.md#context-compaction) for default thresholds and the per-model `compaction_ratio` setting.
- For GPT-6 Sol/Luna reasoning with tool calls, use `api: responses`. Their Chat Completions function calling requires `reasoning_effort: none`.

#### Responses API

API-key models default to `api: chat_completions`. To use Responses instead:

```yaml
openai:
  gpt-6:
    provider: openai
    api: responses # optional; defaults to chat_completions
    model: azure/openai/gpt-6-astra
    api_key: replace-with-your-api-key
    base_url: https://inference-api.nvidia.com
    reasoning_effort: high
```

- Use your service's model ID and base URL; Ene appends `/responses`. For OpenAI, use `https://api.openai.com/v1` and `model: gpt-6-astra`.
- Supported `api` values: `chat_completions` and `responses`. The choice also applies to model switches, Python, batch, recap, and compaction.
- Responses supports streaming, images, function calls, and structured JSON; gateway support varies.
- Ene sends `store: false` and saves returned items locally, including supplied encrypted reasoning. Replay preserves API field names without adding unreturned SDK defaults.
- `openai-codex` always uses Responses, independently of this setting.

### ChatGPT Plus/Pro subscription

The `openai-codex` provider authenticates through a ChatGPT subscription instead of an API key:

```yaml
openai:
  codex:
    provider: openai-codex
    model: gpt-5.6-sol
    reasoning_effort: high # optional

  gpt-6-astra:
    provider: openai-codex
    model: gpt-6-astra
    reasoning_effort: high # optional
```

Start Ene and authenticate from the chat prompt:

```bash
ene --model codex

# in the chat prompt, run
/login openai-codex
```

- Choose browser, manual-redirect, or device-code authentication.
- Credentials are stored in `~/.ene/auth.json`.
- Use `/auth` to check status and `/logout` to remove credentials.

## List configured models

List resolved aliases, providers, APIs, context windows, and reasoning settings:

```bash
ene models
```

- Without `--model`, Ene uses the first configured entry.
- Subagents (launched as managed processes with `start_process`) inherit the configured model alias and effort via `ENE_MODEL_ALIAS` and `ENE_REASONING_EFFORT`, unless overridden.
- For a backend without a YAML entry, see [temporary endpoints and model profiles](commands.md#temporary-endpoints-and-model-profiles).

## CLI

Run Ene in the current directory:

```bash
ene
```

Useful commands during a session include:

| Command | Purpose |
|---|---|
| `/help` | Show interactive commands. |
| `/model` | Show or switch the active model. |
| `/persona` | List or switch personas. |
| `/skills` | List reusable skills. |
| `/rewind` | Return conversation or code to an earlier prompt. |
| `/exit` | Save and exit. |

Prefix a shell command with `!` to run it directly without asking the model:

```text
!git status
!pytest -q
```

**Tools execute automatically with your shell permissions.** Ene is not a security boundary; use an OS sandbox or container to constrain commands.

See [CLI](commands.md) and [Tools](tools.md) for the complete interfaces.

## Web UI

Launch the browser workbench to manage live sessions locally or over a remote tunnel:

```bash
ene hub --port 8765
```

- **Shared sessions:** open new sessions from the browser or attach to detached terminal sessions.
- **Built-in workspace inspector:** review side-by-side Git diffs, browse and upload files, open persistent PTY terminals, inspect background processes and subagents, and track per-round token and speed charts.
- **Access control:** set `ene_web_token` in `~/.ene.yaml` (or use the generated startup token). See [Web UI](web-ui.md) for setup and remote tunnels.

## Python API

Use `run_agent()` for a single non-interactive task with the configured model:

```python
from ene import run_agent

result = run_agent("Review the changes in this project", work_dir=".")
if result.success:
    print(result.response)
else:
    print(result.outcome, result.error)
```

- Truncated tool calls, content-filtered responses, and exhausted automatic continuations return `TurnOutcome.FAILED`, `success=False`, and an explanatory `error`.
- Content filtering stops tool execution and automatic continuation.
- Any final partial text remains in `response`.
- The run stays open while a background process or subagent can still [notify](tools.md#one-shot-runs) the agent, up to an idle `notify_timeout`.
- Subagents run at delegation depth 1 and cannot launch further subagents (`subagent` and `stop_subagent` are not offered).

## Persistent live sessions

Interactive sessions run in detached workers and survive closing the terminal or shell.

- Start with an optional name using `ene [name]` (equivalent to `ene new [name]`).
- Detach without interruption using `/detach` or Ctrl+D.
- Rename the session with `/name [name]`.
- List workers with `ene ls` (`ene l`).
- Reattach with `ene attach [name]`, or choose with bare `ene attach` (`ene a`).
- Switch sessions using `/switch` or Ctrl+S; cancelling the picker leaves the current attachment untouched.
- Use `/resume` to activate a stopped conversation in the current live worker.

### Terminal layout

- **Messages:** a header names the author and the time sent (with the date for earlier days): `❯ You · 14:32:05`, or `💠 <model> · 14:32:41` for each model reply. The text starts on the next line.
- **Activity:** reasoning (`┊`), tool calls (`•`), and their results (`└ ✓` / `└ ✗`) are indented with no header.
- **Round summary:** a dim line ends each round with duration, tool calls, mean time to first token (TTFT), output speed, tokens, and cache hits.
- **Status bar:** the model marker and name, then activity: elapsed time, TTFT and live tokens/s while a reply streams, and round time. Context usage and the session name (or saved session ID) are right-aligned and shorten to fit narrow terminals.
- Sessions saved before message timestamps existed replay without times.

### Session lifecycle

- **Stop:** Ctrl+K, double Ctrl+C at an idle prompt, or `/exit` / `/quit`. For multiple sessions, use the `ene kill` (`ene k`) picker.
- Workers do not restart after reboot.
- **Force-close:** work continues; the attachment releases after about 20 seconds of silence. Immediate reattachment waits for release.
- **Terminal title:** `◐` / `◑ ene [name]` while working; `✓ ene [name]` when ready. Unnamed sessions use the workspace name; terminal profiles may suppress titles.
- See [session attachment and replay](commands.md#attach-and-replay) for ownership and history display.

## Resume a session

```bash
ene resume             # choose interactively
ene resume SESSION_ID  # resume directly
```

New sessions save a snapshot of the system prompt. Resuming a stopped session restores that prompt rather than rebuilding it from today’s persona and project instructions.

- **Skills:** Ene compares the skills now advertised to the model with the saved catalog, including any later catalog notices in the conversation. It appends additions, removals, or changed descriptions without rewriting earlier messages. If an older session saved the prompt but not its catalog, Ene appends one complete listing instead.
- **Model and tools:** the resumed session uses its current model configuration and tool permissions. A tool mentioned in the saved prompt is not necessarily available now.
- **Storage:** `./.ene/`; Ene maintains a `.gitignore` containing `*` to exclude local state.
- **`/rewind`:** preview an earlier prompt and restore conversation, tracked files, or both. Edit the restored prompt before branching.
- **Backup limit:** files larger than 10 MiB are not backed up, including files inside deleted directories. A deleted directory with more than 2000 files or 64 MiB in total is not backed up at all. Writes and deletions still proceed with a warning; rewind across an incomplete backup offers conversation only. Existing backups are unchanged.
- **`/fork [name]`:** open a new live session from earlier in the conversation, even while the original agent is working. Both sessions share the workspace.
- **Symlinks:** rewind restores targets written by `write_file`, `edit_file`, or `multi_edit`, preserving symlinks—even through symlinked directories or outside the workspace.
