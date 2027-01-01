/** Wire types shared with the hub (`ene/hub/server.py`). */

export type SessionState = 'working' | 'waiting' | 'done' | 'starting' | string

export type SessionSummary = {
  id: string
  title: string
  name: string
  cwd: string
  model: string
  host: string
  conversation_id: string
  /** Owner-only: pins a share selection to the conversation displayed in the picker. */
  share_epoch?: string
  preview: string
  /** 'web' when this hub owns the session, 'terminal' when a terminal does, '' when free. */
  attached_by: string
  state: SessionState
  watchers?: number
  background?: number
  viewers?: number
  starred?: boolean
}

/** Public picker metadata from the authenticated, session-scoped peer directory. */
export type SessionPeer = { peer_id: string; name: string; cwd: string; state: string }

export type StarredSession = {
  workspace: string
  conversation_id: string
  name: string
  model: string
  persona: string
  reasoning_effort: string
  starred_at: number
  updated_at: number
  preview: string
  available: boolean
}

export type PromptOption = {
  label: string
  description?: string
}

export type Prompt = {
  id: string
  /** `choice`: an `ask_user` question; its answer is `encodeChoiceAnswer` JSON. */
  kind: 'select' | 'text' | 'choice'
  message: string
  choices: string[]
  default: string
  options?: PromptOption[]
  multiple?: boolean
  allow_other?: boolean
}

export type PlanStatus = 'pending' | 'in_progress' | 'completed'

/** One step of the agent's live task plan (`update_plan`). */
export type PlanStep = {
  step: string
  status: PlanStatus
}

export type PendingMessage = {
  id: string
  text: string
  source: string
  action_id?: string | null
  appendable?: boolean
  /** False for `/wait` messages, which run after the current round instead of joining it. */
  steer?: boolean
  /** Epoch seconds when a delayed `/wait` message becomes ready. */
  ready_at?: number | null
}

export type ProcessActivity = {
  process_id: string
  label: string
  /** Shell command, whitespace-collapsed and clipped. */
  command?: string
  elapsed_seconds: number
  last_line: string
  watching?: boolean
  status?: 'running' | 'exited'
  exit_code?: number | null
  /** Bytes captured in the log so far; viewers fetch only what they lack. */
  log_bytes?: number
  /** Bytes of structured agent events; non-zero for a subagent. */
  events_bytes?: number
  kind?: 'shell' | 'agent'
}

/** One byte range of a process log (exact) or event file (whole lines). */
export type ProcessOutput = {
  start: number
  end: number
  size: number
  status: 'running' | 'exited'
  text?: string
  events?: ServerEvent[]
}

export type ProcessSnapshot = {
  running: number
  finished: number
  processes: ProcessActivity[]
}

export type ContextSnapshot = {
  context_tokens: number
  context_limit: number
  input_tokens: number
  output_tokens: number
  cached_tokens: number
  reasoning_tokens?: number
  model?: string
  model_icon?: string
  /** Absent when the model has no configurable reasoning effort. */
  reasoning_effort?: string
  /** Native reasoning effort levels supported by the active model. */
  reasoning_efforts?: string[]
}

export type Indicator = {
  label?: string
  suffix?: string
  started_at?: number
  progress?: boolean
  countdown?: number | null
  round_elapsed?: number | null
  context_tokens?: number
  context_limit?: number
  input_tokens?: number
  output_tokens?: number
  cached_tokens?: number
  /** Live output tokens/s estimate while a model response streams. */
  tps?: number | null
  /** Time to first token of the current streamed request, once it arrived. */
  ttft?: number | null
}

/** One agent round, recorded and persisted by the agent (ene/backend/rounds.py). */
export type RoundStats = {
  id: string
  index: number
  /** 'user', 'notification', or 'continue'. */
  kind: string
  model: string
  prompt: string
  started_at: number
  ended_at: number | null
  duration: number
  /** Event seq where the round began in this view; 0 for rounds from history. */
  start_seq: number
  input_tokens: number
  output_tokens: number
  cached_tokens: number
  reasoning_tokens: number
  context_tokens: number
  context_limit: number
  tool_calls: number
  tool_failures: number
  edits: number
  cancelled: boolean
  model_calls: number
  /** Seconds spent waiting on model requests. */
  model_time: number
  /** Seconds spent running tool calls. */
  tool_time: number
  /** Mean time to first token over the round's streamed requests. */
  ttft: number | null
  /** Output tokens per second while generating. */
  tps: number | null
}

