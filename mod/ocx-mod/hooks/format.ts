import type {
  OcxGoalSummary as BaseGoalSummary,
  OcxModState,
  OcxStateSnapshot as BaseStateSnapshot,
  OcxTask,
  OcxTaskState,
  OcxTelemetry,
  Scope,
} from '../types/index.d.ts'

export type { Scope } from '../types/index.d.ts'
/** Goal rollup as published in state.json; `owner_planner` is optional and absent on older snapshots. */
export type OcxGoalSummary = BaseGoalSummary & { owner_planner?: string | null }
/** A planner session blocked on the user's input or approval, as published in state.json `planner_waits`. */
export type OcxPlannerWait = {
  pane_id: string
  session?: string | null
  planner_name: string
  project?: string | null
  harness?: string | null
  reason: string
  updated_at: string
}
type OcxStateSnapshot = Omit<BaseStateSnapshot, 'goals'> & {
  goals?: OcxGoalSummary[] | null
  planner_waits?: OcxPlannerWait[]
}
/** Mod view state: the shared state plus the Option A profile badge and goal-cycling cursor. */
export type OcxModViewState = Omit<OcxModState, 'snapshot'> & {
  snapshot: OcxStateSnapshot | null
  goalIndex: number
  profileName: string | null
  projectOptIn?: boolean
  dismissedWaits?: Record<string, string>
}
export type ExpandedLine = {
  text: string
  tone: 'header' | 'needs_you' | 'failed' | 'ready' | 'running' | 'dim'
}
export type StatusChip = {
  key: string
  dot: string
  count: number
  label: string
  color: 'warning' | 'error' | 'success' | 'claude' | 'subtle'
}
export type HighlightItem = {
  taskId: string
  project: string
  state: OcxTaskState
  paneId: string | null
  reviewRounds: number
}
export type StripModel = {
  scopeLabel: string
  chips: StatusChip[]
  highlight: HighlightItem | null
  staleHidden: number
  totalVisible: number
}

const GROUPS: Array<{ state: OcxTaskState; label: string; tone: ExpandedLine['tone'] }> = [
  { state: 'needs_you', label: 'NEEDS YOU', tone: 'needs_you' },
  { state: 'failed', label: 'FAILED', tone: 'failed' },
  { state: 'ready_to_merge', label: 'READY TO MERGE', tone: 'ready' },
  { state: 'running', label: 'RUNNING', tone: 'running' },
]
const STATES = new Set<string>(GROUPS.map(group => group.state))
const ALERTS: Record<string, string> = {
  needs_you: 'needs you',
  ready_to_merge: 'ready to merge',
  failed: 'failed',
}
const DEFAULT_FRESH_HOURS = 24

function isObject(value: unknown): value is Record<string, unknown> {
  return typeof value === 'object' && value !== null && !Array.isArray(value)
}

function isNonNegativeFinite(value: unknown): value is number {
  return typeof value === 'number' && Number.isFinite(value) && value >= 0
}

function isNonNegativeSafeInt(value: unknown): value is number {
  return typeof value === 'number' && Number.isSafeInteger(value) && value >= 0
}

function isGoalSummary(value: unknown): value is OcxGoalSummary {
  if (!isObject(value)) return false
  if (typeof value.goal_id !== 'string' || !value.goal_id.trim()) return false
  if (typeof value.title !== 'string' || !value.title.trim()) return false
  if (value.project != null && typeof value.project !== 'string') return false
  if (value.wave_branch != null && typeof value.wave_branch !== 'string') return false
  if (value.owner_planner != null && typeof value.owner_planner !== 'string') return false
  const intFields = ['planned', 'running', 'ready', 'merged', 'needs_you', 'failed'] as const
  return intFields.every(field => isNonNegativeSafeInt(value[field]))
}

function isPlannerWait(value: unknown): value is OcxPlannerWait {
  if (!isObject(value)) return false
  if (typeof value.pane_id !== 'string' || !value.pane_id.trim()) return false
  if (typeof value.planner_name !== 'string' || !value.planner_name.trim()) return false
  if (typeof value.reason !== 'string' || typeof value.updated_at !== 'string') return false
  return ['session', 'project', 'harness'].every(field => value[field] == null || typeof value[field] === 'string')
}

function isTelemetry(value: unknown): value is OcxTelemetry {
  return isObject(value) && isNonNegativeFinite(value.today_total_tokens) &&
    Object.values(value).every(field => field === undefined || isNonNegativeFinite(field)) &&
    (value.cache_hit_ratio === undefined || Number(value.cache_hit_ratio) <= 1)
}

