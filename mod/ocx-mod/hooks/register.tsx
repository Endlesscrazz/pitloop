import { atom, read, update } from 'claude-code'
import type { Hook, Register } from 'claude-code'

import type { OcxTask } from '../types/index.d.ts'
import type { OcxModViewState as OcxModState, OcxPlannerWait, PaneOwnerRecord } from './format'
import {
  detectScope,
  diffToasts,
  filterGoalsForScope,
  filterTasksForScope,
  formatAge,
  formatBrandBadge,
  formatGoalRail,
  formatGoalRows,
  formatMasterCalmStrip,
  formatOption4GoalDetail,
  formatOption4GoalRows,
  formatOption4Status,
  formatPlannerWaitRow,
  sortGoalsForRail,
  parseEpochMs,
  parseStateJson,
  selectActiveGoals,
  selectAttentionTasks,
  selectFreshTasks,
  selectPlannerWaits,
  updatePaneOwners,
  whyAttention,
} from './format'

const INITIAL: OcxModState = {
  scope: { role: 'global', project: null },
  snapshot: null,
  expanded: false,
  hidden: false,
  seeded: false,
  previousStates: {},
  dismissedKeys: {},
  paneOwners: {},
  statePath: null,
  profileName: null,
  goalIndex: 0,
  lastMtimeMs: null,
  lastSize: null,
}
const view = atom({ plugin: 'ocx-mod', key: 'view' } as const, INITIAL)

const PALETTE = {
  brandBg: '#1D3333',
  brandFg: '#7FD1CA',
  warnBg: '#362B1A',
  failBg: '#381E22',
  surfaceBg: '#1A1C22',
  rowHoverBg: '#232732',
  border: '#343946',
  divider: '#3E4452',
  ink: '#E6E9EF',
  muted: '#8B92A0',
  dim: '#5C6370',
  live: '#7FD1CA',
  ready: '#89D185',
  warn: '#E5B567',
  fail: '#E06C75',
  pane: '#A3B8EF',
} as const

const STATE_STYLE = {
  needs_you: { glyph: '▲', label: 'needs you', color: PALETTE.warn },
  failed: { glyph: '✕', label: 'failed', color: PALETTE.fail },
  ready_to_merge: { glyph: '✓', label: 'ready', color: PALETTE.ready },
  running: { glyph: '●', label: 'live', color: PALETTE.live },
} as const

type Api = Parameters<Hook<'session.start'>>[0]
let pendingRefresh: Promise<void> = Promise.resolve()

type ProfileTable = Record<string, string | string[]>
interface ProfileRegistry { defaultName: string | null; profiles: Map<string, ProfileTable> }

function stripTomlComment(line: string): string {
  let quote = ''
  for (let i = 0; i < line.length; i++) {
    const ch = line[i]!
    if (quote) {
      if (ch === '\\' && quote === '"') i += 1
      else if (ch === quote) quote = ''
    } else if (ch === '"' || ch === "'") quote = ch
    else if (ch === '#') return line.slice(0, i)
  }
  return line
}

