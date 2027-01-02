# Web UI

Start `ene hub` to work with Ene from any browser—locally on your workstation or remotely over a tunnel. The Web UI shares the same detached live workers as the CLI, turning your browser into a multi-session coding workbench.

![Ene Web UI overview showing the multi-session sidebar, inline diffs, live task plan, round telemetry, and Git workspace inspector](assets/webui-overview-light.webp)

- **Multi-session sidebar:** create, search, drag-reorder, attach, detach, and monitor live sessions across workspaces—with live status icons, unread markers, and audio chimes.
- **Rich conversation timeline:** collapsible reasoning and tool calls, inline diffs, clickable file links, inline local images, live task plans, interactive `ask_user` cards, conversation search (`Ctrl/Cmd+F`), and one-click **Retry**, **Rewind**, and **Fork**.
- **Built-in workspace inspector:** Git-aware file tree, side-by-side diffs against `HEAD`, Git file history, drag-and-drop uploads and zip downloads, persistent multi-tab PTY terminals, live process and subagent viewers, and per-round token/speed charts.
- **Styles and themes, desktop & mobile:** liquid-glass and flat styles in light and dark, resizable panels, collapsible icon rail, keyboard shortcuts, and automatic reconnection with draft preservation.

## Architecture

- **Hub:** serves HTTP, authenticates browsers, and manages sessions.
- **Workers:** one detached process and working directory per session, shared with the terminal interface.
- **Ownership:** one terminal or hub per session, never both.
- **Sessions:** attached sessions open in the browser; others remain available in the sidebar.
- **Network:** binds to `0.0.0.0`, reachable by hostname or IP from other devices.

## Start the hub

Choose a private access token in `~/.ene.yaml`:

```yaml
ene_web_token: replace-with-a-long-random-secret
```

Start the hub in a dedicated terminal:

```bash
ene hub --port 8765
```

1. Open a printed URL (local IPv4 or fully qualified hostname) and enter the printed token.
2. Keep the hub terminal running while using the UI.

- `--port` defaults to `8765`.
- Without `ene_web_token`, Ene generates a temporary token for that hub process.
- A second hub cannot use an occupied hub port.
- Login creates an httponly cookie. Logout or expiry closes that login's WebSocket connections across tabs; other authenticated browsers stay signed in.
- A sign-in expires after 12 hours without activity.

## Create a session

Select **+** in the sidebar (or **New session** on the empty screen):

- **Working directory:** type a path, browse folders, or pick a recent workspace. **New folder** in the browser creates a folder in the one shown; a typed path that does not exist offers to create it.
- **Name:** optional, as with `ene new NAME`.
- **Model / Persona / Reasoning:** CLI-equivalent choices, including the workspace's personas. Persona starts at `coder` and reasoning shows the selected model's supported effort levels (or `auto (server default)` when the model has no effort control).
- **Conversation:** start fresh, or resume a saved conversation. Saved ones are grouped by date (newest first) and searchable by title, last request, or ID; live conversations cannot be selected twice.

The hub starts and attaches the worker, then opens it. The dialog remembers your last choices.

A worker has 60 seconds to start. If it fails or times out, the error names the startup step it reached and quotes its output.

## Sessions

The sidebar groups every live session on the machine:

| Group | Meaning | Action |
| --- | --- | --- |
| **Open here** | Attached by this hub | Click to switch |
| **Available** | Running, unattached | Click to attach |
| **In a terminal** | Owned by a terminal | Run `/detach` or Ctrl+D there first |
| **Starred** | Stopped starred sessions from `~/.ene/starred.json` | Click to resume in its workspace |