function isTask(value: unknown): value is OcxTask {
  if (!isObject(value)) return false
  if (typeof value.task_id !== 'string' || !value.task_id.trim()) return false
  if (typeof value.project !== 'string' || !value.project.trim()) return false
  if (typeof value.state !== 'string' || !STATES.has(value.state)) return false
  const textFields = [
    'executor', 'model', 'worktree', 'herdr_pane_id', 'herdr_agent', 'herdr_state',
    'last_review_lane', 'last_event_at', 'summary',
  ]
  if (!textFields.every(field => value[field] == null || typeof value[field] === 'string')) return false
  if (value.review_rounds !== undefined &&
      (!Number.isSafeInteger(value.review_rounds) || Number(value.review_rounds) < 0)) return false
  return value.elapsed_sec == null ||
    (typeof value.elapsed_sec === 'number' && Number.isFinite(value.elapsed_sec) && value.elapsed_sec >= 0)
}

function singleLine(value: string): string {
  return value.replace(/[\u0000-\u001f\u007f-\u009f\u2028\u2029]/g, ' ').replace(/\s+/g, ' ').trim()
}

/** Prefer a specific task reason over generic state labels from legacy snapshots. */
export function whyAttention(task: OcxTask): string {
  const summary = singleLine(task.summary ?? '')
    .replace(/^(?:needs[_ ]you|ready[_ ]to[_ ]merge|dispatch failed|failed)\s*(?:·|:)\s*/i, '')
  const generic = /^(?:queued|running|verifying|reviewing|needs[_ ]you|ready(?:[_ ]to[_ ]merge)?|failed)(?: \([^)]*\))?(?: · \d+ reviews?)?$/i
  if (summary && !generic.test(summary) && summary.toLowerCase() !== 'blocked in herdr') {
    return summary
  }
  if (task.state === 'needs_you') {
    if (task.herdr_state === 'blocked') return 'waiting for your answer'
    if ((task.review_rounds ?? 0) >= 3) return 'review stuck (R' + task.review_rounds + ')'
    return 'needs decision'
  }
  if (task.state === 'failed') return 'failed'
  if (task.state === 'ready_to_merge') {
    if (task.herdr_state === 'done') return 'finished · ready to review'
    if ((task.review_rounds ?? 0) > 0) return 'R' + task.review_rounds + ' clean · merge'
    return 'ready to merge'
  }
  return singleLine(task.herdr_state ?? '') || 'running'
}

function limit(value: number, fallback: number): number {
  return Number.isFinite(value) ? Math.max(0, Math.floor(value)) : fallback
}

function truncate(text: string, maxWidth: number): string {
  const characters = Array.from(text)
  if (characters.length <= maxWidth) return text
  if (maxWidth <= 3) return '.'.repeat(maxWidth)
  return characters.slice(0, maxWidth - 3).join('').trimEnd() + '...'
}

function title(scope: Scope): string {
  return scope.role === 'project' ? `ocx [${singleLine(scope.project ?? '')}]` : 'ocx'
}

export function parseEpochMs(iso: string | null | undefined): number | null {
  if (!iso || typeof iso !== 'string') return null
  const ms = Date.parse(iso)
  return Number.isFinite(ms) ? ms : null
}

/** Keep live Herdr tasks and tasks updated within freshHours so dead week-old worktrees do not clutter the strip. */
export function selectFreshTasks(
  tasks: OcxTask[],
  nowMs?: number,
  freshHours = DEFAULT_FRESH_HOURS,
  paneOwners?: Record<string, PaneOwnerRecord>,
): { active: OcxTask[]; staleCount: number } {
  const referenceMs = typeof nowMs === 'number' && Number.isFinite(nowMs) ? nowMs : Date.now()
  const cutoffMs = referenceMs - Math.max(0, freshHours) * 3_600_000
  const active: OcxTask[] = []
  let staleCount = 0
  const owners = livePaneOwners(tasks, paneOwners)
  for (const task of tasks) {
    if (isClosedOrIdleNoise(task)) continue
    if (task.herdr_pane_id && owners.get(task.herdr_pane_id) === task) {
      active.push(task)
      continue
    }
    const eventMs = parseEpochMs(task.last_event_at)
    if (eventMs === null || eventMs >= cutoffMs) {
      active.push(task)
    } else {
      staleCount += 1
    }
  }
  return { active, staleCount }
}

