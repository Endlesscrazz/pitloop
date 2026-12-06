export type OcxTaskState = 'needs_you' | 'failed' | 'ready_to_merge' | 'running'

export type Scope = {
  role: 'executor' | 'project' | 'global'
  project: string | null
}

export interface OcxTask {
  task_id: string
  project: string
  state: OcxTaskState
  executor?: string | null
  model?: string | null
  worktree?: string | null
  herdr_pane_id?: string | null
  herdr_agent?: string | null
  herdr_state?: string | null
  review_rounds?: number
  last_review_lane?: string | null
  last_event_at?: string | null
  elapsed_sec?: number | null
  summary?: string | null
}

export interface OcxTelemetry {
  today_total_tokens: number
  today_input_tokens?: number
  today_cache_read_tokens?: number
  today_output_tokens?: number
  cache_hit_ratio?: number
  shunt_tokens_saved?: number
}

export interface OcxGoalSummary {
  goal_id: string
  title: string
  project?: string | null
  wave_branch?: string | null
  planned: number
  running: number
  ready: number
  merged: number
  needs_you: number
  failed: number
}

export interface OcxStateSnapshot {
  version: 1
  updated_at?: string
  counts: Partial<Record<OcxTaskState, number>>
  tasks: OcxTask[]
  telemetry?: OcxTelemetry | null
  goals?: OcxGoalSummary[] | null
}

export interface OcxModState {
  scope: Scope
  snapshot: OcxStateSnapshot | null
  expanded: boolean
  hidden: boolean
  seeded: boolean
  previousStates: Record<string, string>
  dismissedKeys?: Record<string, string>
  paneOwners?: Record<string, { key: string; epochMs: number }>
  statePath: string | null
  lastMtimeMs: number | null
  lastSize: number | null
}

declare module 'claude-code' {
  interface PluginState {
    'ocx-mod': { view: OcxModState }
  }
}
