# CLI reference

## Start a chat

```bash
ene                           # same as ene new
ene api-refactor --model gpt   # optional name and model
```

The default model is the first entry in `~/.ene.yaml`.

| Option | Meaning |
|---|---|
| `--model NAME` | Select a configured alias or unique alias prefix; with `--base-url`, use the literal server model ID. |
| `--base-url URL` | Use a temporary OpenAI-compatible endpoint without adding a YAML entry. Requires `--model`. |
| `--api-key-env VAR` / `--api-key KEY` | Supply temporary endpoint credentials; mutually exclusive. Prefer an environment variable. |
| `--api MODE` | Temporary endpoint API: `chat_completions` (default) or `responses`. |
| `--model-profile NAME` | Select an exact catalog profile instead of inferring capabilities from the model ID; see `ene new --help` for names. |
| `--context-length TOKENS` | Override the context window with a positive token count. |
| `--max-output-tokens TOKENS` | Override the output limit with a positive token count. |
| `--persona NAME` | Start with a discovered persona. |
| `--verbose` | Show detailed output. |
| `--stream` / `--no-stream` | Enable or disable response-token streaming; streaming is the default. |
| `--reasoning-effort LEVEL` | Override effort with `none`, `minimal`, `low`, `medium`, `high`, `xhigh`, or `max`. |

### Temporary endpoints and model profiles

```bash
ene --base-url http://localhost:8000/v1 \
    --model qwen-sft --model-profile qwen3.8-27b
```