- **Title:** the sidebar, header, and browser tab show the session name, or the session ID if unnamed. Sidebar rows show the workspace folder under the title, with a count of background processes when any run. Hover a row for its full name and path.
- **Order:** drag a row within **Open here** or **Available**, or press Alt+Up/Down on it. The order is shared by every browser on this hub and kept in `~/.ene/hub-order.json`, so it survives reloads and hub restarts. New sessions go last; sessions in a terminal and search results cannot be moved.
- **Scroll position:** each session keeps its place when you switch away; one that was following the latest output stays at the bottom.
- **Rename:** click the session name in the header; Enter saves (same as `/name <name>`), Escape cancels.
- **Row actions:** only detach and end buttons appear over the right end of a sidebar row on hover or keyboard focus, so names and folders use the full width. On touch screens they stay visible.
- **Star:** click the star icon at the top right of the open session (same as `/star`). A small star beside the name marks starred sessions. Live starred sessions stay in their live group; stopped ones appear under **Starred** at the bottom so you can resume them after a stop or reboot. If their saved history no longer exists, remove the stale entry under **Settings → Unavailable starred history**.
- **Fork:** `/fork [name]` opens the new session here and switches to it; the original stays open under **Open here**.
- **Clear:** `/clear` starts a new unnamed session in the same workspace with the same model, switches to it automatically, and stops the old one (its conversation remains resumable).
- **Detach:** click the unlink icon on an **Open here** sidebar row. If other browsers are viewing the session, click again to confirm. The worker keeps running.
- **Git branch:** the header chip shows the current branch (or short commit when detached) and refreshes after each round. Click **Refresh Git branch** beside the chip to check immediately after switching branches outside the Web UI, or **Commit & Push** (owner-only) to open the commit dialog.
- **End:** the power icon on a sidebar row; click twice to confirm. Terminal-owned sessions cannot be ended from the browser.
- **State icon:** question mark = a question waits for your answer; spinner = working (model call or command); hourglass = idle in the foreground while background processes run or queued input remains; check = waiting for your input. A blue dot marks sessions that finished while you were elsewhere.
- **Sound:** a bell chime marks work finished out of view, and a two-note chime marks a new question (such as `ask_user`) in an open session, even in the session you’re viewing. The bell icon in the sidebar footer toggles sound on or off; open **Settings** (gear icon) to choose and preview presets independently for new messages and new questions (**Zen Orin** default, **Glass Furin**, **Silver Handbell**, or **Classic**). Browsers allow sound only after you click or type on the page once.
- **Settings & appearance:** the gear icon in the sidebar footer opens **Settings**, where you can pick **flat** (default; solid panels, flush and split by hairline rules, color-edged notices, segmented plan meter) or **glass** (translucent panels), set the theme (**system**, **light**, or **dark**), and configure notification sounds. All choices are remembered per browser.
- **Hub name:** the sidebar header and browser tab title show the hub machine's hostname, so tabs from different hubs stay distinguishable.
- **Collapse:** the panel icon in the sidebar header (or Ctrl/Cmd+B) shrinks the sidebar to an icon rail; click a session there to switch or attach. The choice is remembered.
- **Resize:** drag the edge between the sidebar and the conversation; double-click it to reset. Widths are remembered.

### Share live sessions

1. Choose **Share sessions** beside **New session** in the sidebar. Select one to 16 live sessions in the left column. If a selected session changes conversations before you create the link, select it again.
2. Choose **Read-only** or **Collaborator** for the whole link, then **Create link**. Copy each new URL from **Active links** before closing. Closing the dialog discards the copyable URLs, not the grants. Use a hub address your recipient can reach (prefer HTTPS).
3. The recipient opens the link without the hub login token and uses **Search sessions** under the hub hostname to filter and switch between shared sessions (Ctrl/Cmd+K focuses search; Ctrl/Cmd+B collapses the sidebar to an icon rail). Active viewers across the main Web UI and shared links share one live viewer count. Its footer shows connection status, notification sounds, and local appearance and sound settings.

| Mode | What the recipient can do |
| --- | --- |
| **Read-only** (default) | Read conversation history and follow live replies, including tool calls and their output. No sending messages, file browsing, terminal access, detach, or end. |
| **Collaborator** | Send messages, answer or dismiss `ask_user` questions, use workspace files and terminals, and attach, detach, or end any session on the link. No hub-wide session list or share management. |

Only the owner can answer or dismiss command selection and text prompts, even if the dialog was already open when a collaborator joined. `/agents`, `/auth`, `/clear`, `/fork`, `/login`, `/logout`, `/resume`, and `/star` are owner-only, including when queued with `/wait`.

Anyone with the link has its permissions. Check the transcript for sensitive content before sharing. Give collaborator links only to people you trust with **shell access as the hub user**: the session boundary limits the Web UI, not what the shell or agent can do on the machine.