export type StateFrame = {
  type: 'state'
  csrf: string
  session: string
  stream_id: string
  latest_seq: number
  /** First seq the server streams after this frame. */
  replay_from: number
  /** Seq to request older history before, or null when none is retained. */
  history_before: number | null
  /** Full detail starts here; older history is condensed to messages. */
  detail_from: number | null
  operation_id: string | null
  process_status: string
  processes?: ProcessSnapshot
  context_status: ContextSnapshot | null
  active_indicator: Indicator | null
  commands: Record<string, string>
  prompt: Prompt | null
  plan?: PlanStep[]
  pending: PendingMessage | null
  info?: Record<string, string>
  rounds?: RoundStats[]
  /** The running round: its latest live snapshot, or only its start before one. */
  active_round?: (Partial<RoundStats> & { started_at: number }) | null
  /**
   * Same link, rebuilt timeline (this browser fell behind retained history):
   * actions in flight are still answered on it.
   */
  resync?: boolean
  /** Largest frame the hub accepts; a bigger one closes the socket. */
  max_frame_bytes?: number
  /** Active browser viewers currently showing this session. */
  viewers?: number
}

/** One page of older events, answering a `history` request. */
export type HistoryFrame = {
  type: 'history'
  session: string
  stream_id: string
  before: number
  events: ServerEvent[]
  history_before: number | null
  detail_from: number | null
}

export type ServerEvent = {
  type: string
  seq?: number
  timestamp?: number
  data?: Record<string, unknown>
  // Acknowledgements.
  ok?: boolean
  error?: string
  action_id?: string
  duplicate?: boolean
}

export type ClientAction =
  | { type: 'submit'; text: string; action_id: string }
  | { type: 'withdraw_pending'; id: string; action_id: string }
  | { type: 'prompt_response'; id: string; answer: string }
  | { type: 'prompt_cancel'; id: string }
  | { type: 'cancel'; operation_id: string | null }
  | { type: 'history'; before: number }
  | { type: 'visibility'; active: boolean }

export type DirEntry = {
  name: string
  type: 'dir' | 'file'
  size: number
  mtime: number
  hidden: boolean
  symlink: boolean
}

export type DirListing = {
  root: string
  path: string
  entries: DirEntry[]
  truncated: boolean
}

export type FilePreview = {
  path: string
  name: string
  size: number
  mtime: number
  kind: 'text' | 'image' | 'video' | 'audio' | 'pdf' | 'binary'
  mime?: string
  text?: string
  truncated?: boolean
  too_large?: boolean
}

export type GitChange = {
  path: string
  status: 'modified' | 'added' | 'deleted' | 'renamed' | 'copied' | 'conflict' | 'untracked'
  /** Changes in the index; with `unstaged` too, the file is partially staged. */
  staged: boolean
  /** Changes in the working tree not yet staged (always set for untracked files). */
  unstaged: boolean
  /** Lines added and removed against HEAD; null when unknown (binary, too large). */
  added: number | null
  removed: number | null
}

export type GitCommit = {
  hash: string
  short: string
  author: string
  /** Unix seconds. */
  time: number
  subject: string
  /** The file's workspace-relative path at this commit; null when outside the workspace. */
  path: string | null
}

export type GitLog = { path: string; commits: GitCommit[]; truncated: boolean }

export type GitBranch = {
  git: boolean
  branch: string
  detached: boolean
}

export type FoundPath = { path: string; type: 'dir' | 'file' }

export type FindResult = { results: FoundPath[]; truncated: boolean }

export type SearchMatch = {
  line: number
  /** Preview of the line; long lines are clipped around the first match. */
  text: string
  /** Character [start, end) ranges of matches within ``text``. */
  ranges: Array<[number, number]>
  clipped: boolean
}

export type SearchResult = {
  root: string
  /** ``capped``: the file has more matching lines than ``per_file_limit``; only those were read. */
  files: Array<{ path: string; matches: SearchMatch[]; capped: boolean }>
  match_count: number
  file_count: number
  truncated: boolean
  reason: 'limit' | 'timeout' | 'cancelled' | null
  per_file_limit: number
}

export type SearchOptions = { regex: boolean; case: boolean; word: boolean; include: string; exclude: string }

export type GitChanges = {
  git: boolean
  branch: string
  detached?: boolean
  truncated?: boolean
  changes: GitChange[]
  /** Set when the folder is a repo but `git status` failed or timed out. */
  error?: string
  /** Tracking branch, and commits ahead of and behind it, when there is one. */
  upstream?: string
  ahead?: number
  behind?: number
}