The server receives `qwen-sft`; the profile supplies reasoning behavior, image support, and fallback token limits. Ene discovers advertised serving limits and reasoning levels automatically; see [automatic model capabilities](index.md#automatic-model-capabilities). The server must support the selected API and tool calling.

**Connection and credentials**

- Include `/v1` when your server requires it.
- `--base-url` bypasses alias lookup and never inherits configured endpoint credentials.
- Unauthenticated servers need no key flag; authenticated servers can use `--api-key-env VLLM_API_KEY` with that variable set.
- `--api-key`, `--api-key-env`, and `--api` require `--base-url`.
- Other user settings, including configured recap/summary models, still apply.

Prefer `--api-key-env`: `--api-key` can expose secrets in shell history and process listings. Neither form writes the key to Ene's live records or saved conversations.

**Profiles and lifetime**

- Profile and token-limit overrides also work with configured aliases.
- Context-limit precedence: CLI override → configured limit → server metadata → profile default. Explicit output limits are preserved.
- Without `--model-profile`, capabilities are inferred from the actual model ID.
- Qwen3-VL IDs (including Instruct, Thinking, and quantized variants) enable image input with a 262,144-token context and 32,000-token output default.
- For custom Qwen3-VL server IDs, use `--model-profile qwen3-vl` or `--model-profile qwen3-vl-30b-a3b`.
- Qwen3-VL thinking depends on the served checkpoint; `--reasoning-effort` does not switch or tune it.
- Detach/attach retains temporary settings. Stopped conversations require the flags again with `ene resume ID`.
- Resuming an already-live session attaches to its existing backend.
- `/model ALIAS` replaces the temporary settings with that alias's configuration and inferred profile.
- Temporary models are not added to `ene models` or the `/model` alias list.
- `/new` and `/clear` from a temporary session use the default configured model, not its temporary connection.
- Subagents do not inherit temporary endpoint or profile overrides; they use configured models.

## Top-level commands

| Command | Purpose |
|---|---|
| `ene [NAME] [OPTIONS]` / `ene new [NAME] [OPTIONS]` | Start a new, optionally named session. |
| `ene resume [SESSION_ID] [--starred] [OPTIONS]` (`r`) | Resume a saved conversation in the current workspace, or pass `--starred` to resume a starred session from any workspace. |
| `ene models` | List configured model aliases and resolved defaults. |
| `ene list [--starred]` (`ls`, `l`) | List live sessions (`--starred` lists starred sessions, including stopped ones). |
| `ene attach [NAME_OR_ID]` (`a`) | Attach by unique name or ID prefix; omit it to open the picker. |
| `ene kill [NAME_OR_ID]` (`k`) | Terminate one live session, or omit the identifier to select multiple sessions interactively. |
| `ene star [NAME_OR_ID]` | Star a session in `~/.ene/starred.json` so it can be resumed from any workspace after it stops. |
| `ene unstar [NAME_OR_ID]` | Remove a session from `~/.ene/starred.json`. |
| `ene notify NAME_OR_ID [TEXT] [--source LABEL]` | Send an [inbox notification](tools.md#inbox-notifications) to a live session; reads stdin when `TEXT` is omitted. |
| `ene status` | Show disk usage for entries under the current project's `.ene/`. |
| `ene clean [--dry-run] [--history] [ENTRY ...]` | Preview or remove [project state](#clean-project-state) under `.ene/`. |
| `ene hub --port PORT` | Start the [Web UI](web-ui.md); default port: `8765`. |
| `ene update` | Update Ene from its editable checkout or reinstall the latest GitHub source. |
| `ene lib --help` | Manage the Git-backed library of skills and personas. |

See [Library](library.md) for `ene lib` workflows.

### Attach and replay

- Session names are display labels and may repeat. If a name or prefix is ambiguous, copy the full runtime ID from the matches to retry `ene attach`. Quote names containing spaces.
- Replay shows the full conversation's prompts and final assistant responses, with omitted-message counts in place. `/resume` uses the same display.
- Picker states, completed sessions first, newest status change first:

  | State | Meaning |
  |---|---|
  | `● working` | A round is running (model call or command) |
  | `○ waiting` | Idle in the foreground, but background processes run or queued input remains |
  | `✓ done` | Waiting for your input |

- Markers after a state count background work: `↻2` watchers that can wake the session (processes that notify), `⚙1` processes running with `notify="none"`. The Web UI shows the combined count on the session row.
- One owner per session: a terminal attachment waits briefly for another terminal to release it; Web UI ownership is refused immediately. Detach in the browser first.

### Clean project state

Run `ene status` to check disk usage. Add `--dry-run` to `ene clean` to preview deletions without removing anything.

- By default, `ene clean` targets only `cache`, `pdf-cache`, and `tool-results`. It skips `tool-results` when it detects live agents in the workspace.
- All other entries are kept by default, including unknown entries, `.ene/scratch/` (temporary code), and `.ene/artifacts/` (outputs to keep).
- Explicit top-level entry names replace the defaults. For example, `ene clean scratch` targets only `.ene/scratch/`.
- `--history` adds `sessions` to either the default or explicit selection.

**Git protection:** Ene never cleans `worktrees` or any entry containing a `.git` file or directory at any depth. If you name a protected entry, Ene refuses the entire request and deletes nothing.

The coder persona uses `.ene/worktrees/<name>/` for authorized Git worktrees. Manage them with `git worktree`.

## Model status markers

The terminal and Web UI status bars keep the active model's marker first, even when idle. `/model` updates it immediately; markers follow the API model ID, not the alias or API transport.

| Model family | Marker |
|---|---|
| Claude | yellow ✳︎ |
| OpenAI (GPT, Codex, o-series) | 🔷 |
| Gemini | ✨ |
| DeepSeek | 🐋 |
| GLM | 🧠 |
| Kimi / Moonshot | 🌙 |
| Qwen | 🌀 |
| Unknown / custom | 🤖 |

## Interactive slash commands

Input whose first word contains another `/`, such as `/data/run/ckpt`, is sent to the model as a normal message.

| Command | Description |
|---------|-------------|
| `/help` | Show help message for all slash commands |
| `/context [user\|inbox\|assistant\|id]` | List clipped messages, filter by role, or inspect one in full; `-1` is newest |
| `/system_prompt` | Print the current full system prompt |
| `/compact` | Force [context compaction](#context-compaction) now |
| `/recap` | Summarize the conversation's task in one sentence, focusing on user requests |
| `/tr [cn\|en]` | Translate the last assistant response into Chinese (default) or English; unavailable while the agent is working; not added to history |
| `/export <path/filename>` | Export the last assistant response as UTF-8 text; relative paths are resolved from the working directory |
| `/continue` | Resume an unfinished round without a new user message; warn if already complete |
| `/usage` | Show token usage for this session, plus time, tokens, and tool calls for recent rounds |
| `/ps [label\|process-id] [tail-chars]`; `/ps stop <label\|process-id>` | List managed background processes, inspect recent output, or stop one process |
| `/agents` | List Ene agents working in this workspace, including this session |
| `/model [name]` | Show or switch LLM model mid-session; accepts an exact alias or unique alias prefix |
| `/login [provider\|model-alias]` | Authenticate an OAuth provider; defaults to the current provider |
| `/logout [provider\|model-alias]` | Remove stored OAuth credentials |
| `/auth [provider\|model-alias]` | Show authentication status |
| `/effort [level]` | Show or set reasoning effort using the active model's supported levels |
| `/retry` | Drop the latest user turn, including later notification rounds, and send its prompt again; offers to revert the files it changed |
| `/rewind` | In a terminal or the Web UI, restore conversation, tracked files, or both at an earlier user prompt; edit and branch |
| `/fork [name]` | Open a fork in the current terminal or Web UI. When idle, choose a prompt to edit; while the agent works, choose a completed reply to continue from. The original session keeps running in the same workspace. |
| `/skills` | List installed skills; `/skills reload` to re-scan; `/skills <name>` to load one |
| `/tools [name]` | List registered built-in and skill tools (advertised and hidden with reasons), or inspect one tool's full schema |
| `/<skill-name> [task]` | Invoke a skill for an optional task; without one, run its declared default or ask what to do |
| `/persona` | List personas; `/persona <name>` to switch (restarts the conversation) |
| `/wait [duration] <prompt>` | Queue a prompt to run after the current round instead of joining it; an optional delay in seconds, minutes, or hours holds it longer, e.g. `/wait 1h check whether the other agent finished` |
| `/detach` | Detach the terminal without stopping the live session (also Ctrl+D) |
| `/switch` | Switch live sessions (also Ctrl+S); Cancel or Ctrl+C keeps the current attachment |
| `/new [name]` | Detach and start a new live session, optionally with a name |
| `/clear` | Stop this session and attach to a new unnamed one; the old conversation remains resumable |
| `/resume [session_id]` | Save this conversation and activate a stopped one in this live session; omit the ID for a named picker |
| `/name [name]` | Show or set the live session name; use `/name` to inspect it |
| `/star [on\|off]` | Star or unstar the current session in `~/.ene/starred.json` for cross-workspace resume |
| `/exit` or `/quit` | Exit the agent and stop the live session (also Ctrl+K) |

- `/context` renders assistant content as Markdown when inspecting a message.
- Output-limit, missing-terminal, and empty responses continue automatically. Truncation mid-tool-call stops instead; those calls are recorded as never executed.

### Context compaction

No configuration is required: Ene uses a default ratio of **60%** for context windows larger than **500,000 tokens**, and **85%** for windows of 500,000 tokens or less. The ratio is based on the effective window, including detected server limits or explicit budget overrides.

Ene checks for automatic compaction before a model request, once estimated context usage exceeds the lower of:

- The default ratio, or `compaction_ratio` if set on the model alias under `openai` in `~/.ene.yaml` (from `0.50` to `0.85`).
- The window minus an output reserve of `min(max output, 32,000) + 8,000` tokens.

The automatic threshold is never below 50% of the window. `/compact` requests compaction manually, regardless of the ratio.

| Model profile | Default threshold (input tokens) | Share of window |
| --- | ---: | ---: |
| GPT-6 Astra / Sol / Luna, GPT-6.1 Sol | 630,000 | 60% |
| GPT-5 family | 218,000 | 84.50% |
| Claude (including Opus 5.5), Gemini, DeepSeek, GLM, Kimi, other GPT and unknown profiles | 600,000 | 60% |
| Qwen3.8 and Qwen3-VL | 222,144 | 84.74% |

These values use built-in budgets. Detected server limits and explicit budget overrides can change the actual threshold.

Until then, history is append-only, so every request reuses the provider's prompt cache. Large tool results are still shortened when they first arrive.

- **Full handoff:** the whole history is replaced by one summary message. Only the newest rounds survive verbatim, up to 5% of the window (at most 12,000 tokens).
- **Kept rounds:** the summarizer reads them as reference only, so its progress and next steps start where they end.
- **Shown:** the model-written summary is displayed like a model response in the terminal and Web UI, and again when the session is replayed.
- **Always kept:** the round in progress: tool results not yet seen, an unanswered prompt, or a reply being continued. A reply before an unanswered prompt is kept when under 16,000 characters.
- **Carried exactly:** the original request, later user messages (verbatim, newest 32,000 characters), touched files, and loaded skills.
- **Transcript:** the replaced history is saved verbatim under `.ene/tool-results/<session>/`. The summary lists the path so the model can search it.
- **Undo:** each pass first saves a session revision; `/rewind` to an earlier prompt restores the uncompacted history.
- **Skipped:** when a pass would free less than 5% of the window.
- **Output cap:** when prompt plus max output would overrun the window, the request asks for less output. A reply cut short continues automatically.
- **Summary length:** the summary request uses the model's full output limit. A summary cut short continues automatically, up to 3 times; if it still fails, the history is kept.
- **Retries:** rate limits and transient failures retry indefinitely with exponential backoff capped at 64 seconds. Escape cancels; permanent failures keep the history unchanged.

### Summary models

Set aliases in `~/.ene.yaml` to use smaller models for summaries:

```yaml
recap_model: fast    # model used by /recap, /tr, and Web UI reply translation
summary_model: fast  # model used by automatic and /compact compaction
```

- Values name entries under `openai`; omitted settings use the active model.
- Both operations count toward token usage. Recaps and translations are not added to conversation history.

## Bash shortcut

Prefix a command with `!` to run it directly without involving the model:

```text
!ls -la
!git diff
```

## Keyboard shortcuts

| Key | Action |
|-----|--------|
| `Enter` | Send message |
| `Escape` → `Enter` | Insert a newline |
| `Ctrl+Z` / `Cmd+Z` (macOS, see below) | Undo an edit in the current input (does not retract sent messages) |
| `Ctrl+R` | Search input history backward |
| `Ctrl+S` (persistent session) | Switch sessions |
| `Ctrl+C` (non-empty prompt) | Clear the current input, even while Ene is working; do not cancel the operation |
| `Ctrl+C` (empty prompt, idle, twice) | Exit the agent |
| `Ctrl+C` (empty prompt, while Ene is working) | Cancel the current operation |
| `Esc` (while Ene is working) | Cancel the current operation, regardless of input |
| `Up` (empty prompt with a queued message) | Move the queued message back into the editor |

- Undo affects only unsent input.
- On macOS, `Ctrl+Z` works directly; `Cmd+Z` requires terminal forwarding as CSI-u (`ESC [ 122 ; 9 u`) or a mapping to `Ctrl+Z`.
- In iTerm2, map `Cmd+Z` to **Send Hex Code** → `0x1a`. Ene cannot receive shortcuts intercepted by the terminal or OS.

## Working while a round is active

- Submit a queued message, shown as `pending: … · runs next`; it joins the current round at its next step.
- Use `/wait <prompt>` to run it after the current round instead.
- Further messages append to the queued one, from the terminal or the Web UI. Commands, `!` shell input, and `/wait` messages are never combined; they wait until the queue is empty.
- Press `Up` at an empty prompt to edit the queued message.
- [Inbox notifications](tools.md#inbox-notifications) queue separately and run after your messages.
- Read-only commands such as `/usage`, `/context`, `/ps`, `/agents`, `/sa`, and `/auth` run immediately, as do `/name [name]` and `/star [on|off]`.
- Commands that change conversation or provider state wait.

## Concurrent agents in one workspace

- `/agents` lists agents in the same working directory. Live workers show a copyable `#<uuid>`; a `presence:` ID is not an inbox address. To address a live worker, type `#` in the terminal or Web composer and pick the row by name, ID, and directory. See [working alongside other sessions](tools.md#working-alongside-other-sessions).
- When a peer first appears, a one-time conversation notice reminds the agent to leave unrelated changes intact and re-read changed files before editing. The system prompt stays unchanged.
- **Records are advisory, not locks.** Keep concurrent tasks on separate files.
- `ene clean` keeps `.ene/agents/` presence records by default. Agents remove dead-process records when they notice them.

## Tool execution

- Tools run automatically: no permission modes, confirmation prompts, or command screening.
- Ene is **not a security boundary**. Use an OS sandbox or container to constrain commands.
- Review tasks before handing them to an autonomous agent.