export function buildStripModel(
  tasks: OcxTask[],
  scope: Scope,
  nowMs?: number,
  freshHours = DEFAULT_FRESH_HOURS,
): StripModel | null {
  if (scope.role === 'executor') return null
  const { active, staleCount } = selectFreshTasks(tasks, nowMs, freshHours)
  if (active.length === 0) return null

  const needsYou = active.filter(task => task.state === 'needs_you')
  const failed = active.filter(task => task.state === 'failed')
  const running = active.filter(task => task.state === 'running')
  const ready = active.filter(task => task.state === 'ready_to_merge')

  const chips: StatusChip[] = []
  if (needsYou.length > 0) {
    chips.push({ key: 'needs_you', dot: '!', count: needsYou.length, label: 'needs you', color: 'warning' })
  }
  if (failed.length > 0) {
    chips.push({ key: 'failed', dot: 'x', count: failed.length, label: 'failed', color: 'error' })
  }
  if (running.length > 0) {
    chips.push({ key: 'running', dot: '●', count: running.length, label: 'live', color: 'claude' })
  }
  if (ready.length > 0) {
    chips.push({ key: 'ready', dot: '✓', count: ready.length, label: 'ready', color: 'success' })
  }

  const top = needsYou[0] ?? failed[0] ?? running.find(item => item.herdr_state === 'working') ?? running[0] ?? ready[0] ?? null
  const highlight: HighlightItem | null = top
    ? {
        taskId: singleLine(top.task_id),
        project: singleLine(top.project),
        state: top.state,
        paneId: top.herdr_pane_id ? singleLine(top.herdr_pane_id) : null,
        reviewRounds: top.review_rounds ?? 0,
      }
    : null

  return {
    scopeLabel: scope.role === 'project' ? singleLine(scope.project ?? '') : 'all',
    chips,
    highlight,
    staleHidden: staleCount,
    totalVisible: active.length,
  }
}

export function detectScope(cwd: string): Scope {
  if (/\/\.claude\/worktrees(?:\/|$)|-worktrees(?:\/|$)/.test(cwd)) {
    return { role: 'executor', project: null }
  }
  const projectMatch = /\/projects\/([^/]+)(?:\/([^/]+))?/.exec(cwd)
  if (projectMatch) {
    return { role: 'project', project: (projectMatch[1] === 'Clones' ? projectMatch[2] : projectMatch[1]) || null }
  }
  if (/\/(?:projects|general|hub)(?:\/|$)/.test(cwd)) {
    return { role: 'project', project: null }
  }
  return { role: 'global', project: null }
}

export function parseStateJson(raw: string): OcxStateSnapshot | null {
  try {
    const snapshot: unknown = JSON.parse(raw)
    if (!isObject(snapshot) || snapshot.version !== 1 || !Array.isArray(snapshot.tasks)) return null
    if (!isObject(snapshot.counts) || !snapshot.tasks.every(isTask)) return null
    if (!Object.values(snapshot.counts).every(count => Number.isSafeInteger(count) && Number(count) >= 0)) return null
    if (snapshot.updated_at !== undefined && typeof snapshot.updated_at !== 'string') return null
    if (snapshot.telemetry != null && !isTelemetry(snapshot.telemetry)) return null
    if (snapshot.goals != null && (!Array.isArray(snapshot.goals) || !snapshot.goals.every(isGoalSummary))) return null
    // planner_waits is optional: absent stays absent (older snapshots round-trip unchanged);
    // malformed entries are dropped instead of rejecting the whole snapshot. Readers use selectPlannerWaits.
    if (snapshot.planner_waits !== undefined) {
      snapshot.planner_waits = Array.isArray(snapshot.planner_waits) ? snapshot.planner_waits.filter(isPlannerWait) : []
    }
    return snapshot as unknown as OcxStateSnapshot
  } catch {
    return null
  }
}

function compactTokenCount(value: number, wholeThousands = false): string {
  if (value >= 999_500) return `${Number((value / 1_000_000).toFixed(1))}M`
  if (value >= 1_000) {
    const decimals = wholeThousands || value >= 100_000 ? 0 : 1
    return `${Number((value / 1_000).toFixed(decimals))}k`
  }
  return String(Math.round(value))
}

/** Display published token totals without reading logs or calling a model. */
export function formatTokenCompact(telemetry?: OcxTelemetry | null): string | null {
  if (!telemetry || !isTelemetry(telemetry)) return null
  const saved = telemetry.shunt_tokens_saved ?? 0
  if (telemetry.today_total_tokens <= 0 && saved <= 0) return null
  const parts = [`${compactTokenCount(telemetry.today_total_tokens)} tok`]
  const cacheRatio = telemetry.cache_hit_ratio ?? 0
  if (cacheRatio > 0) parts.push(`${Math.round(cacheRatio * 100)}% cache`)
  if (saved > 0) parts.push(`-${compactTokenCount(saved, true)} shunted`)
  return parts.join(' · ')
}