export type GitCommitPushResult = {
  committed: boolean
  pushed: boolean
  commit: string
  branch: string
  upstream: string
  push_error: string
  changes: GitChanges
}

export type GitDiff = {
  path: string
  status: 'added' | 'deleted' | 'modified' | 'unchanged'
  old: string
  new: string
  binary: boolean
  too_large: boolean
}

export type FsListing = {
  path: string
  parent: string
  entries: { name: string; path: string; hidden: boolean }[]
}

export type SessionOptions = {
  models: string[]
  default_model: string
  /** Model alias → API model ID (for brand icon matching). */
  model_ids?: Record<string, string>
  personas: string[]
  default_persona: string
  reasoning_efforts: string[]
  /** Model alias → native effort levels it supports (empty when none). */
  model_reasoning_efforts?: Record<string, string[]>
  /** Model alias → the effort it starts at when none is chosen. */
  default_reasoning_efforts: Record<string, string>
}

export type ConversationSummary = {
  id: string
  name: string
  message_count: number | string
  round_id: number | string
  last_user_message: string
  /** Last saved, in epoch seconds. */
  updated_at: number
  live: boolean
}

export type NewSessionRequest = {
  cwd: string
  name: string
  model: string
  persona: string
  reasoning_effort: string
  resume: string
}

export function isPrompt(value: unknown): value is Prompt {
  if (!value || typeof value !== 'object') return false
  const v = value as Record<string, unknown>
  if (
    typeof v.id !== 'string' ||
    (v.kind !== 'select' && v.kind !== 'text' && v.kind !== 'choice') ||
    typeof v.message !== 'string' ||
    !Array.isArray(v.choices) ||
    typeof v.default !== 'string'
  ) {
    return false
  }
  if (v.kind !== 'choice') return true
  return (
    Array.isArray(v.options) &&
    v.options.length > 0 &&
    v.options.every(
      (option) =>
        option !== null &&
        typeof option === 'object' &&
        typeof (option as PromptOption).label === 'string' &&
        ((option as PromptOption).description === undefined || typeof (option as PromptOption).description === 'string'),
    )
  )
}

/** The answer wire form for `choice` prompts (validated again by the worker). */
export function encodeChoiceAnswer(selected: string[], other: string | null): string {
  return JSON.stringify({ selected, other: other && other.trim() ? other.trim() : null })
}

const PLAN_STATUSES = new Set<string>(['pending', 'in_progress', 'completed'])

/** Plan steps from untrusted frame or event data; anything malformed is dropped. */
export function parsePlan(value: unknown): PlanStep[] {
  if (!Array.isArray(value)) return []
  return value.flatMap((item) => {
    if (!item || typeof item !== 'object') return []
    const { step, status } = item as Record<string, unknown>
    return typeof step === 'string' && typeof status === 'string' && PLAN_STATUSES.has(status)
      ? [{ step, status: status as PlanStatus }]
      : []
  })
}

export type TerminalInfo = {
  id: string
  title: string
  shell: string
  alive: boolean
  exit_code: number | null
  created: number
}

export type TerminalListing = {
  supported: boolean
  terminals: TerminalInfo[]
}

export type LibraryKind = 'skill' | 'persona'

export type LibrarySource = 'bundled' | 'project' | 'personal'

export type LibrarySyncStatus =
  | 'synced'
  | 'local_ahead'
  | 'remote_ahead'
  | 'conflict'
  | 'local_only'
  | 'remote_removed'
  | 'not_installed'
  | 'invalid'

export type LibraryItem = {
  name: string
  kind: LibraryKind
  description: string
  effective_source: LibrarySource | null
  local_path: string | null
  project_path: string | null
  remote_path: string | null
  in_project: boolean
  in_remote: boolean
  sync_status: LibrarySyncStatus | null
  warnings: string[]
  shadowed: boolean
  shadowed_by: string | null
}

export type LibraryIssues = {
  shadowed: Array<{ name: string; path: string; shadowed_by: string }>
  local_errors: Array<{ name: string; reason: string }>
  remote_errors: Array<{ name: string; reason: string }>
}

export type LibraryState = {
  kind: LibraryKind
  configured: boolean
  repo: string | null
  cached: boolean
  /** Epoch seconds when the local cache was last fetched/checked out. */
  fetched_at: number | null
  remote_error: string | null
  items: LibraryItem[]
  issues: LibraryIssues
}

export type LibraryActionOutcome = {
  name: string
  status: string
  path?: string
  commit?: string | null
  error?: string
}

export type LibraryMutationResponse = {
  results: LibraryActionOutcome[]
  state: LibraryState
}