function parseTomlString(raw: string): string | null {
  const text = raw.trim()
  if (text.length < 2) return null
  const q = text[0]
  if ((q !== '"' && q !== "'") || text[text.length - 1] !== q) return null
  const inner = text.slice(1, -1)
  return q === '"' ? inner.replace(/\\(["\\])/g, '$1') : inner
}

function parseTomlValue(raw: string): string | string[] | null {
  const text = raw.trim()
  if (text.startsWith('[')) {
    if (!text.endsWith(']')) return null
    const items: string[] = []
    for (const match of text.slice(1, -1).matchAll(/"((?:[^"\\]|\\.)*)"|'([^']*)'/g)) {
      items.push(match[1] !== undefined ? match[1].replace(/\\(["\\])/g, '$1') : (match[2] ?? ''))
    }
    return items
  }
  return parseTomlString(text)
}

/** Lightweight reader for the profiles.toml shape only: top-level keys, [profiles.<name>] tables, strings, string arrays. */
function parseProfileRegistry(text: string): ProfileRegistry {
  const profiles = new Map<string, ProfileTable>()
  let defaultName: string | null = null
  let section: string | null = null
  let table: ProfileTable | null = null
  const lines = text.split(/\r?\n/)
  for (let i = 0; i < lines.length; i++) {
    let line = stripTomlComment(lines[i]!).trim()
    if (!line) continue
    const header = line.match(/^\[\s*([^\[\]]+?)\s*\]$/)
    if (header) {
      const parts = header[1]!.split('.').map(part => part.trim().replace(/^(["'])(.*)\1$/, '$2'))
      if (parts.length === 2 && parts[0] === 'profiles' && parts[1]) {
        section = parts[1]
        table = profiles.get(section) ?? {}
        profiles.set(section, table)
      } else {
        section = null
        table = null
      }
      continue
    }
    const eq = line.indexOf('=')
    if (eq < 0) continue
    const key = line.slice(0, eq).trim()
    let value = line.slice(eq + 1).trim()
    if (value.startsWith('[')) {
      while (!value.endsWith(']') && i + 1 < lines.length) {
        i += 1
        value += ' ' + stripTomlComment(lines[i]!).trim()
      }
    }
    const parsed = parseTomlValue(value)
    if (parsed === null) continue
    if (section === null && table === null) {
      if ((key === 'default_profile' || key === 'default') && typeof parsed === 'string') defaultName = parsed.trim() || null
    } else if (table) {
      table[key] = parsed
    }
  }
  return { defaultName, profiles }
}

function expandHome(path: string, home: string): string {
  const trimmed = path.trim()
  if (trimmed === '~') return home
  return trimmed.startsWith('~/') ? `${home}/${trimmed.slice(2)}` : trimmed
}

function normalizePath(path: string): string {
  const collapsed = path.replace(/\/+/g, '/')
  return collapsed.length > 1 ? collapsed.replace(/\/+$/, '') : collapsed
}

function stringSetting(table: ProfileTable, key: string): string | null {
  const value = table[key]
  return typeof value === 'string' && value.trim() ? value : null
}

function profileRoots(table: ProfileTable): string[] {
  const roots = table.match_paths ?? table.roots
  return Array.isArray(roots) ? roots.filter(root => root.trim()) : []
}

/** Longest root prefix wins; exact match or '<root>/' boundary only; ties break on name ascending. */
function matchProfileByCwd(registry: ProfileRegistry, cwd: string, home: string): string | null {
  const target = normalizePath(cwd)
  let best: { depth: number, name: string } | null = null
  for (const name of [...registry.profiles.keys()].sort()) {
    for (const rawRoot of profileRoots(registry.profiles.get(name)!)) {
      const root = normalizePath(expandHome(rawRoot, home))
      const inside = root === '/' || target === root || target.startsWith(`${root}/`)
      if (!inside) continue
      const depth = root.split('/').filter(Boolean).length
      if (!best || depth > best.depth) best = { depth, name }
    }
  }
  return best ? best.name : null
}

interface ResolvedState { statePath: string; profileName: string | null }

async function resolveProfileStatePath($: Api, home: string): Promise<ResolvedState | null> {
  const configured = (await $.env.get('PITLOOP_PROFILES_PATH'))?.trim()
  const registryPath = configured ? expandHome(configured, home) : `${home}/.config/pitloop/profiles.toml`
  let registry: ProfileRegistry
  try {
    const raw = await $.fs.read(registryPath)
    if (typeof raw !== 'string') return null
    registry = parseProfileRegistry(raw)
  } catch {
    return null
  }
  if (registry.profiles.size === 0) return null

  let name: string | null = null
  const requested = (await $.env.get('PITLOOP_PROFILE'))?.trim()
  if (requested && registry.profiles.has(requested)) name = requested
  if (!name) {
    try {
      name = matchProfileByCwd(registry, await $.session.cwd(), home)
    } catch {
      name = null
    }
  }
  if (!name && registry.defaultName && registry.profiles.has(registry.defaultName)) name = registry.defaultName
  if (!name) return null

  const table = registry.profiles.get(name)!
  const statePath = stringSetting(table, 'state_path')
  if (statePath) return { statePath: expandHome(statePath, home), profileName: name }
  const dataDir = stringSetting(table, 'data_dir')
  if (dataDir) return { statePath: `${normalizePath(expandHome(dataDir, home))}/state.json`, profileName: name }
  return { statePath: `${home}/.local/share/pitloop/profiles/${name}/state.json`, profileName: name }
}

/** Resolve where state.json lives and which profile (work, personal, ...) owns it; profileName is null for legacy paths. */
async function resolveStatePath($: Api): Promise<{ statePath: string | null; profileName: string | null }> {
  const override = await $.env.get('OCX_STATE_PATH')
  if (override && override.trim()) return { statePath: override.trim(), profileName: null }
  const home = await $.env.get('HOME')
  if (!home || !home.trim()) return { statePath: null, profileName: null }
  const root = home.trim().replace(/\/+$/, '')
  return (await resolveProfileStatePath($, root)) ?? { statePath: `${root}/.local/share/ocx/state.json`, profileName: null }
}

async function resolveOcxBin($: Api): Promise<string> {
  const home = await $.env.get('HOME')
  if (home && home.trim()) {
    return `${home.trim().replace(/\/+$/, '')}/.local/bin/ocx2`
  }
  return 'ocx2'
}

async function resolveScope($: Api): Promise<OcxModState['scope']> {
  const ocxRole = (await $.env.get('OCX_ROLE'))?.trim().toLowerCase()
  if (ocxRole === 'master') return { role: 'global', project: null }
  if (ocxRole === 'executor') return { role: 'executor', project: null }
  const cwd = await $.session.cwd()
  if (ocxRole === 'planner' || ocxRole === 'project') {
    return { role: 'project', project: detectScope(cwd).project }
  }
  return detectScope(cwd)
}

function isPlannerRole(role: OcxModState['scope']['role']): boolean {
  return role === 'global' || role === 'project'
}

async function toastPlanner($: Api, message: string): Promise<void> {
  if (isPlannerRole((await read($, view)).scope.role)) await $.ui.toast(message)
}

function filterDismissed(tasks: OcxTask[], dismissed?: Record<string, string>): OcxTask[] {
  if (!dismissed) return tasks
  return tasks.filter(task => {
    const key = `${task.project}:${task.task_id}`
    const stamp = task.last_event_at || task.state
    return dismissed[key] !== stamp
  })
}

function filterDismissedWaits(waits: OcxPlannerWait[], dismissed?: Record<string, string>): OcxPlannerWait[] {
  if (!dismissed) return waits
  return waits.filter(wait => dismissed[wait.pane_id] !== (wait.updated_at || wait.reason))
}

async function dismissPlannerWait($: Api, wait: OcxPlannerWait): Promise<string> {
  const stamp = wait.updated_at || wait.reason
  await update($, view, latest => ({
    ...latest,
    dismissedWaits: { ...latest.dismissedWaits, [wait.pane_id]: stamp },
  }))
  await $.ui.invalidate('ui.render')
  return `Dismissed wait for ${wait.planner_name} (${wait.pane_id}).`
}

async function dismissAllPlannerWaits($: Api, waits: OcxPlannerWait[]): Promise<string> {
  const additions: Record<string, string> = {}
  for (const wait of waits) {
    additions[wait.pane_id] = wait.updated_at || wait.reason
  }
  await update($, view, latest => ({
    ...latest,
    dismissedWaits: { ...latest.dismissedWaits, ...additions },
  }))
  await $.ui.invalidate('ui.render')
  return `Cleared ${waits.length} planner wait${waits.length === 1 ? '' : 's'}.`
}

function commandTasks(current: OcxModState): OcxTask[] {
  if (!current.snapshot) return []
  return current.scope.role === 'executor'
    ? current.snapshot.tasks
    : filterTasksForScope(current.snapshot, current.scope)
}

function rememberDismissedPanes(
  prev: Record<string, PaneOwnerRecord> | undefined,
  tasks: OcxTask[],
): Record<string, PaneOwnerRecord> {
  const next = { ...prev }
  for (const task of tasks) {
    const pane = task.herdr_pane_id
    if (!pane || !pane.trim()) continue
    const key = `${task.project}:${task.task_id}`
    const epochMs = parseEpochMs(task.last_event_at) ?? Date.now()
    const existing = next[pane]
    if (!existing || epochMs > existing.epochMs || (epochMs === existing.epochMs && key === existing.key)) {
      next[pane] = { key, epochMs }
    }
  }
  return next
}

/** Read state.json through the Mods API. Self-heals statePath/scope across /reload-plugins. Zero LLM tokens. */
async function loadSnapshot($: Api, force = false, allowNonMaster = false): Promise<void> {
  try {
    let current = await read($, view)
    let scope = current.scope
    let statePath = current.statePath

    if (!isPlannerRole(scope.role) && !allowNonMaster) return

    if (!statePath) {
      scope = await resolveScope($)
      const resolved = await resolveStatePath($)
      statePath = resolved.statePath
      await update($, view, latest => ({ ...latest, scope, statePath, profileName: resolved.profileName }))
      if (!isPlannerRole(scope.role)) {
        await $.ui.invalidate('ui.render')
      }
      current = await read($, view)
    }

    if ((!isPlannerRole(scope.role) && !allowNonMaster) || !statePath) return

    const metadata = await $.fs.stat(statePath)
    if (!force && current.snapshot !== null &&
        metadata.mtimeMs === current.lastMtimeMs && metadata.size === current.lastSize) return

    const raw = await $.fs.read(statePath)
    const snapshot = typeof raw === 'string' ? parseStateJson(raw) : null
    if (!snapshot) return

    const nextPaneOwners = updatePaneOwners(current.paneOwners, snapshot.tasks)
    const scoped = filterTasksForScope(snapshot, scope)
    const { urgent: candidates } = selectAttentionTasks(scoped, undefined, 6, nextPaneOwners)
    const urgent = filterDismissed(candidates, current.dismissedKeys)
    const { toasts, nextStates } = diffToasts(current.previousStates, urgent, current.seeded)

    await update($, view, latest => ({
      ...latest,
      scope,
      statePath,
      snapshot,
      lastMtimeMs: metadata.mtimeMs,
      lastSize: metadata.size,
      seeded: true,
      previousStates: nextStates,
      paneOwners: nextPaneOwners,
    }))
    if (isPlannerRole(scope.role)) {
      await $.ui.invalidate('ui.render')
      for (const message of toasts) await toastPlanner($, message)
    }
  } catch {
    // Missing or replacing file must never interrupt the prompt.
  }
}

function refresh($: Api, force = false, allowNonMaster = false): Promise<void> {
  pendingRefresh = pendingRefresh.then(() => loadSnapshot($, force, allowNonMaster)).catch(() => {})
  return pendingRefresh
}

async function openCard($: Api): Promise<boolean> {
  await update($, view, current => ({ ...current, hidden: false, expanded: !current.expanded }))
  await $.ui.invalidate('ui.render')
  const updated = await read($, view)
  return updated.expanded
}

/** Advance the goal rail to the next goal, wrapping modulo the goal count. */
async function cycleGoal($: Api, count: number): Promise<void> {
  if (count > 1) {
    await update($, view, latest => ({
      ...latest,
      goalIndex: ((Math.trunc(latest.goalIndex ?? 0) % count) + count + 1) % count,
    }))
  }
  await $.ui.invalidate('ui.render')
}

async function jumpToTask($: Api, task: OcxTask): Promise<string> {
  if (!task.herdr_pane_id) {
    const msg = `${task.task_id}: no live Herdr pane (use /ocx clear ${task.task_id} to dismiss)`
    await toastPlanner($, msg)
    return msg
  }
  try {
    const ocxBin = await resolveOcxBin($)
    const viaOcx = await $.process.run([ocxBin, 'jump', task.task_id, '--project', task.project], { timeoutMs: 2500 })
    if (viaOcx.exitCode === 0) return `Focused ${task.task_id} (${task.herdr_pane_id}).`
  } catch {
    // Fall back to direct herdr calls below.
  }
  try {
    const first = await $.process.run(['herdr', 'agent', 'focus', task.herdr_pane_id], { timeoutMs: 1500 })
    if (first.exitCode === 0) return `Focused ${task.task_id} (${task.herdr_pane_id}).`
    const second = await $.process.run(['herdr', 'pane', 'focus', task.herdr_pane_id], { timeoutMs: 1500 })
    if (second.exitCode === 0) return `Focused ${task.task_id} (${task.herdr_pane_id}).`
  } catch {
    // Fall through to toast hint.
  }
  const fallback = `Could not focus ${task.herdr_pane_id}. Run: ocx2 jump ${task.task_id} or /ocx clear ${task.task_id}`
  await toastPlanner($, fallback)
  return fallback
}

/** Focus a waiting planner's pane through herdr; toasts a hint when neither herdr verb works. */
async function focusPlannerPane($: Api, wait: OcxPlannerWait): Promise<string> {
  // A non-empty session targets that herdr session explicitly so cross-session jumps work.
  const session = wait.session?.trim() ?? ''
  const sessionArgs = session ? ['--session', session] : []
  for (const verb of ['agent', 'pane']) {
    try {
      const res = await $.process.run(['herdr', ...sessionArgs, verb, 'focus', wait.pane_id], { timeoutMs: 1500 })
      if (res.exitCode === 0) return `Focused ${wait.planner_name} (${wait.pane_id}).`
    } catch {
      // Try the next herdr verb.
    }
  }
  const fallback = `Could not focus ${wait.pane_id}. Run: herdr ${[...sessionArgs, 'pane', 'focus', wait.pane_id].join(' ')}`
  await toastPlanner($, fallback)
  return fallback
}

async function dismissTask($: Api, task: OcxTask): Promise<string> {
  const key = `${task.project}:${task.task_id}`
  const stamp = task.last_event_at || task.state
  await update($, view, latest => ({
    ...latest,
    dismissedKeys: { ...(latest.dismissedKeys || {}), [key]: stamp },
    paneOwners: rememberDismissedPanes(latest.paneOwners, [task]),
  }))
  await $.ui.invalidate('ui.render')
  try {
    const ocxBin = await resolveOcxBin($)
    await $.process.run([ocxBin, 'dismiss', task.task_id, '--project', task.project], { timeoutMs: 2500 })
  } catch {
    // Local dismissedKeys already hides the item cleanly.
  }
  await refresh($, true, true)
  const msg = `Cleared ${task.task_id}.`
  await toastPlanner($, msg)
  return msg
}

async function dismissAll($: Api, tasks: OcxTask[], projectFilter: string | null): Promise<string> {
  const additions: Record<string, string> = {}
  for (const task of tasks) {
    additions[`${task.project}:${task.task_id}`] = task.last_event_at || task.state
  }
  await update($, view, latest => ({
    ...latest,
    dismissedKeys: { ...(latest.dismissedKeys || {}), ...additions },
    paneOwners: rememberDismissedPanes(latest.paneOwners, tasks),
  }))
  await $.ui.invalidate('ui.render')
  try {
    const ocxBin = await resolveOcxBin($)
    const args = [ocxBin, 'dismiss', '--all']
    if (projectFilter) args.push('--project', projectFilter)
    await $.process.run(args, { timeoutMs: 2500 })
  } catch {
    // Local dismissedKeys already hides the items cleanly.
  }
  await refresh($, true, true)
  const msg = tasks.length === 1 ? `Cleared ${tasks[0]?.task_id}.` : `Cleared ${tasks.length} items.`
  await toastPlanner($, msg)
  return msg
}

async function tellTask($: Api, task: OcxTask, message: string): Promise<string> {
  if (!task.herdr_pane_id) {
    return `${task.task_id} has no live Herdr pane to receive messages.`
  }
  try {
    const ocxBin = await resolveOcxBin($)
    const res = await $.process.run(
      [ocxBin, 'tell', task.task_id, '--project', task.project, message],
      { timeoutMs: 5000 },
    )
    if (res.exitCode === 0) {
      await toastPlanner($, `Sent to ${task.task_id}.`)
      return `Sent to ${task.task_id} (${task.herdr_pane_id}).`
    }
  } catch {
    // Fall back to direct herdr prompt below.
  }
  try {
    const fallback = await $.process.run(['herdr', 'agent', 'prompt', task.herdr_pane_id, message], { timeoutMs: 5000 })
    if (fallback.exitCode === 0) {
      await toastPlanner($, `Sent to ${task.task_id}.`)
      return `Sent to ${task.task_id} (${task.herdr_pane_id}).`
    }
  } catch {
    // Fall through.
  }
  return `Could not deliver message to ${task.task_id}. Run: ocx2 tell ${task.task_id} "${message}"`
}

export const register: Register = on => {
  on('session.start', async ($, event, next) => {
    try {
      const scope = await resolveScope($)
      const allowProjectStrip = ((await $.env.get('OCX_MOD_PROJECT_STRIP')) ?? '').trim() === '1'
      if (!isPlannerRole(scope.role) || (scope.role === 'project' && !allowProjectStrip)) {
        await update($, view, latest => ({
          ...latest, scope, hidden: scope.role === 'project' ? true : latest.hidden,
        }))
        return next(event)
      }
      const resolved = await resolveStatePath($)
      await update($, view, latest => ({
        ...latest, scope, statePath: resolved.statePath, profileName: resolved.profileName,
      }))
      await refresh($)
      $.clock.every(5_000, () => refresh($))
    } catch {
      // Optional UI must never block startup.
    }
    return next(event)
  })

  on('command.run', { command: 'ocx' }, async ($, event) => {
    const rawArgs = event.args.trim()
    const tokens = rawArgs.split(/\s+/).filter(Boolean)
    const sub = tokens[0]?.toLowerCase()
    if (sub === 'sync' || sub === 'refresh') {
      await refresh($, true, true)
      return { text: 'OCX state synced.', isTextDisplayOnly: true }
    }

    if (sub === 'jump' && tokens[1]) {
      await refresh($, false, true)
      const query = tokens[1]
      const current = await read($, view)
      const tasks = filterDismissed(commandTasks(current), current.dismissedKeys)
      const match = tasks.find(task => task.task_id === query) || tasks.find(task => task.task_id.includes(query))
      if (!match) return { text: `No active OCX task matching "${query}".`, isTextDisplayOnly: true }
      return { text: await jumpToTask($, match), isTextDisplayOnly: true }
    }

    if (sub && ['clear', 'dismiss'].includes(sub)) {
      await refresh($, false, true)
      const current = await read($, view)
      const scoped = commandTasks(current)
      const { urgent: candidates } = selectAttentionTasks(scoped, undefined, 6, current.paneOwners)
      const urgent = filterDismissed(candidates, current.dismissedKeys)
      const targetQuery = tokens[1]
      const ownPane = ((await $.env.get('HERDR_PANE_ID')) ?? '').trim()
      const waiting = filterDismissedWaits(
        selectPlannerWaits(current.snapshot, { excludePaneId: ownPane, nowMs: Date.now(), max: 1000 }),
        current.dismissedWaits,
      )
      if (!targetQuery || targetQuery.toLowerCase() === 'all') {
        if (urgent.length === 0 && waiting.length === 0) return { text: 'Nothing to clear.', isTextDisplayOnly: true }
        const parts: string[] = []
        if (waiting.length > 0) parts.push(await dismissAllPlannerWaits($, waiting))
        if (urgent.length > 0) {
          parts.push(await dismissAll($, urgent, current.scope.role === 'project' ? current.scope.project : null))
        }
        return { text: parts.join(' '), isTextDisplayOnly: true }
      }
      const waitMatch = waiting.find(w => w.pane_id === targetQuery || w.planner_name.toLowerCase().includes(targetQuery.toLowerCase()))
      if (waitMatch) {
        return { text: await dismissPlannerWait($, waitMatch), isTextDisplayOnly: true }
      }
      const match = urgent.find(task => task.task_id === targetQuery)
        || urgent.find(task => task.task_id.includes(targetQuery))
        || filterDismissed(scoped, current.dismissedKeys).find(task => task.task_id === targetQuery)
      if (!match) return { text: `No OCX task matching "${targetQuery}".`, isTextDisplayOnly: true }
      return { text: await dismissTask($, match), isTextDisplayOnly: true }
    }

    if (sub && ['say', 'tell', 'reply'].includes(sub)) {
      const targetQuery = tokens[1]
      const msgMatch = rawArgs.match(/^\S+\s+\S+\s+([\s\S]+)$/)
      const message = msgMatch?.[1]?.trim() ?? ''
      if (!targetQuery || !message) {
        return { text: 'Usage: /ocx say <task-id> <message>', isTextDisplayOnly: true }
      }
      await refresh($, false, true)
      const current = await read($, view)
      const tasks = filterDismissed(commandTasks(current), current.dismissedKeys)
      const match = tasks.find(task => task.task_id === targetQuery) || tasks.find(task => task.task_id.includes(targetQuery))
      if (!match) return { text: `No active OCX task matching "${targetQuery}".`, isTextDisplayOnly: true }
      return { text: await tellTask($, match, message), isTextDisplayOnly: true }
    }

    if (sub === 'goal' || sub === 'goals') {
      const action = tokens[1]?.toLowerCase()
      if (action && action !== 'next') {
        return { text: 'Usage: /ocx goal [next]', isTextDisplayOnly: true }
      }
      await refresh($, false, true)
      const current = await read($, view)
      const goals = sortGoalsForRail(filterGoalsForScope(current.snapshot, current.scope))
      if (goals.length === 0) return { text: 'No goals in scope.', isTextDisplayOnly: true }
      await cycleGoal($, goals.length)
      const next = await read($, view)
      return { text: formatGoalRail(goals, next.goalIndex) ?? 'No goals in scope.', isTextDisplayOnly: true }
    }

    if ((!sub || ['open', 'card', 'details', 'expand', 'hide', 'toggle', 'show'].includes(sub)) &&
        !isPlannerRole((await read($, view)).scope.role)) {
      return { text: 'The OCX strip is unavailable in executor sessions. Use /ocx say, clear, jump, or sync here.', isTextDisplayOnly: true }
    }

    if (sub && ['open', 'card', 'details', 'expand'].includes(sub)) {
      await refresh($)
      const expanded = await openCard($)
      return {
        text: expanded ? 'OCX fleet card opened.' : 'OCX card collapsed to strip.',
        isTextDisplayOnly: true,
      }
    }

    if (!sub || ['hide', 'toggle', 'show'].includes(sub)) {
      const current = await read($, view)
      const show = current.hidden || sub === 'show'
      await update($, view, latest => ({
        ...latest,
        hidden: !show,
        expanded: show ? latest.expanded : false,
        projectOptIn: current.scope.role === 'project' ? show : latest.projectOptIn,
      }))
      if (show) await refresh($, false, true)
      await $.ui.invalidate('ui.render')
      return {
        text: show ? 'OCX strip shown.' : 'OCX strip hidden. Run /ocx to show again.',
        isTextDisplayOnly: true,
      }
    }

    return {
      text: 'Use /ocx, /ocx open, /ocx goal next, /ocx clear [id], /ocx say <id> <msg>, /ocx jump <id>, or /ocx sync.',
      isTextDisplayOnly: true,
    }
  })

  on('ui.render', { component: 'AbovePrompt' }, async ($, event, next) => {
    if (event.props?.hasSurvey) return next(event)
    const current = await read($, view)
    const allowProjectStrip =
      current.projectOptIn === true || ((await $.env.get('OCX_MOD_PROJECT_STRIP')) ?? '').trim() === '1'
    if (
      !isPlannerRole(current.scope.role) ||
      current.hidden ||
      (current.scope.role === 'project' && !allowProjectStrip)
    ) {
      return next(event)
    }

    if (!current.statePath) {
      void refresh($)
    }

    // Option 4 compact framed card (Master Planner): planner waits plus active goals only.
    if (current.scope.role === 'global') {
      const { Box, Text, Button } = $.ui.resolve(event)
      const columns = event.props?.bodyColumns ?? event.viewport?.columns ?? 100
      const ownPane = ((await $.env.get('HERDR_PANE_ID')) ?? '').trim()
      const nowMs = Date.now()
      // Count every waiting planner for the header; only the first three get jump buttons.
      const waitingAll = filterDismissedWaits(
        selectPlannerWaits(current.snapshot, { excludePaneId: ownPane, nowMs, max: 1000 }),
        current.dismissedWaits,
      )
      const waiting = waitingAll.slice(0, 3)
      const moreWaiting = waitingAll.length - waiting.length
      const goals = selectActiveGoals(sortGoalsForRail(filterGoalsForScope(current.snapshot, current.scope)))
      const profileLabel = current.profileName ? `· ${current.profileName}` : null

      if (waitingAll.length === 0 && goals.length === 0) {
        // Same hairline frame as the busy card so the layout stays steady when alerts come and go.
        return (
          <Box flexDirection="row" borderStyle="round" borderColor={PALETTE.border} paddingX={1} gap={1}>
            <Text color={PALETTE.ink} weight="bold">PITLOOP</Text>
            {profileLabel && <Text color={PALETTE.muted}>{profileLabel}</Text>}
            <Text color={PALETTE.muted}>all clear · no active goals</Text>
          </Box>
        )
      }

      const width = Math.min(100, Math.max(40, columns - 6))
      const focus = goals.length > 0
        ? ((Math.trunc(current.goalIndex ?? 0) % goals.length) + goals.length) % goals.length
        : 0
      const rows = formatOption4GoalRows(goals, focus, 3, width)
      const focusedGoal = goals[focus]
      const status = formatOption4Status(waitingAll.length, goals.length)

      return (
        <Box
          flexDirection="column"
          borderStyle="round"
          borderColor={waitingAll.length > 0 ? PALETTE.warn : PALETTE.border}
          paddingX={1}
          gap={0}
        >
          <Box flexDirection="row" justifyContent="space-between" alignItems="center" gap={1}>
            <Box flexDirection="row" alignItems="center" gap={1} flexShrink={1}>
              <Text color={PALETTE.ink} weight="bold">PITLOOP</Text>
              {profileLabel && <Text color={PALETTE.muted}>{profileLabel}</Text>}
              <Text color={waitingAll.length > 0 ? PALETTE.warn : PALETTE.muted} weight={waitingAll.length > 0 ? 'medium' : undefined}>
                {status}
              </Text>
            </Box>
            <Box flexDirection="row" alignItems="center" gap={2} flexShrink={0}>
              {waitingAll.length > 0 && (
                <Button key="ocx-clear-waits" plain dimColor hotkey="x" label="Clear waits" onPress={() => dismissAllPlannerWaits($, waitingAll)}>
                  <Text color={PALETTE.muted}>clear</Text>
                </Button>
              )}
              {goals.length > 1 && (
                <Button key="ocx-goal-next" plain dimColor hotkey="g" label="Next goal" onPress={() => cycleGoal($, goals.length)}>
                  <Text color={PALETTE.muted}>next</Text>
                </Button>
              )}
              {goals.length > 0 && (
                <Button key="ocx-open" plain dimColor hotkey="o" label="Open OCX" onPress={() => openCard($)}>
                  <Text color={PALETTE.muted}>{current.expanded ? 'collapse' : 'details'}</Text>
                </Button>
              )}
            </Box>
          </Box>
          {waiting.map((wait, idx) => (
            <Box key={`planner-wait-${wait.pane_id}`} flexDirection="row" justifyContent="space-between" alignItems="center" gap={1}>
              <Button
                plain
                hotkey={String(idx + 1)}
                label={`Focus ${wait.planner_name}`}
                onPress={() => focusPlannerPane($, wait)}
              >
                <Text color={PALETTE.warn} wrap="truncate-end" maxLines={1}>
                  {formatPlannerWaitRow(wait, nowMs, Math.max(24, width - 6))}
                </Text>
              </Button>
              <Button
                plain
                dimColor
                label={`Dismiss ${wait.planner_name}`}
                onPress={() => dismissPlannerWait($, wait)}
              >
                <Text color={PALETTE.muted}>×</Text>
              </Button>
            </Box>
          ))}
          {moreWaiting > 0 && <Text color={PALETTE.muted}>{`+${moreWaiting} more waiting`}</Text>}
          {rows.map((row, idx) => (
            <Box key={`goal-row-${idx}`} flexDirection="column" gap={0}>
              <Box flexDirection="row" gap={0}>
                <Text color={row.focused ? PALETTE.ink : PALETTE.muted} weight={row.focused ? 'medium' : undefined} wrap="truncate-end" maxLines={1}>
                  {row.label}
                </Text>
                <Text color={PALETTE.dim}>{'  '}</Text>
                {row.filled && <Text color={PALETTE.live}>{row.filled}</Text>}
                {row.empty && <Text color={PALETTE.dim}>{row.empty}</Text>}
                <Text color={PALETTE.dim}>{'  '}</Text>
                <Text color={PALETTE.ink}>{row.stats}</Text>
                {row.owner && <Text color={PALETTE.muted} wrap="truncate-end" maxLines={1}>{` · ${row.owner}`}</Text>}
              </Box>
              {row.focused && current.expanded && focusedGoal && (
                <Text color={PALETTE.muted} wrap="truncate-end" maxLines={1}>
                  {formatOption4GoalDetail(focusedGoal, width)}
                </Text>
              )}
            </Box>
          ))}
        </Box>
      )
    }

    const scoped = current.snapshot
      ? filterTasksForScope(current.snapshot, current.scope)
      : []
    const scopedGoals = filterGoalsForScope(current.snapshot, current.scope)
    const { urgent: candidates, liveRunning, readyCount } = selectAttentionTasks(scoped, undefined, 6, current.paneOwners)
    const urgent = filterDismissed(candidates, current.dismissedKeys)

    if (current.scope.role === 'project' && !current.expanded && urgent.length === 0) {
      return next(event)
    }

    const { Box, Text, Button } = $.ui.resolve(event)
    const columns = event.props?.bodyColumns ?? event.viewport?.columns ?? 100
    const { tokenText } = formatMasterCalmStrip(
      liveRunning,
      current.snapshot?.telemetry,
      readyCount,
      scopedGoals,
    )
    // Option A mission strip: line 1 = fleet status, line 2 = one goal with progress. No token or usage text here.
    const brandBadge = formatBrandBadge(current.profileName)
    const goalRail = formatGoalRail(scopedGoals, current.goalIndex ?? 0, Math.min(100, Math.max(30, columns - 4)))
    const goalButton = scopedGoals.length > 1 ? (
      <Button
        key="ocx-goal-next"
        plain
        dimColor
        hotkey="g"
        label="Next goal"
        onPress={() => cycleGoal($, scopedGoals.length)}
      >
        <Text color={PALETTE.muted}>goal</Text>
      </Button>
    ) : null

    const needsCount = urgent.filter(task => task.state === 'needs_you').length
    const failCount = urgent.filter(task => task.state === 'failed').length
    const top = urgent[0] ?? null

    // Project Planner auto-appear attention banner: high-contrast, auto-clears when calm.
    if (current.scope.role === 'project' && !current.expanded && top) {
      const pillBg = failCount > 0 ? PALETTE.failBg : PALETTE.warnBg
      const pillFg = failCount > 0 ? PALETTE.fail : PALETTE.warn
      const visibleUrgent = urgent.slice(0, 3)
      const extraCount = urgent.length - visibleUrgent.length
      return (
        <Box
          flexDirection="column"
          borderStyle="round"
          borderColor={pillFg}
          backgroundColor={PALETTE.surfaceBg}
          paddingX={1}
          gap={0}
        >
          <Box flexDirection="row" justifyContent="space-between" alignItems="center" gap={1}>
            <Box flexDirection="row" alignItems="center" gap={1} flexShrink={1}>
              <Text backgroundColor={pillBg} color={pillFg} weight="semibold">
                {` ${urgent.length} ACTION `}
              </Text>
              {current.scope.project && (
                <Text color={PALETTE.brandFg} weight="semibold" wrap="truncate-end" maxLines={1}>
                  {current.scope.project}
                </Text>
              )}
              {needsCount > 0 && <Text color={PALETTE.warn} weight="medium">{`▲ ${needsCount}`}</Text>}
              {failCount > 0 && <Text color={PALETTE.fail} weight="medium">{`✕ ${failCount}`}</Text>}
            </Box>
            <Box flexDirection="row" alignItems="center" gap={2} flexShrink={0}>
              {extraCount > 0 && <Text color={PALETTE.muted}>{`+${extraCount} more`}</Text>}
              {goalButton}
              <Button key="ocx-expand" plain dimColor hotkey="o" label="Open OCX" onPress={() => openCard($)}>
                <Text color={PALETTE.muted}>card</Text>
              </Button>
            </Box>
          </Box>
          {goalRail && (
            <Text color={PALETTE.brandFg} wrap="truncate-end" maxLines={1}>{goalRail}</Text>
          )}
          {visibleUrgent.map((task, idx) => {
            const style = STATE_STYLE[task.state]
            const reason = whyAttention(task)
            const key = `${task.project}:${task.task_id}`
            const hotkey = idx < 3 ? String(idx + 1) : undefined
            return (
              <Box
                key={`banner-${key}`}
                flexDirection="row"
                justifyContent="space-between"
                alignItems="center"
                gap={1}
                hover={{ backgroundColor: PALETTE.rowHoverBg }}
              >
                <Box flexDirection="row" alignItems="center" gap={1} flexShrink={1}>
                  <Text color={style.color} weight="bold">{style.glyph}</Text>
                  <Text color={PALETTE.ink} weight="medium" wrap="truncate-end" maxLines={1}>
                    {task.task_id}
                  </Text>
                  <Text color={style.color} wrap="truncate-end" maxLines={1}>
                    {reason}
                  </Text>
                  {task.herdr_pane_id && (
                    <Text color={PALETTE.pane} wrap="truncate-end" maxLines={1}>
                      {task.herdr_pane_id}
                    </Text>
                  )}
                </Box>
                <Box flexDirection="row" alignItems="center" gap={1} flexShrink={0}>
                  {task.herdr_pane_id && (
                    <Button
                      key={`jump-${key}`}
                      plain
                      hotkey={hotkey}
                      label={`Jump ${task.herdr_pane_id}`}
                      onPress={() => jumpToTask($, task)}
                    >
                      <Text color={PALETTE.pane}>↗ Jump</Text>
                    </Button>
                  )}
                  <Button
                    key={`dismiss-${key}`}
                    plain
                    dimColor
                    hotkey={task.herdr_pane_id ? undefined : hotkey}
                    label={`Dismiss ${task.task_id}`}
                    onPress={() => dismissTask($, task)}
                  >
                    <Text color={PALETTE.muted}>✕ Dismiss</Text>
                  </Button>
                </Box>
              </Box>
            )
          })}
        </Box>
      )
    }

    // Collapsed attention strip (Option A): top urgent task on line 1, active goal rail on line 2.
    if (!current.expanded && top) {
      const topStyle = STATE_STYLE[top.state]
      const pillBg = failCount > 0 ? PALETTE.failBg : needsCount > 0 ? PALETTE.warnBg : PALETTE.brandBg
      const pillFg = failCount > 0 ? PALETTE.fail : needsCount > 0 ? PALETTE.warn : PALETTE.ready
      const reason = whyAttention(top)
      const showReason = columns >= 78

      return (
        <Box flexDirection="column" paddingX={1} gap={0}>
          <Box flexDirection="row" justifyContent="space-between" alignItems="center" gap={1}>
            <Box flexDirection="row" alignItems="center" gap={1} flexShrink={1}>
              {showReason && (
                <Text color={PALETTE.brandFg} weight="semibold" wrap="truncate-end" maxLines={1}>{brandBadge}</Text>
              )}
              <Text backgroundColor={pillBg} color={pillFg} weight="semibold">
                {` ${urgent.length} ACTION `}
              </Text>
              {needsCount > 0 && <Text color={PALETTE.warn} weight="medium">{`▲ ${needsCount}`}</Text>}
              {failCount > 0 && <Text color={PALETTE.fail} weight="medium">{`✕ ${failCount}`}</Text>}
              <Text color={PALETTE.divider}>│</Text>
              <Text color={topStyle.color} weight="bold" wrap="truncate-end" maxLines={1}>
                {top.task_id}
              </Text>
              {showReason && (
                <Text color={topStyle.color} wrap="truncate-end" maxLines={1}>
                  {reason}
                </Text>
              )}
            </Box>
            <Box flexDirection="row" alignItems="center" gap={2} flexShrink={0}>
              {top.herdr_pane_id ? (
                <Button key="ocx-top-jump" plain hotkey="1" label={`Jump ${top.herdr_pane_id}`} onPress={() => jumpToTask($, top)}>
                  <Text color={PALETTE.pane}>{`↗ ${top.herdr_pane_id}`}</Text>
                </Button>
              ) : (
                <Button key="ocx-top-clear" plain dimColor hotkey="c" label={`Clear ${top.task_id}`} onPress={() => dismissTask($, top)}>
                  <Text color={PALETTE.muted}>clear</Text>
                </Button>
              )}
              {goalButton}
              <Button key="ocx-expand" plain dimColor hotkey="o" label="Open OCX" onPress={() => openCard($)}>
                <Text color={PALETTE.muted}>card</Text>
              </Button>
            </Box>
          </Box>
          {goalRail && (
            <Text color={PALETTE.brandFg} wrap="truncate-end" maxLines={1}>{goalRail}</Text>
          )}
        </Box>
      )
    }

    // ── EXPANDED: Goals summary + actionable items (+ tiny count of background live workers) ──
    const maxRows = Math.min(5, Math.max(2, (event.props?.maxRows ?? 12) - 4))
    const visible = urgent.slice(0, maxRows)
    const hiddenCount = urgent.length - visible.length
    const { staleCount } = selectFreshTasks(scoped, undefined, 24, current.paneOwners)
    const goalRows = formatGoalRows(scopedGoals, 4)
    const projectFilter = current.scope.role === 'project' ? current.scope.project : null
    const dividerLine = '─'.repeat(Math.max(24, Math.min(120, columns - 6)))

    return (
      <Box
        flexDirection="column"
        borderStyle="round"
        borderColor={PALETTE.border}
        backgroundColor={PALETTE.surfaceBg}
        paddingX={1}
        gap={0}
      >
        <Box flexDirection="row" justifyContent="space-between" alignItems="center" gap={1}>
          <Box flexDirection="row" alignItems="center" gap={1}>
            <Text backgroundColor={PALETTE.brandBg} color={PALETTE.brandFg} weight="semibold">
              {projectFilter ? ` OCX · ${projectFilter} ` : ' OCX '}
            </Text>
            <Text color={PALETTE.ink} weight="medium">
              {urgent.length > 0 ? `${urgent.length} needs attention` : 'all clear'}
            </Text>
            {liveRunning > 0 && (
              <Text color={PALETTE.muted}>{`· ${liveRunning} running quietly`}</Text>
            )}
          </Box>
          <Box flexDirection="row" alignItems="center" gap={2}>
            {urgent.length > 0 && (
              <Button key="ocx-clear-all" plain dimColor hotkey="c" label="Clear all" onPress={() => dismissAll($, urgent, projectFilter)}>
                <Text color={PALETTE.muted}>✓ clear</Text>
              </Button>
            )}
            <Button key="ocx-refresh" plain dimColor hotkey="r" label="Sync" onPress={() => refresh($, true)}>
              <Text color={PALETTE.muted}>↻ sync</Text>
            </Button>
            <Button key="ocx-close" plain dimColor hotkey="h" role="dismiss" label="Hide" onPress={() => openCard($)}>
              <Text color={PALETTE.muted}>▴ hide</Text>
            </Button>
          </Box>
        </Box>

        <Text color={PALETTE.divider} wrap="clip" maxLines={1}>
          {dividerLine}
        </Text>

        {goalRows.length > 0 && (
          <Box flexDirection="column" gap={0}>
            <Text color={PALETTE.brandFg} weight="semibold">GOALS</Text>
            {goalRows.map((row, idx) => (
              <Text key={`goal-row-${idx}`} color={PALETTE.ink} wrap="truncate-end" maxLines={1}>
                {row}
              </Text>
            ))}
            <Text color={PALETTE.divider} wrap="clip" maxLines={1}>
              {dividerLine}
            </Text>
          </Box>
        )}

        {visible.length === 0 ? (
          <Text color={PALETTE.muted}>
            {liveRunning > 0
              ? `Nothing needs you right now (${liveRunning} workers running in background).`
              : 'Nothing needs your attention.'}
          </Text>
        ) : (
          visible.map((task, idx) => {
            const style = STATE_STYLE[task.state]
            const reason = whyAttention(task)
            const age = formatAge(task.last_event_at)
            const key = `${task.project}:${task.task_id}`
            const hotkey = idx < 5 ? String(idx + 1) : undefined
            return (
              <Box
                key={`row-${key}`}
                flexDirection="row"
                justifyContent="space-between"
                alignItems="center"
                gap={1}
                hover={{ backgroundColor: PALETTE.rowHoverBg }}
              >
                <Box flexDirection="row" alignItems="center" gap={1} flexShrink={1}>
                  <Text color={style.color} weight="bold">{style.glyph}</Text>
                  <Text color={PALETTE.ink} weight="medium" wrap="truncate-end" maxLines={1}>
                    {task.task_id}
                  </Text>
                  <Text color={style.color} wrap="truncate-end" maxLines={1}>
                    {reason}
                  </Text>
                  <Text color={PALETTE.dim} wrap="truncate-end" maxLines={1}>
                    {`${task.project}${age ? ` · ${age}` : ''}`}
                  </Text>
                </Box>
                <Box flexDirection="row" alignItems="center" gap={1} flexShrink={0}>
                  {task.herdr_pane_id ? (
                    <>
                      <Button
                        key={`jump-${key}`}
                        plain
                        hotkey={hotkey}
                        label={`Focus ${task.herdr_pane_id}`}
                        onPress={() => jumpToTask($, task)}
                      >
                        <Text color={PALETTE.pane}>{`↗ ${task.herdr_pane_id}`}</Text>
                      </Button>
                      <Button
                        key={`clear-${key}`}
                        plain
                        dimColor
                        label={`Clear ${task.task_id}`}
                        onPress={() => dismissTask($, task)}
                      >
                        <Text color={PALETTE.dim}>✕</Text>
                      </Button>
                    </>
                  ) : (
                    <Button
                      key={`clear-${key}`}
                      plain
                      dimColor
                      hotkey={hotkey}
                      label={`Clear ${task.task_id}`}
                      onPress={() => dismissTask($, task)}
                    >
                      <Text color={PALETTE.muted}>{`${age ? `${age} · ` : ''}✕ clear`}</Text>
                    </Button>
                  )}
                </Box>
              </Box>
            )
          })
        )}

        <Box flexDirection="row" justifyContent="space-between" alignItems="center" gap={1}>
          <Text color={PALETTE.dim} wrap="truncate-end" maxLines={1}>
            {[
              hiddenCount > 0 ? `+${hiddenCount} more` : null,
              staleCount > 0 ? `${staleCount} older hidden` : null,
              'Ctrl+X Tab then 1-5 action · c clear · /ocx clear [id] · /ocx say <id> <msg> · h hide',
            ].filter(Boolean).join(' · ')}
          </Text>
          {tokenText && <Text color={PALETTE.dim}>{tokenText}</Text>}
        </Box>
      </Box>
    )
  })
}