export function formatGoalCompact(goals?: OcxGoalSummary[] | null): string | null {
  if (!Array.isArray(goals) || goals.length === 0) return null
  const valid = goals.filter(isGoalSummary)
  if (valid.length === 0) return null
  if (valid.length === 1) {
    const goal = valid[0]
    if (!goal) return null
    const parts = [`Goal ${singleLine(goal.goal_id)}`, `${goal.merged}/${goal.planned} merged`]
    if (goal.running > 0) parts.push(`${goal.running} live`)
    if (goal.ready > 0) parts.push(`${goal.ready} ready`)
    if (goal.needs_you > 0) parts.push(`${goal.needs_you} needs you`)
    if (goal.failed > 0) parts.push(`${goal.failed} failed`)
    return parts.join(' · ')
  }
  let sumPlanned = 0
  let sumRunning = 0
  let sumReady = 0
  let sumMerged = 0
  let sumNeedsYou = 0
  let sumFailed = 0
  for (const goal of valid) {
    sumPlanned += goal.planned
    sumRunning += goal.running
    sumReady += goal.ready
    sumMerged += goal.merged
    sumNeedsYou += goal.needs_you
    sumFailed += goal.failed
  }
  const parts = [`${valid.length} goals`, `${sumMerged}/${sumPlanned} merged`]
  if (sumRunning > 0) parts.push(`${sumRunning} live`)
  if (sumReady > 0) parts.push(`${sumReady} ready`)
  if (sumNeedsYou > 0) parts.push(`${sumNeedsYou} needs you`)
  if (sumFailed > 0) parts.push(`${sumFailed} failed`)
  return parts.join(' · ')
}

export function formatGoalRows(goals?: OcxGoalSummary[] | null, maxRows = 4): string[] {
  if (!Array.isArray(goals) || goals.length === 0) return []
  const budget = limit(maxRows, 4)
  if (budget === 0) return []
  const valid = goals.filter(isGoalSummary).slice(0, budget)
  return valid.map(goal => {
    const parts = [
      singleLine(goal.goal_id),
      `${goal.merged}/${goal.planned} merged`,
      `${goal.running} live`,
      `${goal.ready} ready`,
    ]
    if (goal.needs_you > 0) parts.push(`${goal.needs_you} needs you`)
    if (goal.failed > 0) parts.push(`${goal.failed} failed`)
    const wave = goal.wave_branch ? singleLine(goal.wave_branch) : ''
    if (wave) parts.push(wave)
    const owner = goal.owner_planner ? singleLine(goal.owner_planner) : ''
    if (owner) parts.push(`owner: ${owner}`)
    return truncate(parts.join(' · '), 100)
  })
}

const RAIL_CELLS = 8

function isGoalOpen(goal: OcxGoalSummary): boolean {
  return goal.merged < goal.planned || goal.running > 0 || goal.needs_you > 0 || goal.failed > 0
}

/** Open goals first, finished goals last; the original order is kept inside each group. */
export function sortGoalsForRail(goals?: OcxGoalSummary[] | null): OcxGoalSummary[] {
  const valid = Array.isArray(goals) ? goals.filter(isGoalSummary) : []
  return [...valid.filter(isGoalOpen), ...valid.filter(goal => !isGoalOpen(goal))]
}

/** Fixed-width goal progress bar: ▓ filled, ░ empty. Only a finished goal fills every cell. */
export function formatGoalBar(merged: number, planned: number, cells = RAIL_CELLS): { bar: string; percent: number } {
  const width = Math.max(1, Math.min(16, Math.floor(cells)))
  const done = Math.max(0, Math.floor(merged))
  const total = Math.max(Math.floor(planned), 1)
  const clamped = Math.min(done, total)
  let filled = Math.round((clamped * width) / total)
  if (clamped > 0 && filled === 0) filled = 1
  if (clamped < total && filled >= width) filled = width - 1
  return {
    bar: '▓'.repeat(filled) + '░'.repeat(width - filled),
    percent: Math.floor((clamped * 100) / total),
  }
}

/**
 * Line 2 of the Option A mission strip: one goal at a time, e.g.
 * `[1/3] my-app · v2-launch  ▓▓▓▓▓░░░ 62% (5/8) · owner: app-planner`.
 * Returns null when no goal is in scope so the strip stays one line.
 */
export function formatGoalRail(goals: OcxGoalSummary[] | null | undefined, activeIndex: number, maxWidth = 100): string | null {
  const sorted = sortGoalsForRail(goals)
  if (sorted.length === 0) return null
  const index = Number.isFinite(activeIndex) ? Math.trunc(activeIndex) : 0
  const goal = sorted[((index % sorted.length) + sorted.length) % sorted.length]!
  const { bar, percent } = formatGoalBar(goal.merged, goal.planned)
  const project = goal.project ? singleLine(goal.project) : ''
  const name = project ? `${project} · ${singleLine(goal.goal_id)}` : singleLine(goal.goal_id)
  const owner = goal.owner_planner ? singleLine(goal.owner_planner) : ''
  const prefix = sorted.length > 1 ? `[${(((index % sorted.length) + sorted.length) % sorted.length) + 1}/${sorted.length}] ` : ''
  const tail = `  ${bar} ${percent}% (${goal.merged}/${goal.planned})${owner ? ` · owner: ${owner}` : ''}`
  const width = limit(maxWidth, 100)
  const room = width - Array.from(prefix + tail).length
  if (room >= 8) return prefix + truncate(name, room) + tail
  return truncate(prefix + name + tail, width)
}