Links expire after 24 hours or when the hub restarts. Ending a session or switching its conversation removes only that session from the link. When none remain, the link stops working. Once a replacement conversation is ready, select it in a **new** link; the old link never follows it.

Shared actions, including queued messages and ending a worker, apply only to the conversation that was shared. If a worker’s identity temporarily cannot be verified, guest access is suspended rather than transferred to another conversation. Use an up-to-date worker for sharing.

To cut access earlier, use the broken-link icon beside the entry in **Active links**; open guest tabs disconnect. Refocusing the dialog refreshes its list. Revocation does not erase content already seen or undo actions a collaborator started.

## Conversation

- **Timeline:** messages, reasoning, and tool calls. A tool call holds its command output, diffs, and result.
- **Slash commands:** answers show inline and in full, never folded or grouped with tool calls. `/tr` renders as Markdown, like a reply.
- **History:** opening or reloading a session shows the newest turns; scrolling up loads earlier ones, back to the start of the conversation. Full detail covers the latest 2,000 events; before a marked point, only messages are kept, without tool activity.
- **Folding:** use a step’s chevron to toggle its details. Results longer than 12 lines start folded; failures and running calls start open. Three or more consecutive tool calls fold into one row.
- **Shell commands:** unfold an `exec_command` row to read the full, wrapped command and its options. The command is available before any output arrives and has its own copy button.
- **Long output:** a tool call keeps the newest 200,000 characters of its command output and says how many earlier lines it no longer shows.
- **Message times:** each message and notification shows when it was sent (replies: when they started), with the date for earlier days; hover for the full time. Sessions saved before message timestamps existed show none.
- **Reasoning:** folded; while streaming it previews the newest lines. Unfold it at any time to read the whole thought so far.
- **Links:** web URLs open in a new tab. File paths in replies (for example `src/app.py:42`) open in the file viewer; only paths that resolve to a readable file become links. Only the display changes, never the reply text.
- **Round summary:** after the time under the reply that ends a round, compact icon-labeled metrics show total duration, model time, tool calls and time, mean time to first token (TTFT), output speed (tokens/s), input/output tokens, thinking/response split, and cache hit rate (hover any metric for its full label). The context ring in the header opens full statistics.
- **Diffs:** click the file name to open the file.
- **Images:** a `read_image` call shows a thumbnail; click it to open the image in the file viewer. Unreadable or unsupported images show only the text result.
- **Reply images:** Markdown images with a local raster path (for example `![plot](out/fig.png)`) render inline. Remote, SVG, or unreadable images show their alt text.
- **Find:** Ctrl/Cmd+F searches your messages and the agent's replies in the loaded history; tool calls, output, and reasoning are skipped.
  - Long queries scroll horizontally inside the search field.
  - Matched text is highlighted in yellow; the current match is orange and underlined. Enter / Shift+Enter step to the next or previous match.
  - Click the **Match case**, **Whole word**, or **Regex** icons next to the search box (or press Alt+C / Alt+W / Alt+R). With all three off, search matches plain text and ignores case. The options are remembered.
  - **U** includes user messages; **A** includes model replies. Both are on by default. Turn one off to search only the other, or turn both off to exclude all messages.
  - The history button loads earlier messages so they are searched too.
