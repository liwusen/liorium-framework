export interface EventFrame {
  seq: number
  ts: number
  event: Record<string, unknown>
}

export interface NodeInfo {
  name: string
  path: string
  is_directory: boolean
  is_symbolic: boolean
  is_lazy: boolean
  is_mount_point: boolean
  writable: boolean
  removable: boolean
  readonly: boolean
  description: string
  meta: Record<string, unknown>
  content_kind: 'text' | 'image' | 'binary' | null
  size: number | null
}

export interface MountInfo {
  prefix: string
  readonly: boolean
  description: string
  owner_id: string
}

export type ReadResult =
  | { kind: 'text'; text: string; size: number; truncated: boolean }
  | { kind: 'image' | 'binary'; mime: string; base64: string; size: number }
  | { kind: 'image' | 'binary'; mime: string; size: number; too_large: true }

export interface ToolInfo {
  name: string
  description: string
  schema: Record<string, unknown>
  invokable: boolean
}

export interface JobInfo {
  id: string
  name: string
  args: Record<string, unknown>
  state: 'running' | 'done' | 'error' | 'cancelled' | string
  started_at: number
  finished_at: number | null
  result: unknown
  error: string | null
  result_truncated?: boolean
  result_size?: number
}

export interface RealmInfo {
  id: string
  state: string
  error?: string | null
  tools?: string[]
  mounts?: string[]
  shared?: boolean
  context_due?: number
  context_injections?: number
}

export interface QueueBucketInfo {
  id: string
  label: string
  count: number
  opens_turn: boolean
  description: string
}

export interface QueueItemInfo {
  id: string
  source: string
  state: string
  origin: string
  bucket: string
  text: string
  pushed_at: number
  deadline: number | null
  extra: Record<string, unknown>
  age_seconds?: number | null
  deadline_in_seconds?: number | null
}

export interface QueuesInfo {
  queue_depth: number
  pending_context: number
  buckets: QueueBucketInfo[]
  items: QueueItemInfo[]
  queue_max: number
  env_interval: number
  env_remaining: number
  batch_window: {
    quiet_gap: number
    min_age: number
    max_age: number
    max_size: number
  }
}

export interface PromptPartInfo {
  source: string
  label: string
  kind: string
  text: string
}

export interface PromptsInfo {
  text: string
  fingerprint: string
  parts: PromptPartInfo[]
}

export interface RealmDetailInfo {
  id: string
  state: string
  error?: string | null
  shared: boolean
  class: string
  module: string
  config: Record<string, unknown>
  requires: string[]
  state_scope: string
  instance_scope: string
  context_every: number
  context_due: number
  context_injections: number
  context_first: boolean
  started_at: number | null
  tools: { name: string; description: string }[]
  mounts: string[]
  hooks: string[]
  prompt_fragment: string
}

export interface FrontendHttpMount {
  prefix: string
  url_path: string
  inflight: number
  retired: boolean
}

export interface FrontendInfo {
  id: string
  conversation: string
  state: string
  error?: string | null
  type: string
  source: string
  requires: string[]
  config: Record<string, unknown>
  details: Record<string, unknown>
  http: FrontendHttpMount[]
}

export interface UsageTotals {
  input_tokens?: number
  output_tokens?: number
  cache_read_tokens?: number
  cache_write_tokens?: number
  reasoning_tokens?: number
  total_tokens?: number
  context_tokens?: number
  calls?: number
  [key: string]: unknown
}

export interface UsageInfo {
  model?: string
  totals?: UsageTotals
  context_tokens?: number
  context_reported?: boolean
  context_window?: number
  compact_threshold?: number
  context_stale?: boolean
  [key: string]: unknown
}

export interface HarnessInfo {
  agent_id?: string
  thread_id?: string
  turn_id?: string | null
  workspace_root?: string
  model?: string
  api_format?: string
  realms?: string[]
  bridge_version?: number
  inbox_dir?: string | null
  conversation?: string
  [key: string]: unknown
}

export interface AgentStatusInfo {
  agent_id?: string
  running?: boolean
  turn_id?: string | null
  queue_depth?: number
  spec_fingerprint?: string
  epoch?: Record<string, unknown>
  realms?: RealmInfo[]
  messages?: number
  pending_context?: number
  pending_by_bucket?: [string, number][]
  started?: boolean
  closed?: boolean
  model?: string
  context_window?: number
  compact_threshold?: number
  context_stale?: boolean
  usage?: UsageTotals
  [key: string]: unknown
}