/** Hairline progress rail: `━` filled, `─` empty. Only a finished goal fills every cell. */
export function formatThinRail(merged: number, planned: number, width = 6): { filled: string; empty: string } {
  const { bar } = formatGoalBar(merged, planned, width)
  const filled = Array.from(bar).filter(cell => cell === '▓').length
  const cells = Array.from(bar).length
  return { filled: '━'.repeat(filled), empty: '─'.repeat(cells - filled) }
}

/** Goals still in flight: drops 100%-done goals so finished work never clutters the card. */
export function selectActiveGoals(goals?: OcxGoalSummary[] | null): OcxGoalSummary[] {
  return (Array.isArray(goals) ? goals : []).filter(isGoalSummary).filter(goal =>
    !(goal.planned > 0 && goal.merged >= goal.planned && goal.running === 0 && goal.needs_you === 0 && goal.failed === 0))
}

export type Option4GoalRow = {
  focused: boolean
  marker: '▸' | '  '
  /** Marker plus padded `project · goal_id`, ready to render as one aligned column. */
  label: string
  /** `33% (1/3)` */
  stats: string
  name: string
  filled: string
  empty: string
  percent: number
  fraction: string
  owner: string
  text: string
}

/** One page (default 3) of active goal rows; `▸` marks the focused goal and the page follows the focus. */
export function formatOption4GoalRows(
  goals: OcxGoalSummary[] | null | undefined,
  focusIndex: number,
  pageSize = 3,
  maxWidth = 86,
): Option4GoalRow[] {
  const valid = (Array.isArray(goals) ? goals : []).filter(isGoalSummary)
  if (valid.length === 0) return []
  const size = Math.max(1, limit(pageSize, 3))
  const focus = Number.isFinite(focusIndex) ? ((Math.trunc(focusIndex) % valid.length) + valid.length) % valid.length : 0
  const start = Math.floor(focus / size) * size
  const page = valid.slice(start, start + size)
  const names = page.map(goal => {
    const project = goal.project ? singleLine(goal.project) : ''
    return project ? `${project} · ${singleLine(goal.goal_id)}` : singleLine(goal.goal_id)
  })
  const width = limit(maxWidth, 86)
  const tails = page.map(goal => {
    const { percent } = formatGoalBar(goal.merged, goal.planned)
    const owner = goal.owner_planner ? singleLine(goal.owner_planner) : ''
    return { percent, fraction: `${goal.merged}/${goal.planned}`, owner }
  })
  const statsOf = (tail: { percent: number; fraction: string }) => `${tail.percent}% (${tail.fraction})`
  // Row layout: marker(2) + name + gap(2) + rail(6) + gap(2) + stats [+ ' · ' + owner]; stay within maxWidth.
  const base = 12 + Math.max(...tails.map(tail => Array.from(statsOf(tail)).length))
  const room = Math.max(1, width - base)
  const ownerReserve = Math.max(...tails.map(tail => Array.from(tail.owner).length))
  const ownerShare = ownerReserve > 0 ? 3 + Math.min(ownerReserve, 12) : 0
  const longestName = Math.max(...names.map(name => Array.from(name).length))
  const nameWidth = Math.max(1, Math.min(longestName, Math.max(8, room - ownerShare), room))
  return page.map((goal, offset) => {
    const focused = start + offset === focus
    const marker = focused ? '▸' : '  '
    const name = truncate(names[offset]!, nameWidth)
    const padded = name + ' '.repeat(Math.max(0, nameWidth - Array.from(name).length))
    const { filled, empty } = formatThinRail(goal.merged, goal.planned, 6)
    const { percent, fraction, owner: fullOwner } = tails[offset]!
    const stats = statsOf({ percent, fraction })
    const ownerRoom = width - (12 + Array.from(stats).length + nameWidth) - 3
    const owner = fullOwner && ownerRoom >= 4 ? truncate(fullOwner, ownerRoom) : ''
    const label = `${focused ? '▸ ' : marker}${padded}`
    const text = `${label}  ${filled}${empty}  ${stats}${owner ? ` · ${owner}` : ''}`
    return { focused, marker, label, stats, name, filled, empty, percent, fraction, owner, text }
  })
}