- **Reply actions:** beside each finished reply's copy button:
  - **Translate (CN/EN):** switches a single reply between Chinese and English in place via an independent LLM call (uses `recap_model` when configured, otherwise the session's configured model or the first model under `openai`). Cached per reply, works while the agent is busy, does not change conversation history, and is unavailable on read-only share links.
  - **Retry**, **Rewind**, and **Fork:** run `/retry`, `/rewind`, and `/fork` for that reply's turn without a picker. **Fork** stays available on completed turns while the agent works. It opens a new session through the selected reply in the requesting page without stopping the original. **Retry** and **Rewind** still require an idle agent.
- **Questions:** long choice lists (such as `/fork` and `/rewind`) scroll inside the question panel. Click a choice or press its number key (when the composer is empty); Escape dismisses.
- **Agent questions (`ask_user`):** each option shows its tradeoff. A single-choice question answers on click, or on a number key pressed outside any text field. A multiple-choice question toggles options, then **Submit selection** sends them. To give a different answer, type it in the answer field or send it from the message box (commands still run as usual). Escape dismisses the question and ends the round.
- **Plan:** while the agent works through an `update_plan` checklist, a card above the composer shows progress and the current step. Click it to fold or unfold the full list (remembered per browser); it folds while a question is open. It hides once every step is done; each update stays in the timeline as a tool call.

### Composer

- Enter sends; Shift+Enter adds a line. On touch devices, use the send button.
- `/` at the start lists commands and skills. `@` lists workspace files; `#` lists [live peers](tools.md#working-alongside-other-sessions). Up/Down select a row; Tab or Enter completes it.
- With a bare `#` and no row selected, Enter sends the literal `#`; Tab picks the first peer. Picking a peer inserts `#` and its full runtime UUID without sending. To send a literal search such as `#review`, press Escape before Enter.
- Up/Down without suggestions: move between lines; on the first (or last) line, recall earlier (or later) input.
- Home/End: start or end of the current line; press again for the start or end of the message.
- `!` at the start runs the rest as a one-off shell command in the workspace, shown in the conversation. For an interactive shell, use the [Terminal](#terminal) panel.
- While the agent works, messages queue; the queued message can be pulled back for editing. Commands cannot join a queue.
- The queued chip shows a clock for a message that joins the running round and a list-end icon for a `/wait` message that runs after it, with any remaining delay in parentheses.
- Escape or the stop button stops the round.
- **Attachments:** drop files on the message box, paste them, or click the paperclip. See [attachments](#attachments).
- **Model:** the picker next to the send button shows the current model as `alias (model name)`; choosing another sends `/model <name>`. It is locked while a round runs.
- **Reasoning effort:** the picker beside it lists the active model's supported effort levels (from API discovery, `~/.ene.yaml`, or the model profile), sends `/effort <level>`, and applies from the next model request, even mid-round. It is hidden for models without effort control.
- **Status line:** above the composer while the agent works: activity, elapsed time, session tokens, and, while a reply streams, its time to first token (`TTFT 1.8s`) and estimated output speed (`~42 tok/s`).
- **Background processes:** an "N running" chip in the status line stays visible, even while idle, until every background process exits; click it to open Processes.

### Attachments

- Each file becomes a chip with upload progress; × removes it (and deletes the uploaded file). Send waits until every chip has finished.
- Sending appends `Attached: @.ene/uploads/<conversation>/<id>/<name>` to the message, so the agent can read the files with its file tools.
- Up to 10 files per message, 100 MB each. Spaces in names become `_`.
- **Cleanup:** unsent attachments are deleted when the session ends or the hub stops. Files referenced by a dispatched shared message are kept even if its acknowledgement is lost, so a resumed conversation does not point to a deleted file. Kept attachments are swept after 7 days. `.ene/` is ignored by Git.

## Inspector

Open the side panel with the panel icon in the session header (it reopens the last tab), or jump to a tab from the context gauge (Statistics), the folder or Git branch chip (Files), or the "N running" chip above the composer (Processes):

| Panel | Contents |
| --- | --- |
| **Files** | A folder tree of the session workspace with Git-changed files marked, and a changed-only view. See [Files](#files). |
| **Terminal** | Interactive shells in the session workspace; see [Terminal](#terminal). |
| **Library** | Local (`bundled`, `project`, `personal`) and Git-backed remote skills and personas. See [Library](#library). |
| **Statistics** | Rounds, agent time, model and tool time, tokens (input / cached / output), speed (tokens/s and TTFT), context usage, and per-round charts. Click a round to jump to it. |
| **Processes** | Running and recently exited background processes with runtime, exit code, and latest output. Open one to view its output, or stop it (click twice). |
| **Info** | Model, context, reasoning, persona, skills, and IDs. |

- **Resize:** drag the panel's left edge to resize it, or double-click the edge to reset it. Use the button to the left of **Close panel** to switch between the previous width and the maximum (up to half the window, with room for the conversation when docked). On narrower windows the panel floats over the conversation; on phones it's already full width.
- See [process output](#process-output) for the viewer opened from **Processes**.
- Statistics are recorded by the agent for every session, including terminal-started ones, and saved in its history: they survive resume and follow `/rewind` and `/fork`. Sessions saved before this feature have none.
- A running round counts in the totals and appears as a faded bar and highlighted row. It updates after each model response and tool batch.
- TTFT and tokens/s need streamed responses; rounds without them show "—". Speed counts output tokens (including reasoning) after the first token.

![Statistics inspector showing session totals, context gauge, and per-round token and time charts](assets/webui-stats-light.webp)

## Files

- **Tabs:** **Files** (the tree), **Changes** (Git-changed files, with their count), and **Search** (text search).
- **Tree:** click a folder to expand it in place; open folders are remembered per session. **Browse into folder** makes a folder the tree's root; the breadcrumbs above the tree lead back.
- **Sort:** the sort button cycles name, last modified, and size; folders stay first.
- **Keys:** Down from the filter enters the list; Up/Down move, Right/Left expand or collapse (Left on a file goes to its folder), Enter opens.
- **Mention:** hover a row and click `@` to insert its workspace-relative path into the message box.
- **Changes:** lists changed files in **Staged**, **Changes** (including partially staged), and **Untracked** groups, with lines added and removed. The caption shows commits ahead (↑) and behind (↓) the upstream branch.
- **Commit & Push:** in a Git workspace (owner-only), click **Commit & Push** in **Changes** or beside the header's branch chip to open a modal with the branch, pending files, a **Stage all** toggle, and a commit message box (`Ctrl/Cmd+Enter` submits). Supports **Commit & Push**, **Commit**, and **Push** (or **Retry Push** if the local commit succeeded and pushing failed).
- **Select:** Ctrl/Cmd+click toggles rows, Shift+click selects a range; Escape clears. Right-click a selected row to act on all of them.
- Listing, find, search, diffs, history, and downloads stay inside the workspace; opening a file link or image may preview any file the hub user can read. Workspace writes are limited to uploads, subfolder creation, and owner-only Git commits/pushes.

### File actions

Right-click a row, press the context-menu key, or click the `…` button that appears when hovering it. Rows in the tree, the changed-files view, find results, and text search results all have the menu.

| Action | Effect |
| --- | --- |
| Open, Open changes, File history | Open the viewer on the file, its diff against `HEAD`, or its Git history. |
| Reveal in file tree | Expand the tree to a find, search, or changed-file result. |
| Mention in message | Insert `@path`. |
| Ask to explain / review changes / write tests | Put a prompt naming the file in the message box; nothing is sent. |
| Copy relative path, Copy absolute path, Copy contents | Copy to the clipboard (contents: text files, first 512 KB). |
| Download | Save the file through the browser. On a folder or a selection: **Download as zip**. |
| Upload files here | On a folder: pick files to upload into it. |
| New subfolder… | On a folder: enter a name to create an empty folder inside it. Existing items are never replaced. |
| Open in terminal | Open a new [terminal](#terminal) in the folder (a file's parent). |

### Uploading and downloading

- **Upload:** drop files or folders on a folder row, the list (the open folder), or a breadcrumb. The toolbar's upload button picks files for the open folder.
- **Existing files:** a dialog offers **Replace**, **Skip existing**, or **Cancel**. Folders are never replaced.
- **Progress:** the **Uploads** list under the tree shows each file's progress, speed, and time left, with a cancel button; **Cancel all** stops the batch. Two files upload at a time.
- **Finished:** saved files stay listed with a check mark. `@` mentions a file in the message box, × dismisses a row, and the header's × closes the list. Hover over a button for its label.
- Uploads continue while you switch panels or sessions; closing the page asks first, since it cancels them.
- **Safety:** a file is written under a hidden temporary name and renamed into place only when complete. A cancelled or failed upload leaves nothing behind.
- **Downloads** use the browser's download manager, which shows progress and can cancel. Zips are built while they download, so they show no total size.

| Limit | Value |
| --- | --- |
| Upload size | 100 MB per file (a proxy may allow less) |
| Upload batch | 50 files, 1 GB |
| Zip download | 1,000 files, 2 GB before compression; symlinks leaving the workspace are skipped |

### File viewer

![File viewer modal displaying a side-by-side Git diff against HEAD in dark mode](assets/webui-diff-dark.webp)

- **Views:** tabs under the path switch between **Changes** (a side-by-side diff against `HEAD`, unified on narrow screens), **File** (syntax highlighting, raster images, video and audio players, PDF documents), **Preview** and **Source** for Markdown, static HTML (`.html`/`.htm`, rendered in a sandboxed iframe with scripts disabled), SVG (rendered as a static image with scripts disabled), and CSV/TSV tables, and **History** in a Git repository. A changed file opens on **Changes**.
- **Actions:** `@` mentions the file; `…` copies its path or contents, downloads it, or reloads it. Tools for the current view (find, wrap, zoom, change navigation) sit at the right of the tabs.
- **Zoom:** images (including SVG previews) and videos support zoom controls (25%–400%, Fit / 100%), `+` / `-` / `0`, Ctrl/Cmd+wheel, and double-clicking an image to toggle Fit and 100%.
- **Diff navigation:** the arrow buttons or Alt+Up/Down jump between changed blocks.
- **History:** the file's last 100 commits, following renames. Click one to see what it changed in the file.
- **Line references:** click a line number (Shift+click extends), or select text, then **Mention** inserts `@path:12-20`. **Copy lines** copies them.
- **Find:** Ctrl/Cmd+F finds text in the source, rendered Markdown, or CSV/TSV table previews (case-insensitive unless the query has capitals); Enter and Shift+Enter step through matches. Type `:120`, or press Ctrl/Cmd+G, to go to a line of the source.
- **Wrap:** the wrap button toggles long-line wrapping; the choice is remembered.
- Previews are capped: text shows the first 512 KB, highlighting stops above 200,000 characters, CSV/TSV tables render up to 2,000 rows, images over 16 MB and PDFs over 64 MB are not shown. Video and audio stream at any size; playback depends on the browser's codecs.

### Finding files and text

| Action | How |
| --- | --- |
| Find files | Type in the **Files** filter (or press Ctrl/Cmd+P). It filters the open folder and fuzzy-matches paths across the whole workspace; Enter opens the first match. |
| Search text | The **Search** tab in **Files** (or Ctrl/Cmd+Shift+F). Toggle match case, whole word, and regular expressions; the `…` button adds comma-separated include/exclude globs. Click a hit to open the file at that line. |

- Both skip ignored files and `.git`; text search does not follow symlinks.
- Text search needs `rg` (ripgrep) on the hub host and is search-only; ask the agent to make replacements.
- Limits keep large workspaces responsive: 50 path matches; 1,000 text matches across at most 300 files, 50 per file; files over 1 MB are skipped; searches stop after 5 seconds. A capped result says so, and a file with more than 50 matching lines shows `50+`.

## Terminal

The **Terminal** panel runs your login shell (`$SHELL -l`) on a pseudo-terminal, starting in the session workspace.

- **New:** **+** in the terminal tab bar; each tab is a separate shell. Close a tab with its **×**. **Open in terminal** in the [file actions](#file-actions) starts one in a workspace folder.
- **Persistence:** shells belong to the hub, not the browser. Closing the panel, switching sessions, reloading, or signing in again keeps them running.
- **Reconnecting:** replays the last 256 KB of output and restores terminal modes such as the alternate screen. A full-screen program (tmux, vim) is briefly resized so it redraws; inline ones (Claude Code, Codex) are not.
- **Tabs:** every open tab stays connected, so switching tabs is instant.
- **Exit:** an exited shell shows its exit code; **Restart** replaces it with a new shell.
- **Lifetime:** detaching or ending the session, the worker exiting, or stopping the hub closes its shells.
- **Keys:** a focused terminal receives every key, including the page shortcuts below. On macOS, **⌘←** / **⌘→** jump to the line's start / end and **⌘⌫** deletes to its start.
- **New lines:** **Shift+Enter** sends Ctrl+J, a new line in Claude Code and Codex prompts.
- **Browser keys:** browsers keep **Ctrl+W**, **Ctrl+T**, and **Ctrl+N**. Closing the page from a focused terminal asks first.
- **Copy and links:** programs can copy to the clipboard with OSC 52 (tmux `set-clipboard`, editors); clipboard reads are refused. URLs open in a new tab when clicked.
- **Environment:** `TERM=xterm-256color`. Variables naming the hub's own terminal (`TMUX`, `TERM_PROGRAM`, `CLAUDECODE`, …) are removed, so tmux and Claude Code start normally.
- **Resizing:** the shell is resized once, when a panel drag ends. Narrowing re-wraps lines at a shell prompt; while a program runs, lines are clipped instead so its redraw leaves no copies, and widening restores them.
- **Limits:** 8 shells per session, 32 per hub.
- **Typing ahead:** input that a busy program has not read yet waits for it, up to 1 MB.
- Linux and macOS hubs only.

### Application selection

Participating full-screen applications can provide their own right-click menu. Otherwise Ene offers **Copy** and **Paste**. Other applications keep the ordinary terminal shortcuts and menu.

- **Copy:** Cmd+C or Ctrl+Shift+C after releasing the mouse. Applications that handle the copy key receive it in order after the mouse release, even on a slow connection. If prompted, copy again. An explicit terminal selection (Shift+drag on Windows/Linux) takes precedence.
- **Paste:** Cmd+V or Ctrl+Shift+V uses native paste, even over plain HTTP. Only the **Paste** menu item requests clipboard read access. If blocked, use the shortcut. Both paths respect bracketed paste.
- **Privacy:** selection reports never access the clipboard. They travel in shared PTY output, visible to all attached viewers. Each browser caches live selections per terminal tab; only a user gesture copies or pastes.

#### Private selection protocol

This is an optional, private protocol, not a terminal standard. Browser shells advertise `TERM_SELECTION=1` for applications that send selection snapshots. SSH does not normally forward this variable. Applications can announce capabilities including `copy-key` without it and send text only on explicit copy; no environment forwarding or terminal probe is needed.

After entering the alternate screen, send `ESC ] 777;selection;<message> BEL` without spaces (`ESC` = `0x1b`, `BEL` = `0x07`).

| Message | Effect |
| --- | --- |
| `begin` | Enable only the clipboard gestures above. No editing shortcuts or **Select All**. |
| `begin;edit-keys` | Explicitly opt into the fixed editing profile below as well. |
| `app-menu` | Forward right-click via the application's mouse tracking. Suppress both the browser and terminal menus. |
| `copy-key` | Receive Cmd+C and Ctrl+Shift+C as CSI-u Ctrl+Shift+C (`ESC [ 99;6u`). Respond with the current selection via OSC 52. |
| `set;<base64>` | Cache the selection as base64-encoded UTF-8, up to 1 MiB decoded. |
| `clear` | Forget the selection. |
| `large` | Replace the selection with a too-large hint for the next copy attempt. |
| `end` | Disable the profile and discard the selection. Leaving the alternate screen also resets it. |

`app-menu` and `copy-key` are independent. Send them after each `begin`, which resets both. When enabled, Ene accepts one OSC 52 write in the focused terminal within 1.5 seconds of a local shortcut or menu action. New input, focus loss, switching tabs or ending the session cancels a pending copy. OSC 52 has no sender ID: avoid simultaneous clipboard operations in shared terminals.

If sending snapshots, report changes and send `set`, `clear`, or `large` after every application-handled left-button release, including single clicks. Reconnect replay can restore a profile, never selected text. If `begin` has scrolled out of replay, announce it again.

**`edit-keys` only:** the menu adds **Select All** (Ctrl+A). Refresh a retained selection after text input, navigation, Escape, or an editing command, even if a menu consumed the key. The application cannot supply commands or key mappings.

| Keys | Input sent |
| --- | --- |
| Ctrl+C, Ctrl+Q | Interrupt, quit (no auto-repeat) |
| Cmd or Ctrl with S, A, F | Ctrl+S, Ctrl+A, Ctrl+F (save, select all, find) |
| Cmd or Ctrl with Z | Ctrl+Z (undo) |
| Cmd or Ctrl with Y or Shift+Z | Ctrl+Y (redo) |
| Cmd+←, Cmd+→ | Home, End (`ESC [ H`, `ESC [ F`) |

## Library

The **Library** panel manages local (`bundled`, `project`, `personal`) and remote [`ene lib`](library.md) skills and personas for the session workspace.

- **Offline first:** opening the tab reads local directories and any cached checkout under `~/.ene/library/` without contacting Git. Click **Fetch remote** (or the refresh button) to pull the latest remote listing.
- **Browse and preview:** switch between **Skills** and **Personas**, search by name or description, filter between **Installed** (project/personal) and **Available** (uninstalled remote entries), and toggle bundled entries with the eye button (hidden by default). Click an entry's name to open its `SKILL.md` / `PERSONA.md` in the file viewer, or click `@` to insert its name into the composer.
- **Sync and manage:** install remote entries into `./.ene/`, upload project entries, sync single items or **Sync all**, and remove local or remote copies (click twice to confirm, same as ending a session or stopping a process).
- **Conflicts:** diverged entries offer **Ask agent** (inserts a merge prompt into the composer) alongside **Force push**.
- **Session reload:** after local changes, click **Reload** (sends `/skills reload` or `/persona reload`), or use **Load** / **Use** on an entry to activate it in the live session.

## Process output

Open a process or subagent from **Processes** or from the link under its `start_process` / `subagent` call in the conversation.

- **Log:** the full log, tail first, following live output (including a progress line still being redrawn). Load earlier output from the top, filter lines, toggle wrapping, or copy the loaded text.
- **JSON lines:** lines holding a JSON object or array (JSONL output, optionally after a prefix such as a timestamp) are syntax-highlighted.
- **Conversation:** a [`subagent`](tools.md#background-processes) opens as a read-only conversation: its task, replies, tool calls, and final result. Switch to **Log** for the raw output.
- Output follows live while scrolled to the bottom. The viewer fetches only new bytes, when the pushed process status reports growth; there is no polling.
- The last 20 exited processes stay listed. Reading requires the session to be attached here.

## Keyboard

| Keys | Action |
| --- | --- |
| Ctrl/Cmd+K | Search sessions (Enter opens or attaches the first match) |
| Ctrl/Cmd+B | Collapse or expand the sidebar (open or close it on phones) |
| Alt+Up/Down | On a sidebar session: move it up or down in its group |
| Ctrl/Cmd+F | Find in conversation |
| Ctrl/Cmd+P | Find files in the workspace |
| Ctrl/Cmd+Shift+F | Search text in workspace files |
| Ctrl/Cmd+F, Ctrl/Cmd+G | In the file viewer: find in the file, go to a line |
| Alt+Up/Down | In the file viewer: previous or next change |
| `+`, `-`, `0`, Ctrl/Cmd+wheel | In the file viewer: zoom image/SVG/video in, out, or fit |
| Escape | Close dialogs and suggestions, dismiss a question, or stop the round |

On macOS the shortcuts use Cmd; Ctrl+B, Ctrl+F, Ctrl+K, and Ctrl+P keep their text-editing meaning.

## Connection handling

- Each tab keeps its sockets alive with heartbeats and reconnects automatically with backoff, immediately when the network or tab returns.
- While disconnected, a banner appears, sending is disabled, and drafts are kept (also across reloads).
- A message whose delivery was not confirmed is re-sent after reconnecting; the hub recognizes it and never delivers it twice.
- A message the agent refuses returns to the composer.
- A message or answer over the hub's 256 KB frame limit is refused before sending and stays where you typed it.
- A tab that falls too far behind the live output (for example on a slow link) restarts at the newest page instead of skipping events.
- Reloading or closing the tab keeps sessions attached. Stopping the hub releases them for terminals.

## Network and remote access

- **Treat the token as shell access:** signed-in browsers get an interactive shell as the hub's user, can read workspace files, and start agents in any directory. Terminals start in the workspace but are not confined to it.
- Use a long random token and run the hub only on trusted networks.
- For remote access, use a protected tunnel or reverse proxy.
- Behind a reverse proxy, forward the original `Host` header. Otherwise the hub refuses the page's connections, and the page and the hub's log say why.

Cloudflare Tunnel example:

```bash
# One-time authentication and tunnel creation.
cloudflared tunnel login
cloudflared tunnel create ene
cloudflared tunnel route dns ene ene.example.com
```

Run the hub and tunnel in separate terminals:

```bash
ene hub --port 8765
```

```bash
cloudflared tunnel run --url http://127.0.0.1:8765 ene
```

Then open `https://ene.example.com` and sign in with the Ene Web UI token.
