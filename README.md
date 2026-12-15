<p align="center">
  <picture>
    <img alt="Ene logo" src="https://raw.githubusercontent.com/ashawkey/ene/main/docs/public/favicon.svg" width="84">
  </picture>
  <br>
  <strong>Ene</strong>
  <br>
  A Python-first AI coding agent with a browser Web UI, detachable live sessions, rewindable edits, and transparent context.
  <br><br>
  <code>pip install ene-agent</code>
  &nbsp;&nbsp;&bull;&nbsp;&nbsp;
  <a href="https://ene.kiui.moe/">Documentation</a>
  &nbsp;&nbsp;&bull;&nbsp;&nbsp;
  <a href="https://ene.kiui.moe/web-ui/">Web UI</a>
  &nbsp;&nbsp;&bull;&nbsp;&nbsp;
  <a href="https://ene.kiui.moe/bundled-skills/">Bundled Skills</a>
</p>

<p align="center">
  <picture>
    <source media="(prefers-color-scheme: dark)" srcset="https://raw.githubusercontent.com/ashawkey/ene/main/docs/source/assets/webui-overview-dark.webp">
    <source media="(prefers-color-scheme: light)" srcset="https://raw.githubusercontent.com/ashawkey/ene/main/docs/source/assets/webui-overview-light.webp">
    <img alt="Ene Web UI showing multi-session sidebar, inline diffs, live task plan, round metrics, and Git workspace inspector" src="https://raw.githubusercontent.com/ashawkey/ene/main/docs/source/assets/webui-overview-light.webp" width="100%">
  </picture>
  <sub><code>ene hub</code> — manage live sessions from any browser with inline diffs, Git-aware file browsing, interactive terminals, and per-round telemetry.</sub>
</p>

## Highlights

- **Web UI and terminal, shared live sessions:** start in your terminal, detach (`Ctrl+D`), and attach from a browser with `ene hub`—or work browser-first with a multi-session sidebar, side-by-side Git diffs, interactive PTY terminals, process viewers, and per-round token/speed charts.
- **Persistent, rewindable workflows:** sessions run in detached workers that survive closing your terminal or browser. Queue or `/wait` prompts mid-round, `/fork` explorations, and `/rewind` both conversation history and tracked file edits.
- **Transparent context and high cache hits:** inspect the full system prompt (`/system_prompt`) and messages (`/context`) with no hidden memory. Append-only history maximizes prompt caching, paired with automatic `/models` context discovery and rewindable full-handoff compaction.
- **Non-blocking processes and subagents:** run managed background commands (`start_process`) and parallel or background `subagent` delegations that wake the session via inbox notifications—supported interactively and in Python `run_agent()`.
- **On-demand skills, personas, and Git library:** progressive-disclosure [Agent Skills](https://agentskills.io) (13 bundled workflows plus custom `SKILL.md` and `tools.py`), declarative personas (`coder`, `explorer`, `orchestrator`, `reviewer`, `chat`), and `ene lib` to synchronize them across machines via Git.
- **Flexible models and Python API:** connect to any OpenAI-compatible Chat Completions or Responses API, ad-hoc `--base-url` servers (such as local vLLM), ChatGPT Plus/Pro OAuth (`openai-codex`), or embed Ene with `run_agent()`.

## Quick Start

Requires Python 3.10+.

```bash
pip install ene-agent

# Or install the latest commit from GitHub
pip install git+https://github.com/ashawkey/ene.git
```

Configure a model in `~/.ene.yaml`:

```yaml
openai: # OpenAI-compatible endpoints
  deepseek: # model alias
    model: deepseek-v4-pro # provider model ID
    base_url: https://api.deepseek.com
    api_key: replace-with-your-api-key
```

Start in the terminal or launch the Web UI:

```bash
ene [NAME]           # start a persistent live session
ene attach           # attach to a running session
ene resume           # resume a saved conversation
ene hub --port 8765  # launch the browser Web UI
```

## Documentation

| Guide | What you will find |
| --- | --- |
| [Getting Started](https://ene.kiui.moe/) | Model configuration, Responses API, ChatGPT subscription login, Python API, and live sessions |
| [Web UI](https://ene.kiui.moe/web-ui/) | Multi-session hub, Git diffs, file uploads/downloads, browser terminals, statistics, and remote tunnels |
| [CLI Reference](https://ene.kiui.moe/commands/) | Flags, temporary `--base-url` endpoints, slash commands, shortcuts, and context compaction |
| [Tools](https://ene.kiui.moe/tools/) | Built-in tools, images, plans, `ask_user`, background processes, inbox notifications, and `tools.py` |
| [Skills](https://ene.kiui.moe/skills/) & [Bundled Skills](https://ene.kiui.moe/bundled-skills/) | Authoring `SKILL.md` packages and using built-in workflows (`plan`, `code-review`, `web-verify`, `batch`, `monitor`, …) |
| [Personas](https://ene.kiui.moe/personas/) & [Library](https://ene.kiui.moe/library/) | Custom `PERSONA.md` roles, `AGENTS.md` project instructions, and Git synchronization with `ene lib` |

> **Safety:** Tools run automatically with your shell permissions, without a security boundary. Use an OS sandbox or container when you need isolation.