/** Detail line under the focused goal: `title · wave/branch · 2/5 merged`; no executor counts. */
export function formatOption4GoalDetail(goal: OcxGoalSummary, maxWidth = 86): string {
  const parts = [singleLine(goal.title)]
  const wave = goal.wave_branch ? singleLine(goal.wave_branch) : ''
  if (wave) parts.push(wave)
  parts.push(`${goal.merged}/${goal.planned} merged`)
  if (goal.needs_you > 0) parts.push(`${goal.needs_you} needs you`)
  if (goal.failed > 0) parts.push(`${goal.failed} failed`)
  return truncate('  ' + parts.join(' · '), limit(maxWidth, 86))
}

/** Planners waiting on the user, newest first, minus the current session's own pane and stale rows. */
export function selectPlannerWaits(
  snapshot: { planner_waits?: OcxPlannerWait[] } | null | undefined,
  options: { excludePaneId?: string | null; nowMs?: number; maxAgeHours?: number; max?: number } = {},
): OcxPlannerWait[] {
  const waits = Array.isArray(snapshot?.planner_waits) ? snapshot!.planner_waits.filter(isPlannerWait) : []
  const nowMs = typeof options.nowMs === 'number' && Number.isFinite(options.nowMs) ? options.nowMs : Date.now()
  const maxAgeMs = (options.maxAgeHours ?? 24) * 3_600_000
  const exclude = options.excludePaneId?.trim() ?? ''
  const max = limit(options.max ?? 3, 3)
  return waits
    .filter(wait => wait.pane_id !== exclude)
    .map(wait => ({ wait, epoch: parseEpochMs(wait.updated_at) }))
    .filter(entry => entry.epoch !== null && nowMs - entry.epoch <= maxAgeMs)
    .sort((a, b) => b.epoch! - a.epoch!)
    .slice(0, max)
    .map(entry => entry.wait)
}

/** `▸ planner (w2:p2) · waiting for your answer · 2m` */
export function formatPlannerWaitRow(wait: OcxPlannerWait, nowMs?: number, maxWidth = 86): string {
  const age = formatAge(wait.updated_at, nowMs)
  const text = `▸ ${singleLine(wait.planner_name)} (${singleLine(wait.pane_id)}) · ${singleLine(wait.reason)}${age ? ` · ${age}` : ''}`
  return truncate(text, limit(maxWidth, 86))
}

/** Header status: amber `▲ N planner(s) waiting` when any wait, else a quiet active-goal count. */
export function formatOption4Status(waiting: number, activeGoals: number): string {
  if (waiting > 0) return `▲ ${waiting} ${waiting === 1 ? 'planner' : 'planners'} waiting`
  if (activeGoals > 0) return `${activeGoals} active ${activeGoals === 1 ? 'goal' : 'goals'}`
  return 'all planners clear'
}

/** Brand badge text: `PITLOOP [work]`, or plain `PITLOOP` when no profile matched. */
export function formatBrandBadge(profileName?: string | null): string {
  const name = typeof profileName === 'string' ? singleLine(profileName) : ''
  return name ? `PITLOOP [${name}]` : 'PITLOOP'
}

/** Option A line 1 status: `● 3 live · ✓ 1 ready · ▲ 0 needs-you` (`● idle` when nothing runs). */
export function formatFleetStatus(live: number, ready: number, needsYou: number): string {
  return [
    live > 0 ? `● ${live} live` : '● idle',
    `✓ ${ready} ready`,
    `▲ ${needsYou} needs-you`,
  ].join(' · ')
}

export function formatMasterCalmStrip(
  liveRunning: number,
  telemetry?: OcxTelemetry | null,
  readyCount = 0,
  goals?: OcxGoalSummary[] | null,
): { statusText: string; tokenText: string | null; goalText: string | null } {
  return {
    statusText: `all clear · ${liveRunning > 0 ? `${liveRunning} live` : 'idle'}${readyCount > 0 ? ` · ${readyCount} ready` : ''}`,
    tokenText: formatTokenCompact(telemetry),
    goalText: formatGoalCompact(goals),
  }
}

export function filterGoalsForScope(snapshot: OcxStateSnapshot | null, scope: Scope): OcxGoalSummary[] {
  if (!snapshot || !Array.isArray(snapshot.goals) || scope.role === 'executor') return []
  return scope.role === 'project'
    ? snapshot.goals.filter(goal => scope.project !== null && goal.project === scope.project)
    : snapshot.goals
}

export function filterTasksForScope(snapshot: OcxStateSnapshot, scope: Scope): OcxTask[] {
  if (scope.role === 'executor') return []
  return scope.role === 'project'
    ? snapshot.tasks.filter(task => task.project === scope.project)
    : snapshot.tasks
}

export function formatCompactLine(tasks: OcxTask[], scope: Scope, maxWidth = 110): string | null {
  if (scope.role === 'executor' || tasks.length === 0) return null
  const parts = [title(scope)]
  const running = tasks.filter(task => task.state === 'running')
  if (running.length) parts.push(`${running.length} running`)
  for (const group of GROUPS.filter(group => group.state !== 'running')) {
    const matching = tasks.filter(task => task.state === group.state)
    if (!matching.length) continue
    const label = group.state === 'ready_to_merge' ? 'ready' : ALERTS[group.state]
    const ids = matching.map(task => singleLine(task.task_id)).join(', ')
    parts.push(`${matching.length} ${label}: ${ids}`)
  }
  return truncate(`${parts.join(' | ')}  (/ocx)`, limit(maxWidth, 110))
}

function formatTaskRow(task: OcxTask, scope: Scope): string {
  const details = [singleLine(task.task_id)]
  if (scope.role === 'global') details.push(singleLine(task.project))
  details.push(singleLine(task.executor ?? '') || 'unknown executor')
  const rounds = task.review_rounds ?? 0
  details.push(`${rounds} ${rounds === 1 ? 'review' : 'reviews'}`)
  if (task.herdr_pane_id) details.push(`pane ${singleLine(task.herdr_pane_id)}`)
  return truncate(details.join(' · '), 100)
}

export function formatExpandedLines(tasks: OcxTask[], scope: Scope, maxRows = 8): ExpandedLine[] {
  if (scope.role === 'executor') return []
  const budget = limit(maxRows, 8)
  if (budget === 0) return []
  const footer = (hidden: number): ExpandedLine => ({
    text: `${hidden > 0 ? `+${hidden} more · ` : ''}/ocx to collapse · ocx jump <id>`,
    tone: 'dim',
  })
  if (tasks.length === 0) {
    return budget === 1 ? [footer(0)] : [{ text: `${title(scope)} | No active tasks.`, tone: 'dim' }, footer(0)]
  }
  const bodyBudget = budget - 1
  const lines: ExpandedLine[] = []
  let shownTasks = 0
  for (const group of GROUPS) {
    const matching = tasks.filter(task => task.state === group.state)
    if (!matching.length || lines.length + 2 > bodyBudget) continue
    lines.push({ text: `${group.label} (${matching.length})`, tone: 'header' })
    for (const task of matching) {
      if (lines.length >= bodyBudget) break
      lines.push({ text: formatTaskRow(task, scope), tone: group.tone })
      shownTasks += 1
    }
  }
  lines.push(footer(tasks.length - shownTasks))
  return lines
}

export function diffToasts(
  prevStates: Record<string, string>,
  nextTasks: OcxTask[],
  seeded = Object.keys(prevStates).length > 0,
): { toasts: string[]; nextStates: Record<string, string> } {
  const nextStates: Record<string, string> = {}
  const toasts: string[] = []
  for (const task of nextTasks) {
    const key = JSON.stringify([task.project, task.task_id])
    nextStates[key] = task.state
    const previous = Object.prototype.hasOwnProperty.call(prevStates, key) ? prevStates[key] : undefined
    if (seeded && !isClosedOrIdleNoise(task) &&
        (task.state === 'needs_you' || task.state === 'failed') && previous !== task.state) {
      toasts.push(truncate(`ocx | ${singleLine(task.task_id)} ${ALERTS[task.state]}`, 96))
    }
  }
  return { toasts, nextStates }
}

/** Build a compact 6-cell proportional activity bar (e.g., ▰▰▰▱▱▱) using muted glyphs. */
export function formatMeter(liveCount: number, totalCount: number, width = 6): { filled: string; empty: string } {
  const safeWidth = Math.max(1, Math.min(12, Math.floor(width)))
  if (totalCount <= 0) return { filled: '', empty: '▱'.repeat(safeWidth) }
  const ratio = Math.max(0, Math.min(1, liveCount / totalCount))
  const lit = liveCount > 0 ? Math.max(1, Math.round(ratio * safeWidth)) : 0
  return {
    filled: '▰'.repeat(lit),
    empty: '▱'.repeat(Math.max(0, safeWidth - lit)),
  }
}

/** Human-compact relative age ("2m", "3h", "now") for task rows. */
export function formatAge(iso: string | null | undefined, nowMs?: number): string {
  const eventMs = parseEpochMs(iso)
  if (eventMs === null) return ''
  const refMs = typeof nowMs === 'number' && Number.isFinite(nowMs) ? nowMs : Date.now()
  const sec = Math.max(0, Math.floor((refMs - eventMs) / 1000))
  if (sec < 60) return 'now'
  const mins = Math.floor(sec / 60)
  if (mins < 60) return `${mins}m`
  const hrs = Math.floor(mins / 60)
  if (hrs < 48) return `${hrs}h`
  return `${Math.floor(hrs / 24)}d`
}

function isPaneClosed(task: OcxTask): boolean {
  return task.herdr_state === 'closed' || /\b(?:executor )?session (?:ended|closed)\b/i.test(task.summary ?? '')
}

export function isClosedOrIdleNoise(task: OcxTask): boolean {
  if (task.state === 'failed') return false
  const summary = (task.summary ?? '').trim()
  const sessionEnded = /\b(?:executor )?session (?:ended|closed)\b/i.test(summary)
  if (task.state === 'running') return sessionEnded
  if (task.state === 'ready_to_merge') {
    return sessionEnded || (task.herdr_state === 'closed' &&
      (!summary || /^(?:ready(?:[_ ]to[_ ]merge)?|executor turn finished)(?: \([^)]*\))?$/i.test(summary)))
  }
  if (task.state === 'needs_you' && /^executor idle$/i.test(summary)) return true
  if (!isPaneClosed(task)) return false
  if (task.state !== 'needs_you') return true
  // Review-cap escalations survive the terminal that ran the pipeline.
  if ((task.review_rounds ?? 0) >= 3) return false
  return !summary || /\b(?:executor )?session (?:ended|closed)\b/i.test(summary) ||
    /^(?:waiting for (?:permission|answer|your answer)|executor (?:idle|blocked)|blocked in herdr)$/i.test(summary)
}

export type PaneOwnerRecord = { key: string; epochMs: number }

/** Remember pane claims even after their tasks disappear from a snapshot. */
export function updatePaneOwners(
  prev: Record<string, PaneOwnerRecord> | undefined,
  tasks: OcxTask[],
): Record<string, PaneOwnerRecord> {
  const next = { ...prev }
  for (const task of tasks) {
    const pane = task.herdr_pane_id
    if (!pane || !pane.trim() || isPaneClosed(task)) continue
    const key = `${task.project}:${task.task_id}`
    const epochMs = parseEpochMs(task.last_event_at) ?? -Infinity
    const existing = next[pane]
    if (!existing || epochMs > existing.epochMs || (epochMs === existing.epochMs && key === existing.key)) {
      next[pane] = { key, epochMs }
    }
  }
  return next
}

/** Only the newest unclosed task owns a reused pane. Missing dates sort oldest. */
function livePaneOwners(tasks: OcxTask[], paneOwners?: Record<string, PaneOwnerRecord>): Map<string, OcxTask> {
  const owners = new Map<string, OcxTask>()
  for (const task of tasks) {
    const pane = task.herdr_pane_id
    if (!pane || !pane.trim() || isPaneClosed(task)) continue
    const key = `${task.project}:${task.task_id}`
    const epochMs = parseEpochMs(task.last_event_at) ?? -Infinity
    const known = paneOwners?.[pane]
    if (known && known.key !== key && epochMs <= known.epochMs) continue
    const owner = owners.get(pane)
    if (!owner || (parseEpochMs(task.last_event_at) ?? -Infinity) >
        (parseEpochMs(owner.last_event_at) ?? -Infinity)) owners.set(pane, task)
  }
  return owners
}

/** Keep decisions and failures urgent; count live workers and merge-ready tasks quietly. */
export function selectAttentionTasks(
  tasks: OcxTask[],
  nowMs?: number,
  readyWindowHours = 6,
  paneOwners?: Record<string, PaneOwnerRecord>,
): { urgent: OcxTask[]; liveRunning: number; readyCount: number } {
  const refMs = typeof nowMs === 'number' && Number.isFinite(nowMs) ? nowMs : Date.now()
  const readyCutoff = refMs - Math.max(0, readyWindowHours) * 3_600_000
  const freshCutoff = refMs - DEFAULT_FRESH_HOURS * 3_600_000
  const urgent: OcxTask[] = []
  let liveRunning = 0
  let readyCount = 0
  const owners = livePaneOwners(tasks, paneOwners)

  for (const task of tasks) {
    if (isClosedOrIdleNoise(task)) continue
    const hasLivePane = Boolean(task.herdr_pane_id && owners.get(task.herdr_pane_id) === task)
    const eventMs = parseEpochMs(task.last_event_at)
    const isFresh = hasLivePane || eventMs === null || eventMs >= freshCutoff

    if (task.state === 'running') {
      if (hasLivePane || (eventMs !== null && eventMs >= freshCutoff)) liveRunning += 1
      continue
    }
    if (task.state === 'needs_you' || task.state === 'failed') {
      if (isFresh) urgent.push(task)
      continue
    }
    if (task.state === 'ready_to_merge') {
      if (hasLivePane || (eventMs !== null && eventMs >= readyCutoff)) readyCount += 1
    }
  }
  return { urgent, liveRunning, readyCount }
}
