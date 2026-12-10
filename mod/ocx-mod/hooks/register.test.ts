import type { Hook, On } from 'claude-code'
import type { OcxTask } from '../types/index.d.ts'
import type { OcxModViewState as OcxModState } from './format'
import { describe, expect, mock, test } from 'claude-code/testing'
import { register } from './register'
import {
  detectScope, diffToasts, formatCompactLine, formatMasterCalmStrip, isClosedOrIdleNoise,
  parseStateJson, selectAttentionTasks, selectFreshTasks,
} from './format'

describe('ocx-mod sandbox compatibility', () => {
  test('register exports cleanly inside the Claude Code mod sandbox without Node globals', () => {
    expect(typeof register).toBe('function')
  })

  test('detectScope and formatCompactLine work inside the Claude Code mod runtime', () => {
    const scope = detectScope('/Users/tester/projects/repo-alpha')
    expect(scope).toEqual({ role: 'project', project: 'repo-alpha' })
    const snapshot = parseStateJson(
      JSON.stringify({
        version: 1,
        updated_at: '2026-12-01T22:00:00Z',
        counts: { needs_you: 1, ready_to_merge: 0, running: 1, failed: 0 },
        tasks: [
          {
            task_id: 'task-001',
            project: 'repo-alpha',
            state: 'needs_you',
            executor: 'sonnet',
            model: 'claude-sonnet',
            worktree: '/tmp/wt',
            herdr_pane_id: 'w1:p2',
            herdr_agent: 'claude',
            herdr_state: 'blocked',
            review_rounds: 1,
            last_review_lane: 'gpt',
            last_event_at: '2026-12-01T22:00:00Z',
            elapsed_sec: null,
            summary: 'blocked in herdr',
          },
        ],
      }),
    )
    expect(snapshot).not.toBeNull()
    const line = formatCompactLine(snapshot!.tasks, scope)
    expect(line).toContain('ocx [repo-alpha]')
    expect(line).toContain('1 needs you: task-001')
  })
})


const TEST_STATE_PATH = '/tmp/ocx-tests/state.json'
const TEST_CWD = '/home/tester/projects/repo-alpha'
const GLOBAL_CWD = '/home/tester/workspace-root'
const PROCESS_OK: Awaited<ReturnType<Parameters<Hook<'session.start'>>[0]['process']['run']>> = {
  exitCode: 0, stdout: 'ok', stderr: '', isStdoutTruncated: false, isStderrTruncated: false,
}

function fixture(on: On, environment: Record<string, string> = {}, cwd = GLOBAL_CWD) {
  const clock = mock.clock(on)
  mock.env(on, { OCX_STATE_PATH: TEST_STATE_PATH, ...environment })
  const state = {
    raw: JSON.stringify({
      version: 1, counts: { needs_you: 1 },
      tasks: [{
        task_id: 'task-001', project: 'repo-alpha', state: 'needs_you',
        herdr_pane_id: 'w1:p2', herdr_state: 'blocked', summary: 'waiting for permission',
      }],
    }),
    mtimeMs: 100,
    size: 400,
    stats: 0,
    reads: 0,
    writes: 0,
    invalidations: 0,
    statFails: false,
    readFails: false,
    current: null as OcxModState | null,
    overrideView: null as ((current: OcxModState) => OcxModState) | null,
    toasts: [] as string[],
  }
  on('session.cwd', () => ({ value: cwd }))
  on('session.start', (_api, event) => ({ cwd: event.cwd }))
  on('command.register', (_api, event) => ({ value: { command: event.name } }))
  on('fs.stat', (_api, event) => {
    expect(event.path).toBe(TEST_STATE_PATH)
    state.stats += 1
    if (state.statFails) return { deny: 'missing state file' }
    return { value: { kind: 'file' as const, mtimeMs: state.mtimeMs, size: state.size, isLink: false } }
  })
  on('fs.read', (_api, event) => {
    expect(event.path).toBe(TEST_STATE_PATH)
    state.reads += 1
    return state.readFails ? { deny: 'state file replaced' } : { value: state.raw }
  })
  on('state.set', { plugin: 'ocx-mod', key: 'view' }, (_api, event, next) => {
    state.current = event.value
    state.writes += 1
    return next(event)
  })
  on('state.get', { plugin: 'ocx-mod', key: 'view' }, async (_api, event, next) => {
    const result = await next(event)
    const stored = result.value
    if (stored?.value && state.overrideView) {
      return { value: { ...stored, value: state.overrideView(stored.value as OcxModState) } }
    }
    return result
  })
  on('ui.invalidate', (_api, event, next) => {
    state.invalidations += 1
    return next(event)
  })
  on('ui.toast', (_api, event) => {
    state.toasts.push(event.text)
    return { value: undefined }
  })
  return { state, clock }
}

const START = { cwd: GLOBAL_CWD, surface: 'terminal' as const, isInteractive: true }
const PROMPT_PROPS = {
  bodyColumns: 120, hasSurvey: false, isCollapsed: false, isWorking: false,
  maxRows: 12, scroll: { offset: 0, bodyRows: 12 }, view: {},
}

function command(args = '') {
  return {
    command: 'ocx', args, origin: { kind: 'composer' as const },
    presentation: { isFullscreen: false, columns: 120 },
  }
}

describe('ocx-mod snapshot loading', () => {
  test('unchanged metadata skips reads, state writes, toasts, and UI invalidation', async ($, on) => {
    const { state, clock } = fixture(on)
    await $.session.start(START)
    const writes = state.writes
    expect(state.reads).toBe(1)
    expect(state.toasts).toEqual([])
    await clock.advance(5_000)
    expect(state.stats).toBe(2)
    expect(state.reads).toBe(1)
    expect(state.invalidations).toBe(1)
    expect(state.writes).toBe(writes)
  })

  test('mtime changes trigger a read and retain a specific reason', async ($, on) => {
    const { state, clock } = fixture(on)
    await $.session.start(START)
    state.mtimeMs += 1
    state.raw = state.raw.replace('waiting for permission', 'waiting for answer')
    await clock.advance(5_000)
    expect(state.reads).toBe(2)
    expect(state.current?.snapshot?.tasks[0]?.summary).toBe('waiting for answer')
    expect(state.current?.lastMtimeMs).toBe(101)
    expect(state.current?.lastSize).toBe(400)
    expect(state.toasts).toEqual([])
  })

  test('size changes trigger a read even when mtime is unchanged', async ($, on) => {
    const { state, clock } = fixture(on)
    await $.session.start(START)
    state.size += 1
    await clock.advance(5_000)
    expect(state.reads).toBe(2)
    expect(state.invalidations).toBe(2)
  })

  test('sync and refresh force reads with identical metadata and stay display-only', async ($, on) => {
    const { state } = fixture(on)
    await $.session.start(START)
    for (const args of ['sync', 'refresh', 'SYNC']) {
      const result = await $.command.run(command(args))
      expect(result.isTextDisplayOnly).toBe(true)
      expect(result.text).toBe('OCX state synced.')
    }
    expect(state.reads).toBe(4)
  })

  test('first snapshot is read even when metadata matches an empty cache', async ($, on) => {
    const { state } = fixture(on)
    await $.session.start(START)
    state.overrideView = current => ({ ...current, snapshot: null })
    await $.command.run(command('jump missing'))
    expect(state.reads).toBe(2)
  })

  test('invalid JSON retains the last valid snapshot and retries the same metadata', async ($, on) => {
    const { state, clock } = fixture(on)
    await $.session.start(START)
    const validRaw = state.raw
    state.raw = '{'
    state.mtimeMs += 1
    await clock.advance(5_000)
    expect(state.current?.lastMtimeMs).toBe(100)
    expect(state.current?.snapshot?.tasks[0]?.task_id).toBe('task-001')
    expect(state.invalidations).toBe(1)
    state.raw = validRaw
    await clock.advance(5_000)
    expect(state.reads).toBe(3)
    expect(state.current?.lastMtimeMs).toBe(101)
  })

  test('missing files are retried after stat recovers', async ($, on) => {
    const { state, clock } = fixture(on)
    state.statFails = true
    await $.session.start(START)
    expect(state.reads).toBe(0)
    expect(state.invalidations).toBe(0)
    state.statFails = false
    await clock.advance(5_000)
    expect(state.reads).toBe(1)
    expect(state.invalidations).toBe(1)
  })

  test('read errors retain metadata and recover on the next refresh', async ($, on) => {
    const { state, clock } = fixture(on)
    await $.session.start(START)
    state.mtimeMs += 1
    state.readFails = true
    await clock.advance(5_000)
    expect(state.invalidations).toBe(1)
    state.readFails = false
    await clock.advance(5_000)
    expect(state.reads).toBe(3)
    expect(state.invalidations).toBe(2)
  })

  test('executor sessions never stat or read the snapshot', async ($, on) => {
    const { state, clock } = fixture(on, { OCX_ROLE: 'executor' })
    await $.session.start(START)
    await clock.advance(5_000)
    expect(state.stats).toBe(0)
    expect(state.reads).toBe(0)
    expect(state.invalidations).toBe(0)
  })
})

describe('ocx-mod attention controls', () => {
  test('both views show the Phase 2 reason and the card gives keyboard instructions', async ($, on) => {
    // Project scope keeps the per-task attention banner; the Master card never lists executors.
    fixture(on, {}, TEST_CWD)
    await $.session.start({ ...START, cwd: TEST_CWD })
    const ui = await $.ui.mount({
      plugin: 'ocx-mod', surface: 'terminal', component: 'AbovePrompt', props: PROMPT_PROPS,
    })
    expect(await ui.keepsBeneath()).toBe(false)
    expect(await ui.findAll({ type: 'Text', text: 'waiting for permission' })).toHaveLength(1)
    const opened = await $.command.run(command('open'))
    expect(opened.isTextDisplayOnly).toBe(true)
    expect(await ui.findAll({ type: 'Text', text: 'waiting for permission' })).toHaveLength(1)
    expect((await ui.find({ text: 'Ctrl+X Tab then 1-5 action · c clear · /ocx clear [id] · /ocx say <id> <msg> · h hide' }))?.text)
      .toContain('Ctrl+X Tab then 1-5 action')
    expect(await ui.find({ text: 'click ↗' })).toBeUndefined()
    expect((await ui.find({ key: 'jump-repo-alpha:task-001' }))?.props.hotkey).toBe('1')
    expect((await ui.find({ key: 'ocx-refresh' }))?.props.hotkey).toBe('r')
    expect((await ui.find({ key: 'ocx-close' }))?.props.hotkey).toBe('h')
  })

  test('the sync button forces a read without metadata changes', async ($, on) => {
    const { state } = fixture(on)
    await $.session.start(START)
    await $.command.run(command('open'))
    const ui = await $.ui.mount({
      plugin: 'ocx-mod', surface: 'terminal', component: 'AbovePrompt', props: PROMPT_PROPS,
    })
    expect(await ui.keepsBeneath()).toBe(false)
    await ui.press({ key: 'ocx-refresh' })
    expect(state.reads).toBe(2)
  })

  test('reload recovers missing statePath and starts a new metadata cache', async ($, on) => {
    const { state } = fixture(on)
    await $.session.start(START)
    state.overrideView = current => ({
      ...current, statePath: null, snapshot: null, lastMtimeMs: null, lastSize: null,
    })
    await $.command.run(command('jump missing'))
    expect(state.reads).toBe(2)
    expect(state.current?.statePath).toBe(TEST_STATE_PATH)
  })
})


const TELEMETRY = { today_total_tokens: 142_300, cache_hit_ratio: 0.76, shunt_tokens_saved: 48_200 }
const TOKEN_TEXT = '142k tok · 76% cache · -48k shunted'
// Option 4: the Master card shows no executor counts, so a calm fleet is just the quiet one-line frame.
const CALM_IDLE = 'all clear · no active goals'
const OLD_FLEET_TEXT = '● 3 live · ✓ 0 ready · ▲ 0 needs-you'
const OPEN_GOAL = {
  goal_id: 'plan-3', title: 'Goals UI', project: 'repo-alpha', wave_branch: 'wave/plan-3',
  planned: 5, running: 2, ready: 1, merged: 2, needs_you: 0, failed: 0,
}
const OPEN_GOAL_DETAIL = '  Goals UI · wave/plan-3 · 2/5 merged'

function goalSnapshot() {
  return JSON.stringify({ version: 1, counts: {}, telemetry: TELEMETRY, goals: [OPEN_GOAL], tasks: [] })
}

function calmSnapshot(telemetry?: typeof TELEMETRY, live = 0) {
  return JSON.stringify({
    version: 1, counts: { running: live }, telemetry,
    tasks: Array.from({ length: live }, (_, index) => ({
      task_id: `live-${index}`, project: 'repo-alpha', state: 'running', herdr_pane_id: `w1:p${index}`,
    })),
  })
}

describe('ocx-mod Master Planner strip', () => {
  test('renders a calm strip with no urgent tasks and published telemetry', async ($, on) => {
    const { state } = fixture(on, {}, GLOBAL_CWD)
    state.raw = calmSnapshot(TELEMETRY)
    await $.session.start({ ...START, cwd: GLOBAL_CWD })
    const ui = await $.ui.mount({
      plugin: 'ocx-mod', surface: 'terminal', component: 'AbovePrompt', props: PROMPT_PROPS,
    })
    expect(state.current?.scope.role).toBe('global')
    expect(state.current?.hidden).toBe(false)
    expect(state.current?.expanded).toBe(false)
    expect(await ui.findAll({ type: 'Text', text: CALM_IDLE })).toHaveLength(1)
    expect(await ui.find({ text: 'PITLOOP' })).not.toBeUndefined()
    // Option 4: never token totals, executor counts, or /ocx hide chrome.
    expect(await ui.find({ text: TOKEN_TEXT })).toBeUndefined()
    expect(await ui.find({ text: `│ ${TOKEN_TEXT}` })).toBeUndefined()
    expect(await ui.find({ text: '/ocx hide' })).toBeUndefined()
    expect(await ui.find({ text: 'o:card' })).toBeUndefined()
    expect(await ui.find({ key: 'ocx-goal-next' })).toBeUndefined()
    expect(await ui.find({ key: 'ocx-open' })).toBeUndefined()
    expect(await ui.find({ key: 'ocx-refresh' })).toBeUndefined()
  })

  test('renders before the first state file is available', async ($, on) => {
    const { state } = fixture(on, {}, GLOBAL_CWD)
    state.statFails = true
    await $.session.start({ ...START, cwd: GLOBAL_CWD })
    const ui = await $.ui.mount({
      plugin: 'ocx-mod', surface: 'terminal', component: 'AbovePrompt', props: PROMPT_PROPS,
    })
    expect(state.current?.snapshot).toBeNull()
    expect(await ui.find({ text: CALM_IDLE })).not.toBeUndefined()
    expect(await ui.find({ text: '0 tokens' })).toBeUndefined()
  })

  test('shows live workers in the calm strip', async ($, on) => {
    const { state } = fixture(on, {}, GLOBAL_CWD)
    state.raw = calmSnapshot(undefined, 3)
    await $.session.start({ ...START, cwd: GLOBAL_CWD })
    const ui = await $.ui.mount({
      plugin: 'ocx-mod', surface: 'terminal', component: 'AbovePrompt', props: PROMPT_PROPS,
    })
    // Live workers are executor noise: the Master card stays quiet about them.
    expect(await ui.find({ text: OLD_FLEET_TEXT })).toBeUndefined()
    expect(await ui.find({ text: CALM_IDLE })).not.toBeUndefined()
  })

  test('bare /ocx hides the entire strip and a second /ocx restores it', async ($, on) => {
    const { state } = fixture(on, {}, GLOBAL_CWD)
    state.raw = calmSnapshot()
    await $.session.start({ ...START, cwd: GLOBAL_CWD })
    const ui = await $.ui.mount({
      plugin: 'ocx-mod', surface: 'terminal', component: 'AbovePrompt', props: PROMPT_PROPS,
    })
    const invalidations = state.invalidations
    const stats = state.stats
    const hidden = await $.command.run(command())
    expect(hidden.text).toBe('OCX strip hidden. Run /ocx to show again.')
    expect(hidden.isTextDisplayOnly).toBe(true)
    expect(state.current?.hidden).toBe(true)
    expect(state.current?.expanded).toBe(false)
    expect(state.invalidations).toBe(invalidations + 1)
    expect(state.stats).toBe(stats)
    expect(await ui.findAll({ type: 'Text' })).toHaveLength(0)
    expect(await ui.find({ key: 'ocx-open' })).toBeUndefined()
    const shown = await $.command.run(command())
    expect(shown.text).toBe('OCX strip shown.')
    expect(shown.isTextDisplayOnly).toBe(true)
    expect(state.current?.hidden).toBe(false)
    expect(state.stats).toBe(stats + 1)
    expect(await ui.find({ text: CALM_IDLE })).not.toBeUndefined()
  })

  test('showing the strip refreshes changed telemetry', async ($, on) => {
    const { state } = fixture(on, {}, GLOBAL_CWD)
    state.raw = calmSnapshot()
    await $.session.start({ ...START, cwd: GLOBAL_CWD })
    await $.command.run(command())
    state.raw = calmSnapshot(TELEMETRY)
    state.mtimeMs += 1
    await $.command.run(command())
    expect(state.reads).toBe(2)
    expect(state.current?.snapshot?.telemetry).toEqual(TELEMETRY)
  })

  test('the open hotkey opens the fleet card and displays telemetry', async ($, on) => {
    const { state } = fixture(on, {}, GLOBAL_CWD)
    state.raw = goalSnapshot()
    await $.session.start({ ...START, cwd: GLOBAL_CWD })
    const ui = await $.ui.mount({
      plugin: 'ocx-mod', surface: 'terminal', component: 'AbovePrompt', props: PROMPT_PROPS,
    })
    expect(await ui.find({ text: 'details' })).not.toBeUndefined()
    expect(await ui.find({ text: OPEN_GOAL_DETAIL })).toBeUndefined()
    await ui.press({ key: 'ocx-open' })
    expect(state.current?.expanded).toBe(true)
    // Option 4: the card expands the focused goal in place; no sync button and no token totals.
    expect(await ui.find({ text: OPEN_GOAL_DETAIL })).not.toBeUndefined()
    expect(await ui.find({ text: 'collapse' })).not.toBeUndefined()
    expect(await ui.find({ key: 'ocx-refresh' })).toBeUndefined()
    expect(await ui.find({ text: TOKEN_TEXT })).toBeUndefined()
    expect(await ui.find({ text: '0 tokens' })).toBeUndefined()
  })

  test('survey prompts keep the OCX strip out of the way', async ($, on) => {
    fixture(on, {}, GLOBAL_CWD)
    await $.session.start({ ...START, cwd: GLOBAL_CWD })
    const ui = await $.ui.mount({
      plugin: 'ocx-mod', surface: 'terminal', component: 'AbovePrompt',
      props: { ...PROMPT_PROPS, hasSurvey: true },
    })
    expect(await ui.findAll({ type: 'Text' })).toHaveLength(0)
  })

  // Option A: the urgent strip no longer trades room for telemetry. Token counts stay hidden at every width,
  // and the urgent task plus the goal rail render cleanly (the old 91/92 column boundary no longer matters).
  for (const columns of [60, 91, 92, 120]) {
    test(`urgent strip shows telemetry only with enough room (${columns} columns)`, async ($, on) => {
      const { state } = fixture(on, {}, GLOBAL_CWD)
      const goal = (goal_id: string, project: string, planned: number, merged: number) => ({
        goal_id, title: goal_id, project, wave_branch: null,
        planned, running: 0, ready: 0, merged, needs_you: 0, failed: 0,
      })
      state.raw = JSON.stringify({
        ...JSON.parse(state.raw), telemetry: TELEMETRY,
        goals: [goal('plan-3', 'repo-alpha', 5, 2), goal('plan-4', 'repo-beta', 3, 1)],
      })
      await $.session.start({ ...START, cwd: GLOBAL_CWD })
      const ui = await $.ui.mount({
        plugin: 'ocx-mod', surface: 'terminal', component: 'AbovePrompt',
        props: { ...PROMPT_PROPS, bodyColumns: columns },
      })
      // Option 4: urgent executor tasks never appear on the Master card; goals are stacked instead.
      expect(await ui.find({ text: ' 1 ACTION ' })).toBeUndefined()
      expect(await ui.find({ text: 'task-001' })).toBeUndefined()
      expect(await ui.find({ key: 'ocx-top-jump' })).toBeUndefined()
      expect(await ui.find({ text: '▸ repo-alpha · plan-3' })).not.toBeUndefined()
      expect(await ui.find({ text: '  repo-beta · plan-4 ' })).not.toBeUndefined()
      expect(await ui.find({ text: '40% (2/5)' })).not.toBeUndefined()
      expect(await ui.find({ text: '33% (1/3)' })).not.toBeUndefined()
      expect((await ui.find({ key: 'ocx-goal-next' }))?.props.hotkey).toBe('g')
      expect((await ui.find({ key: 'ocx-open' }))?.props.hotkey).toBe('o')
      expect(await ui.findAll({ type: 'Text', text: TOKEN_TEXT })).toHaveLength(0)
      expect(await ui.findAll({ type: 'Text', text: `│ ${TOKEN_TEXT}` })).toHaveLength(0)
    })
  }
})

describe('ocx-mod visibility commands', () => {
  for (const alias of ['open', 'card', 'details', 'expand']) {
    test(`/ocx ${alias} opens from hidden state and then collapses to the strip`, async ($, on) => {
      const { state } = fixture(on, {}, GLOBAL_CWD)
      state.raw = goalSnapshot()
      await $.session.start({ ...START, cwd: GLOBAL_CWD })
      await $.command.run(command())
      const ui = await $.ui.mount({
        plugin: 'ocx-mod', surface: 'terminal', component: 'AbovePrompt', props: PROMPT_PROPS,
      })
      const opened = await $.command.run(command(alias))
      expect(opened.text).toBe('OCX fleet card opened.')
      expect(opened.isTextDisplayOnly).toBe(true)
      expect(state.current?.hidden).toBe(false)
      expect(state.current?.expanded).toBe(true)
      expect(await ui.find({ text: OPEN_GOAL_DETAIL })).not.toBeUndefined()
      const collapsed = await $.command.run(command(alias))
      expect(collapsed.text).toBe('OCX card collapsed to strip.')
      expect(state.current?.expanded).toBe(false)
      expect(state.current?.hidden).toBe(false)
      expect(await ui.find({ text: OPEN_GOAL_DETAIL })).toBeUndefined()
      expect(await ui.find({ key: 'ocx-open' })).not.toBeUndefined()
    })
  }

  for (const alias of ['hide', 'toggle']) {
    test(`/ocx ${alias} toggles visibility and closes the card when hiding`, async ($, on) => {
      const { state } = fixture(on)
      await $.session.start(START)
      await $.command.run(command('open'))
      expect((await $.command.run(command(alias))).text)
        .toBe('OCX strip hidden. Run /ocx to show again.')
      expect(state.current?.hidden).toBe(true)
      expect(state.current?.expanded).toBe(false)
      expect((await $.command.run(command(alias))).text).toBe('OCX strip shown.')
      expect(state.current?.hidden).toBe(false)
      expect(state.current?.expanded).toBe(false)
    })
  }

  test('/ocx show always shows the strip', async ($, on) => {
    const { state } = fixture(on)
    await $.session.start(START)
    for (const args of ['show', 'show', '', 'show']) {
      const result = await $.command.run(command(args))
      expect(result.isTextDisplayOnly).toBe(true)
      if (args === 'show') {
        expect(result.text).toBe('OCX strip shown.')
        expect(state.current?.hidden).toBe(false)
      }
    }
  })

  test('sync and polling do not restore a hidden strip', async ($, on) => {
    const { state, clock } = fixture(on, {}, GLOBAL_CWD)
    await $.session.start({ ...START, cwd: GLOBAL_CWD })
    await $.command.run(command())
    state.mtimeMs += 1
    await clock.advance(5_000)
    await $.command.run(command('sync'))
    expect(state.current?.hidden).toBe(true)
    expect(state.current?.expanded).toBe(false)
    const ui = await $.ui.mount({
      plugin: 'ocx-mod', surface: 'terminal', component: 'AbovePrompt', props: PROMPT_PROPS,
    })
    expect(await ui.findAll({ type: 'Text' })).toHaveLength(0)
  })

  test('session restart preserves the user visibility setting', async ($, on) => {
    const { state } = fixture(on, {}, GLOBAL_CWD)
    await $.session.start({ ...START, cwd: GLOBAL_CWD })
    await $.command.run(command())
    await $.session.start({ ...START, cwd: GLOBAL_CWD })
    expect(state.current?.hidden).toBe(true)
    expect(state.current?.expanded).toBe(false)
  })
})

describe('ocx-mod project and executor boundaries', () => {
  for (const [name, environment, cwd] of [
    ['executor environment', { OCX_ROLE: 'executor' }, TEST_CWD],
    ['worktree path', {}, '/tmp/repo-alpha-worktrees/task-001'],
    ['nested worktree path', {}, `${TEST_CWD}/.claude/worktrees/task-001`],
  ] as const) {
    test(`${name} startup never registers the five-second clock`, async ($, on) => {
      mock.env(on, { ...environment, OCX_STATE_PATH: TEST_STATE_PATH })
      on('session.cwd', () => ({ value: cwd }))
      on('session.start', (_api, event) => ({ cwd: event.cwd }))
      let polls = 0
      on('clock.every', () => {
        polls += 1
        return { deny: 'executor sessions must not register a clock' }
      })
      await $.session.start({ ...START, cwd })
      expect(polls).toBe(0)
    })
  }

  for (const role of ['planner', 'project']) {
    test(`${role} startup registers the five-second refresh clock`, async ($, on) => {
      const { state, clock } = fixture(on, { OCX_ROLE: role }, TEST_CWD)
      await $.session.start({ ...START, cwd: TEST_CWD })
      expect(state.reads).toBe(1)
      state.mtimeMs += 1
      await clock.advance(5_000)
      expect(state.reads).toBe(2)
    })
  }

  for (const [name, environment, cwd] of [
    ['executor environment', { OCX_ROLE: 'executor' }, GLOBAL_CWD],
    ['worktree path', {}, '/tmp/repo-alpha-worktrees/task-001'],
    ['nested worktree path', {}, `${TEST_CWD}/.claude/worktrees/task-001`],
  ] as const) {
    test(`${name} stays silent even with urgent tasks and an expanded card`, async ($, on) => {
      const { state, clock } = fixture(on, environment, cwd)
      await $.session.start({ ...START, cwd })
      state.overrideView = current => ({
        ...current, expanded: true, hidden: false, snapshot: parseStateJson(state.raw),
      })
      const ui = await $.ui.mount({
        plugin: 'ocx-mod', surface: 'terminal', component: 'AbovePrompt', props: PROMPT_PROPS,
      })
      state.mtimeMs += 1
      const writes = state.writes
      await clock.advance(15_000)
      expect(state.current?.scope).toEqual({ role: 'executor', project: null })
      expect(state.stats).toBe(0)
      expect(state.reads).toBe(0)
      expect(state.writes).toBe(writes)
      expect(state.invalidations).toBe(0)
      expect(state.toasts).toEqual([])
      expect(await ui.findAll({ type: 'Text' })).toHaveLength(0)
      expect(await ui.findAll({ type: 'Button' })).toHaveLength(0)
    })
  }

  for (const [name, environment, cwd, project] of [
    ['projects directory', {}, '/home/tester/projects', null],
    ['clones directory', {}, '/home/tester/projects/Clones', null],
    ['general directory', {}, `${GLOBAL_CWD}/general/tools`, null],
    ['hub directory', {}, `${GLOBAL_CWD}/hub`, null],
    ['planner environment at root', { OCX_ROLE: 'planner' }, GLOBAL_CWD, null],
  ] as const) {
    test(`${name} resolves to project scope without a project name and renders nothing when collapsed`, async ($, on) => {
      const { state } = fixture(on, environment, cwd)
      await $.session.start({ ...START, cwd })
      expect(state.current?.scope).toEqual({ role: 'project', project })
      const ui = await $.ui.mount({
        plugin: 'ocx-mod', surface: 'terminal', component: 'AbovePrompt', props: PROMPT_PROPS,
      })
      expect(await ui.findAll({ type: 'Text' })).toHaveLength(0)
      expect(await ui.findAll({ type: 'Button' })).toHaveLength(0)
    })
  }

  test('master environment overrides a project path and enables polling and alerts', async ($, on) => {
    const { state, clock } = fixture(on, { OCX_ROLE: ' MASTER ' }, TEST_CWD)
    await $.session.start({ ...START, cwd: TEST_CWD })
    expect(state.current?.scope).toEqual({ role: 'global', project: null })
    expect(state.reads).toBe(1)
    const ui = await $.ui.mount({
      plugin: 'ocx-mod', surface: 'terminal', component: 'AbovePrompt', props: PROMPT_PROPS,
    })
    // The Master card hides executor tasks but still toasts them.
    expect(await ui.find({ text: ' 1 ACTION ' })).toBeUndefined()
    expect(await ui.find({ text: CALM_IDLE })).not.toBeUndefined()
    state.raw = JSON.stringify({ version: 1, counts: { failed: 1 }, tasks: [attentionTask('task-001', 'failed')] })
    state.mtimeMs += 1
    await clock.advance(5_000)
    expect(state.reads).toBe(2)
    expect(state.toasts).toEqual(['ocx | task-001 failed'])
  })

  for (const args of ['', 'open', 'card', 'details', 'expand', 'show', 'hide', 'toggle']) {
    test(`executor /ocx ${args} is denied without loading state`, async ($, on) => {
      const { state, clock } = fixture(on, { OCX_ROLE: 'executor' }, TEST_CWD)
      await $.session.start({ ...START, cwd: TEST_CWD })
      const result = await $.command.run(command(args))
      expect(result.isTextDisplayOnly).toBe(true)
      expect(result.text).toContain('unavailable in executor')
      expect(state.current?.expanded).toBe(false)
      await clock.advance(5_000)
      expect(state.stats).toBe(0)
      expect(state.reads).toBe(0)
      expect(state.toasts).toEqual([])
    })
  }

  test('executor commands load state on demand without enabling polling, rendering, or toasts', async ($, on) => {
    const commandsRun: string[][] = []
    on('process.run', (_api, event) => {
      commandsRun.push([...event.argv])
      return { value: PROCESS_OK }
    })
    const { state, clock } = fixture(on, { OCX_ROLE: 'executor' }, TEST_CWD)
    await $.session.start({ ...START, cwd: TEST_CWD })
    expect(state.reads).toBe(0)
    expect((await $.command.run(command('sync'))).text).toBe('OCX state synced.')
    expect(state.reads).toBe(1)
    expect((await $.command.run(command('say task-001 proceed with migration'))).text).toContain('Sent to task-001')
    expect((await $.command.run(command('jump task-001'))).text).toContain('Focused task-001')
    expect((await $.command.run(command('clear'))).text).toBe('Cleared task-001.')
    expect(state.current?.dismissedKeys?.['repo-alpha:task-001']).toBeDefined()
    for (const sub of ['tell', 'jump']) {
      expect(commandsRun.some(argv => argv[1] === sub && argv.includes('repo-alpha'))).toBe(true)
    }
    expect(commandsRun.some(argv => argv[1] === 'dismiss' && argv.includes('--all'))).toBe(true)
    const reads = state.reads
    state.mtimeMs += 1
    await clock.advance(15_000)
    expect(state.reads).toBe(reads)
    expect(state.toasts).toEqual([])
    const ui = await $.ui.mount({
      plugin: 'ocx-mod', surface: 'terminal', component: 'AbovePrompt', props: PROMPT_PROPS,
    })
    expect(await ui.findAll({ type: 'Text' })).toHaveLength(0)
    expect(await ui.findAll({ type: 'Button' })).toHaveLength(0)
  })
})

describe('ocx-mod Project Planner auto-appear / auto-clear attention banner', () => {
  const ALPHA_GOAL = {
    goal_id: 'plan-3', title: 'Goal Banner', project: 'repo-alpha', wave_branch: 'wave/plan-3',
    planned: 4, running: 1, ready: 1, merged: 2, needs_you: 1, failed: 0,
  }
  const BETA_GOAL = {
    goal_id: 'other-goal', title: 'Other Project', project: 'repo-beta', wave_branch: 'wave/other',
    planned: 3, running: 1, ready: 0, merged: 1, needs_you: 0, failed: 0,
  }

  test('renders nothing when calm (running or ready_to_merge only)', async ($, on) => {
    const { state } = fixture(on, {}, TEST_CWD)
    state.raw = JSON.stringify({
      version: 1,
      counts: { running: 1, ready_to_merge: 1 },
      goals: [ALPHA_GOAL],
      tasks: [
        attentionTask('worker-1', 'running', { herdr_pane_id: 'w1:p1' }),
        attentionTask('worker-2', 'ready_to_merge', { herdr_pane_id: 'w1:p2', summary: 'R1 approve' }),
      ],
    })
    await $.session.start({ ...START, cwd: TEST_CWD })
    expect(state.current?.scope).toEqual({ role: 'project', project: 'repo-alpha' })
    const ui = await $.ui.mount({
      plugin: 'ocx-mod', surface: 'terminal', component: 'AbovePrompt', props: PROMPT_PROPS,
    })
    expect(await ui.findAll({ type: 'Text' })).toHaveLength(0)
    expect(await ui.findAll({ type: 'Button' })).toHaveLength(0)
  })

  test('ignores urgent tasks and toasts from other projects', async ($, on) => {
    const { state, clock } = fixture(on, {}, TEST_CWD)
    state.raw = JSON.stringify({ version: 1, counts: {}, tasks: [] })
    await $.session.start({ ...START, cwd: TEST_CWD })
    const ui = await $.ui.mount({
      plugin: 'ocx-mod', surface: 'terminal', component: 'AbovePrompt', props: PROMPT_PROPS,
    })
    state.raw = JSON.stringify({
      version: 1,
      counts: { needs_you: 1, failed: 1 },
      goals: [BETA_GOAL],
      tasks: [
        attentionTask('beta-blocked', 'needs_you', { project: 'repo-beta', herdr_pane_id: 'w2:p1', summary: 'waiting for permission' }),
        attentionTask('beta-failed', 'failed', { project: 'repo-beta', summary: 'tests failed' }),
      ],
    })
    state.mtimeMs += 1
    await clock.advance(5_000)
    expect(state.toasts).toEqual([])
    expect(await ui.findAll({ type: 'Text' })).toHaveLength(0)
    expect(await ui.findAll({ type: 'Button' })).toHaveLength(0)
  })

  for (const nextState of ['running', 'ready_to_merge'] as const) {
    test(`auto-appears on needs_you and auto-clears back to empty when transitioning to ${nextState}`, async ($, on) => {
      const { state, clock } = fixture(on, {}, TEST_CWD)
      state.raw = JSON.stringify({ version: 1, counts: { running: 1 }, tasks: [attentionTask('task-001', 'running', { herdr_pane_id: 'w1:p2' })] })
      await $.session.start({ ...START, cwd: TEST_CWD })
      const ui = await $.ui.mount({
        plugin: 'ocx-mod', surface: 'terminal', component: 'AbovePrompt', props: PROMPT_PROPS,
      })
      expect(await ui.findAll({ type: 'Text' })).toHaveLength(0)

      state.raw = JSON.stringify({
        version: 1,
        counts: { needs_you: 1 },
        goals: [ALPHA_GOAL, BETA_GOAL],
        tasks: [
          attentionTask('task-001', 'needs_you', { herdr_pane_id: 'w1:p2', herdr_state: 'blocked', summary: 'waiting for permission' }),
          attentionTask('beta-task', 'needs_you', { project: 'repo-beta', herdr_pane_id: 'w2:p9', summary: 'waiting for answer' }),
        ],
      })
      state.mtimeMs += 1
      await clock.advance(5_000)

      expect(state.toasts).toEqual(['ocx | task-001 needs you'])
      expect(await ui.find({ text: ' 1 ACTION ' })).not.toBeUndefined()
      expect(await ui.find({ text: 'repo-alpha' })).not.toBeUndefined()
      expect(await ui.find({ text: 'task-001' })).not.toBeUndefined()
      expect(await ui.find({ text: 'waiting for permission' })).not.toBeUndefined()
      expect(await ui.find({ text: 'w1:p2' })).not.toBeUndefined()
      expect(await ui.find({ text: 'repo-alpha · plan-3  ▓▓▓▓░░░░ 50% (2/4)' })).not.toBeUndefined()
      expect(await ui.find({ key: 'ocx-goal-next' })).toBeUndefined()
      expect(await ui.find({ key: 'jump-repo-alpha:task-001' })).not.toBeUndefined()
      expect(await ui.find({ key: 'dismiss-repo-alpha:task-001' })).not.toBeUndefined()
      expect(await ui.find({ text: 'beta-task' })).toBeUndefined()

      state.raw = JSON.stringify({
        version: 1,
        counts: { [nextState]: 1 },
        goals: [ALPHA_GOAL],
        tasks: [
          attentionTask('task-001', nextState, {
            herdr_pane_id: 'w1:p2',
            herdr_state: nextState === 'running' ? 'working' : 'done',
            summary: nextState === 'running' ? 'running (sonnet)' : 'R1 approve',
          }),
        ],
      })
      state.mtimeMs += 1
      await clock.advance(5_000)

      expect(await ui.findAll({ type: 'Text' })).toHaveLength(0)
      expect(await ui.findAll({ type: 'Button' })).toHaveLength(0)
    })
  }

  test('project scope with two goals and an urgent task shows the g button and goal rail, and g cycles them', async ($, on) => {
    const { state } = fixture(on, {}, TEST_CWD)
    const SECOND_ALPHA_GOAL = {
      goal_id: 'plan-4', title: 'Second', project: 'repo-alpha', wave_branch: null,
      planned: 3, running: 0, ready: 0, merged: 1, needs_you: 0, failed: 0, owner_planner: 'alpha-planner',
    }
    state.raw = JSON.stringify({
      version: 1,
      counts: { needs_you: 1 },
      telemetry: TELEMETRY,
      goals: [ALPHA_GOAL, SECOND_ALPHA_GOAL, BETA_GOAL],
      tasks: [
        attentionTask('task-001', 'needs_you', { herdr_pane_id: 'w1:p2', summary: 'waiting for permission' }),
      ],
    })
    await $.session.start({ ...START, cwd: TEST_CWD })
    const ui = await $.ui.mount({
      plugin: 'ocx-mod', surface: 'terminal', component: 'AbovePrompt', props: PROMPT_PROPS,
    })
    expect(state.current?.scope).toEqual({ role: 'project', project: 'repo-alpha' })
    expect(await ui.find({ text: ' 1 ACTION ' })).not.toBeUndefined()
    // The other project's goal is out of scope, so there are two goals here, not three.
    expect(await ui.find({ text: '[1/2] repo-alpha · plan-3  ▓▓▓▓░░░░ 50% (2/4)' })).not.toBeUndefined()
    const goalButton = await ui.find({ key: 'ocx-goal-next' })
    expect(goalButton?.props.hotkey).toBe('g')
    expect(goalButton?.props.label).toBe('Next goal')
    // Button prints the hotkey itself, so the child text must not repeat it.
    expect(await ui.find({ text: 'goal' })).not.toBeUndefined()
    expect(await ui.find({ text: 'g:goal' })).toBeUndefined()
    expect((await ui.find({ key: 'ocx-expand' }))?.props.hotkey).toBe('o')
    expect(await ui.find({ text: TOKEN_TEXT })).toBeUndefined()

    await ui.press({ key: 'ocx-goal-next' })
    expect(state.current?.goalIndex).toBe(1)
    expect(await ui.find({
      text: '[2/2] repo-alpha · plan-4  ▓▓▓░░░░░ 33% (1/3) · owner: alpha-planner',
    })).not.toBeUndefined()

    // The prompt command cycles in project scope too and wraps back to the first goal.
    const wrapped = await $.command.run(command('goal next'))
    expect(wrapped.text).toBe('[1/2] repo-alpha · plan-3  ▓▓▓▓░░░░ 50% (2/4)')
    expect(wrapped.isTextDisplayOnly).toBe(true)
    expect(await ui.find({ text: '[1/2] repo-alpha · plan-3  ▓▓▓▓░░░░ 50% (2/4)' })).not.toBeUndefined()
  })

  test('supports /ocx open, hide, show, toggle, and Dismiss button in project scope', async ($, on) => {
    const commandsRun: string[][] = []
    on('process.run', (_api, event) => {
      commandsRun.push([...event.argv])
      return { value: PROCESS_OK }
    })
    const { state } = fixture(on, {}, TEST_CWD)
    state.raw = JSON.stringify({
      version: 1,
      counts: { needs_you: 1 },
      goals: [ALPHA_GOAL, BETA_GOAL],
      tasks: [
        attentionTask('task-001', 'needs_you', { herdr_pane_id: 'w1:p2', summary: 'waiting for permission' }),
      ],
    })
    await $.session.start({ ...START, cwd: TEST_CWD })
    const ui = await $.ui.mount({
      plugin: 'ocx-mod', surface: 'terminal', component: 'AbovePrompt', props: PROMPT_PROPS,
    })
    expect(await ui.find({ text: 'waiting for permission' })).not.toBeUndefined()

    expect((await $.command.run(command('hide'))).text).toBe('OCX strip hidden. Run /ocx to show again.')
    expect(await ui.findAll({ type: 'Text' })).toHaveLength(0)

    expect((await $.command.run(command('show'))).text).toBe('OCX strip shown.')
    expect(await ui.find({ text: 'waiting for permission' })).not.toBeUndefined()

    expect((await $.command.run(command('open'))).text).toBe('OCX fleet card opened.')
    expect(await ui.find({ text: ' OCX · repo-alpha ' })).not.toBeUndefined()
    expect(await ui.find({ text: 'GOALS' })).not.toBeUndefined()
    expect(await ui.find({ text: 'plan-3 · 2/4 merged · 1 live · 1 ready · 1 needs you · wave/plan-3' })).not.toBeUndefined()
    expect(await ui.find({ text: 'other-goal' })).toBeUndefined()

    expect((await $.command.run(command('open'))).text).toBe('OCX card collapsed to strip.')
    await ui.press({ key: 'dismiss-repo-alpha:task-001' })
    expect(commandsRun.some(argv => argv[1] === 'dismiss' && argv.includes('task-001') && argv.includes('repo-alpha'))).toBe(true)
    expect(await ui.findAll({ type: 'Text' })).toHaveLength(0)
    expect(await ui.findAll({ type: 'Button' })).toHaveLength(0)
  })
})

describe('ocx-mod Master Planner goal progress', () => {
  const GOAL_1 = {
    goal_id: 'plan-3', title: 'Goals UI', project: 'repo-alpha', wave_branch: 'wave/plan-3',
    planned: 5, running: 2, ready: 1, merged: 2, needs_you: 0, failed: 0,
  }
  const GOAL_2 = {
    goal_id: 'plan-4', title: 'Daemon Polish', project: 'repo-beta', wave_branch: null,
    planned: 3, running: 1, ready: 0, merged: 1, needs_you: 1, failed: 0,
  }

  test('shows single goal progress on calm strip and GOALS block on expanded card', async ($, on) => {
    const { state } = fixture(on, {}, GLOBAL_CWD)
    state.raw = JSON.stringify({
      version: 1,
      counts: { running: 2, ready_to_merge: 1 },
      telemetry: TELEMETRY,
      goals: [GOAL_1],
      tasks: [
        attentionTask('live-1', 'running', { herdr_pane_id: 'w1:p1' }),
        attentionTask('live-2', 'running', { herdr_pane_id: 'w1:p2' }),
        attentionTask('ready-1', 'ready_to_merge', { herdr_pane_id: 'w1:p3', summary: 'R1 approve' }),
      ],
    })
    await $.session.start({ ...START, cwd: GLOBAL_CWD })
    const ui = await $.ui.mount({
      plugin: 'ocx-mod', surface: 'terminal', component: 'AbovePrompt', props: PROMPT_PROPS,
    })
    expect(await ui.find({ text: '● 2 live · ✓ 1 ready · ▲ 0 needs-you' })).toBeUndefined()
    expect(await ui.find({ text: '1 active goal' })).not.toBeUndefined()
    expect(await ui.find({ text: '▸ repo-alpha · plan-3' })).not.toBeUndefined()
    expect(await ui.find({ text: '40% (2/5)' })).not.toBeUndefined()
    expect(await ui.find({ text: TOKEN_TEXT })).toBeUndefined()
    expect(await ui.find({ text: `│ ${TOKEN_TEXT}` })).toBeUndefined()

    await $.command.run(command('open'))
    expect(await ui.find({ text: 'GOALS' })).toBeUndefined()
    expect(await ui.find({ text: '  Goals UI · wave/plan-3 · 2/5 merged' })).not.toBeUndefined()
  })

  test('shows aggregated multi-goal progress on attention strip and per-goal rows on expanded card', async ($, on) => {
    const { state } = fixture(on, {}, GLOBAL_CWD)
    state.raw = JSON.stringify({
      version: 1,
      counts: { needs_you: 1 },
      telemetry: TELEMETRY,
      goals: [GOAL_1, GOAL_2],
      tasks: [
        attentionTask('task-001', 'needs_you', { herdr_pane_id: 'w1:p2', summary: 'waiting for permission' }),
      ],
    })
    await $.session.start({ ...START, cwd: GLOBAL_CWD })
    const ui = await $.ui.mount({
      plugin: 'ocx-mod', surface: 'terminal', component: 'AbovePrompt', props: PROMPT_PROPS,
    })
    expect(await ui.find({ text: ' 1 ACTION ' })).toBeUndefined()
    expect(await ui.find({ text: '2 active goals' })).not.toBeUndefined()
    expect(await ui.find({ text: '▸ repo-alpha · plan-3' })).not.toBeUndefined()
    expect(await ui.find({ text: '  repo-beta · plan-4 ' })).not.toBeUndefined()
    expect(await ui.find({ key: 'ocx-goal-next' })).not.toBeUndefined()

    // Expanding details only the focused goal and keeps the sibling goal visible.
    await $.command.run(command('open'))
    expect(await ui.find({ text: 'GOALS' })).toBeUndefined()
    expect(await ui.find({ text: '  Goals UI · wave/plan-3 · 2/5 merged' })).not.toBeUndefined()
    expect(await ui.find({ text: '  Daemon Polish · 1/3 merged · 1 needs you' })).toBeUndefined()
    expect(await ui.find({ text: '  repo-beta · plan-4 ' })).not.toBeUndefined()
  })
})


describe('ocx-mod Option A goal rail and cycling', () => {
  const goal = (goal_id: string, project: string, planned: number, merged: number, extra = {}) => ({
    goal_id, title: goal_id, project, wave_branch: null,
    planned, running: 0, ready: 0, merged, needs_you: 0, failed: 0, ...extra,
  })
  const G1 = goal('plan-3', 'repo-alpha', 5, 2, { running: 2, owner_planner: 'app-planner' })
  const G2 = goal('plan-4', 'repo-beta', 3, 1)
  const G3 = goal('plan-5', 'repo-gamma', 4, 4)
  // /ocx goal next still prints the single-line rail (all goals, finished ones last).
  const RAIL_1 = '[1/3] repo-alpha · plan-3  ▓▓▓░░░░░ 40% (2/5) · owner: app-planner'
  const RAIL_2 = '[2/3] repo-beta · plan-4  ▓▓▓░░░░░ 33% (1/3)'
  const RAIL_3 = '[3/3] repo-gamma · plan-5  ▓▓▓▓▓▓▓▓ 100% (4/4)'

  function withGoals(state: { raw: string }, goals: unknown[]) {
    state.raw = JSON.stringify({
      version: 1, counts: {}, telemetry: TELEMETRY, goals,
      tasks: [attentionTask('live-1', 'running', { herdr_pane_id: 'w1:p1' })],
    })
  }

  test('line 2 shows the active goal with owner, and the g button appears for more than one goal', async ($, on) => {
    const { state } = fixture(on, {}, GLOBAL_CWD)
    withGoals(state, [G1, G2, G3])
    await $.session.start({ ...START, cwd: GLOBAL_CWD })
    const ui = await $.ui.mount({
      plugin: 'ocx-mod', surface: 'terminal', component: 'AbovePrompt', props: PROMPT_PROPS,
    })
    // The finished goal (G3) is hidden, so two active goals stack in the frame.
    expect(await ui.find({ text: '▸ repo-alpha · plan-3' })).not.toBeUndefined()
    expect(await ui.find({ text: '  repo-beta · plan-4 ' })).not.toBeUndefined()
    expect(await ui.find({ text: '  repo-gamma · plan-5' })).toBeUndefined()
    expect(await ui.find({ text: '40% (2/5)' })).not.toBeUndefined()
    expect(await ui.find({ text: ' · app-planner' })).not.toBeUndefined()
    const goalButton = await ui.find({ key: 'ocx-goal-next' })
    expect(goalButton?.props.hotkey).toBe('g')
    expect(goalButton?.props.label).toBe('Next goal')
    // Button prints the hotkey itself: the child text must not double it.
    expect(await ui.find({ text: 'next' })).not.toBeUndefined()
    expect(await ui.find({ text: 'g:goal' })).toBeUndefined()
    expect(await ui.find({ text: 'o:card' })).toBeUndefined()
    expect(await ui.find({ text: TOKEN_TEXT })).toBeUndefined()
    expect(state.current?.goalIndex).toBe(0)
  })

  test('the g hotkey cycles [1/N] through every goal and wraps around', async ($, on) => {
    const { state } = fixture(on, {}, GLOBAL_CWD)
    withGoals(state, [G1, G2, G3])
    await $.session.start({ ...START, cwd: GLOBAL_CWD })
    const ui = await $.ui.mount({
      plugin: 'ocx-mod', surface: 'terminal', component: 'AbovePrompt', props: PROMPT_PROPS,
    })
    await ui.press({ key: 'ocx-goal-next' })
    expect(state.current?.goalIndex).toBe(1)
    expect(await ui.find({ text: '▸ repo-beta · plan-4 ' })).not.toBeUndefined()
    expect(await ui.find({ text: '  repo-alpha · plan-3' })).not.toBeUndefined()
    // Only the two active goals cycle, so the second press wraps back to the first.
    await ui.press({ key: 'ocx-goal-next' })
    expect(state.current?.goalIndex).toBe(0)
    expect(await ui.find({ text: '▸ repo-alpha · plan-3' })).not.toBeUndefined()
  })

  test('completed goals sort after open goals', async ($, on) => {
    const { state } = fixture(on, {}, GLOBAL_CWD)
    withGoals(state, [G3, G2])
    await $.session.start({ ...START, cwd: GLOBAL_CWD })
    const ui = await $.ui.mount({
      plugin: 'ocx-mod', surface: 'terminal', component: 'AbovePrompt', props: PROMPT_PROPS,
    })
    // The 100% goal is hidden entirely; only the open goal shows, so there is nothing to cycle.
    expect(await ui.find({ text: '▸ repo-beta · plan-4' })).not.toBeUndefined()
    expect(await ui.find({ text: '▸ repo-gamma · plan-5' })).toBeUndefined()
    expect(await ui.find({ text: '  repo-gamma · plan-5' })).toBeUndefined()
    expect(await ui.find({ text: '100% (4/4)' })).toBeUndefined()
    expect(await ui.find({ key: 'ocx-goal-next' })).toBeUndefined()
  })

  test('/ocx goal next and /ocx goal cycle from the prompt and stay display-only', async ($, on) => {
    const { state } = fixture(on, {}, GLOBAL_CWD)
    withGoals(state, [G1, G2, G3])
    await $.session.start({ ...START, cwd: GLOBAL_CWD })
    const ui = await $.ui.mount({
      plugin: 'ocx-mod', surface: 'terminal', component: 'AbovePrompt', props: PROMPT_PROPS,
    })
    const next = await $.command.run(command('goal next'))
    expect(next.text).toBe(RAIL_2)
    expect(next.isTextDisplayOnly).toBe(true)
    expect(state.current?.goalIndex).toBe(1)
    expect(await ui.find({ text: '▸ repo-beta · plan-4 ' })).not.toBeUndefined()
    const bare = await $.command.run(command('goal'))
    expect(bare.text).toBe(RAIL_3)
    const wrapped = await $.command.run(command('goal next'))
    expect(wrapped.text).toBe(RAIL_1)
    expect(state.current?.goalIndex).toBe(0)
    expect((await $.command.run(command('goal sideways'))).text).toBe('Usage: /ocx goal [next]')
  })

  test('one goal shows no [1/N] prefix and no g button; /ocx goal next is a no-op', async ($, on) => {
    const { state } = fixture(on, {}, GLOBAL_CWD)
    withGoals(state, [G1])
    await $.session.start({ ...START, cwd: GLOBAL_CWD })
    const ui = await $.ui.mount({
      plugin: 'ocx-mod', surface: 'terminal', component: 'AbovePrompt', props: PROMPT_PROPS,
    })
    expect(await ui.find({ text: '▸ repo-alpha · plan-3' })).not.toBeUndefined()
    expect(await ui.find({ text: '40% (2/5)' })).not.toBeUndefined()
    expect(await ui.find({ text: ' · app-planner' })).not.toBeUndefined()
    expect(await ui.find({ key: 'ocx-goal-next' })).toBeUndefined()
    expect(await ui.find({ text: 'g:goal' })).toBeUndefined()
    const result = await $.command.run(command('goal next'))
    expect(result.text).toBe('repo-alpha · plan-3  ▓▓▓░░░░░ 40% (2/5) · owner: app-planner')
    expect(state.current?.goalIndex).toBe(0)
  })

  test('no goals keeps a one-line strip and /ocx goal says so', async ($, on) => {
    const { state } = fixture(on, {}, GLOBAL_CWD)
    state.raw = calmSnapshot()
    await $.session.start({ ...START, cwd: GLOBAL_CWD })
    const ui = await $.ui.mount({
      plugin: 'ocx-mod', surface: 'terminal', component: 'AbovePrompt', props: PROMPT_PROPS,
    })
    expect(await ui.find({ text: CALM_IDLE })).not.toBeUndefined()
    expect(await ui.find({ key: 'ocx-goal-next' })).toBeUndefined()
    expect((await $.command.run(command('goal next'))).text).toBe('No goals in scope.')

    withGoals(state, [G2])
    state.mtimeMs += 1
    await $.command.run(command('sync'))
    expect(await ui.find({ text: CALM_IDLE })).toBeUndefined()
    expect(await ui.find({ text: '▸ repo-beta · plan-4' })).not.toBeUndefined()
  })

  test('urgent strip keeps the jump hotkey and adds o:card, g:goal, and the goal rail without tokens', async ($, on) => {
    // Option 4: no urgent strip and no jump hotkey on the Master card; the g and o buttons carry short labels.
    const { state } = fixture(on, {}, GLOBAL_CWD)
    state.raw = JSON.stringify({
      version: 1, counts: { needs_you: 1 }, telemetry: TELEMETRY, goals: [G1, G2],
      tasks: [attentionTask('task-001', 'needs_you', { herdr_pane_id: 'w1:p2', summary: 'waiting for permission' })],
    })
    await $.session.start({ ...START, cwd: GLOBAL_CWD })
    const ui = await $.ui.mount({
      plugin: 'ocx-mod', surface: 'terminal', component: 'AbovePrompt', props: PROMPT_PROPS,
    })
    expect(await ui.find({ text: ' 1 ACTION ' })).toBeUndefined()
    expect(await ui.find({ text: 'task-001' })).toBeUndefined()
    expect(await ui.find({ key: 'ocx-top-jump' })).toBeUndefined()
    expect((await ui.find({ key: 'ocx-open' }))?.props.hotkey).toBe('o')
    expect((await ui.find({ key: 'ocx-goal-next' }))?.props.hotkey).toBe('g')
    expect(await ui.find({ text: '▸ repo-alpha · plan-3' })).not.toBeUndefined()
    expect(await ui.find({ text: ' · app-planner' })).not.toBeUndefined()
    expect(await ui.find({ text: TOKEN_TEXT })).toBeUndefined()
    await ui.press({ key: 'ocx-goal-next' })
    expect(await ui.find({ text: '▸ repo-beta · plan-4 ' })).not.toBeUndefined()
  })

  test('the expanded card shows the owner on goal rows and keeps token totals', async ($, on) => {
    const { state } = fixture(on, {}, GLOBAL_CWD)
    withGoals(state, [G1, G2])
    await $.session.start({ ...START, cwd: GLOBAL_CWD })
    const ui = await $.ui.mount({
      plugin: 'ocx-mod', surface: 'terminal', component: 'AbovePrompt', props: PROMPT_PROPS,
    })
    await $.command.run(command('open'))
    expect(await ui.find({ text: ' · app-planner' })).not.toBeUndefined()
    expect(await ui.find({ text: '  plan-3 · 2/5 merged' })).not.toBeUndefined()
    expect(await ui.find({ text: '  plan-4 · 1/3 merged' })).toBeUndefined()
    expect(await ui.find({ text: 'GOALS' })).toBeUndefined()
    expect(await ui.find({ text: TOKEN_TEXT })).toBeUndefined()
  })
})

describe('ocx-mod clear and say controls', () => {
  test('clears attention items and sends replies via /ocx clear and /ocx say', async ($, on) => {
    const commandsRun: string[] = []
    on('process.run', (_api, event) => {
      commandsRun.push(JSON.stringify(event))
      return { value: PROCESS_OK }
    })
    const { state } = fixture(on)
    await $.session.start(START)
    const said = await $.command.run(command('say task-001 proceed with migration'))
    expect(said.isTextDisplayOnly).toBe(true)
    expect(said.text).toContain('Sent to task-001')
    expect(commandsRun.some(raw => raw.includes('tell') && raw.includes('proceed with migration'))).toBe(true)

    const cleared = await $.command.run(command('clear task-001'))
    expect(cleared.isTextDisplayOnly).toBe(true)
    expect(cleared.text).toBe('Cleared task-001.')
    expect(state.current?.dismissedKeys?.['repo-alpha:task-001']).toBeDefined()
    expect(commandsRun.some(raw => raw.includes('dismiss') && raw.includes('task-001'))).toBe(true)
  })
})

const ATTENTION_NOW = Date.parse('2026-12-04T12:00:00Z')
const RECENT = '2026-12-04T11:00:00Z'
const OLD = '2026-12-01T12:00:00Z'

function attentionTask(taskId: string, state: OcxTask['state'] = 'needs_you', overrides: Partial<OcxTask> = {}): OcxTask {
  return { task_id: taskId, project: 'repo-alpha', state, ...overrides }
}

describe('ocx-mod attention filtering', () => {
  for (const summary of ['executor session ended', 'executor session closed', 'Session Ended', 'status: session closed.']) {
    for (const state of ['needs_you', 'running', 'ready_to_merge'] as const) {
      test(`${state} with ${summary} is closed despite a pane and recent event`, () => {
        const task = attentionTask('closed', state, { summary, herdr_pane_id: 'w1:p21', last_event_at: RECENT })
        expect(isClosedOrIdleNoise(task)).toBe(true)
        expect(selectAttentionTasks([task], ATTENTION_NOW)).toEqual({ urgent: [], liveRunning: 0, readyCount: 0 })
        expect(diffToasts({}, [task], true).toasts).toEqual([])
      })
    }
  }

  for (const state of ['needs_you', 'ready_to_merge'] as const) {
    test(`${state} with closed Herdr state and a transient summary stays quiet`, () => {
      const task = attentionTask('closed', state, {
        herdr_state: 'closed', summary: state === 'needs_you' ? 'waiting for permission' : 'executor turn finished',
        herdr_pane_id: 'w1:p21', last_event_at: RECENT,
      })
      expect(isClosedOrIdleNoise(task)).toBe(true)
      expect(selectAttentionTasks([task], ATTENTION_NOW)).toEqual({ urgent: [], liveRunning: 0, readyCount: 0 })
      expect(diffToasts({}, [task], true).toasts).toEqual([])
    })
  }

  for (const herdr_state of ['closed', 'working', null]) {
    test(`restarted running task counts live despite ${herdr_state} Herdr metadata`, () => {
      const task = attentionTask('restarted', 'running', {
        herdr_state, summary: 'launched on claude (subprocess)', herdr_pane_id: 'w1:p21', last_event_at: RECENT,
      })
      expect(isClosedOrIdleNoise(task)).toBe(false)
      expect(selectAttentionTasks([task], ATTENTION_NOW)).toEqual({ urgent: [], liveRunning: 1, readyCount: 0 })
      expect(selectFreshTasks([task], ATTENTION_NOW).active).toEqual([task])
    })
  }

  for (const herdr_state of ['closed', 'done', null]) {
    test(`review approval counts ready despite ${herdr_state} Herdr metadata`, () => {
      const task = attentionTask('approved', 'ready_to_merge', {
        herdr_state, summary: 'R1 approve', herdr_pane_id: 'w1:p21', last_event_at: RECENT,
      })
      expect(isClosedOrIdleNoise(task)).toBe(false)
      expect(selectAttentionTasks([task], ATTENTION_NOW)).toEqual({ urgent: [], liveRunning: 0, readyCount: 1 })
      expect(selectFreshTasks([task], ATTENTION_NOW).active).toEqual([task])
    })
  }

  for (const summary of ['Stage 1 failed: acceptance', 'executor session crashed', 'executor session error',
    'executor session ended', 'session closed', 'executor idle', '']) {
    test(`closed failed task remains urgent: ${summary || 'no summary'}`, () => {
      const task = attentionTask('failed', 'failed', {
        summary, herdr_state: 'closed', herdr_pane_id: 'w1:p21', last_event_at: RECENT,
      })
      expect(isClosedOrIdleNoise(task)).toBe(false)
      expect(selectAttentionTasks([task], ATTENTION_NOW)).toEqual({ urgent: [task], liveRunning: 0, readyCount: 0 })
      expect(diffToasts({}, [task], true).toasts).toEqual(['ocx | failed failed'])
    })
  }

  for (const [summary, review_rounds] of [
    ['budget cap hit', 0], ['Round 3 cap hit', 3], ['', 3], ['Stage 2 requires a decision', 0], ['Tier C approval required', 0],
  ] as const) {
    test(`closed pipeline escalation remains urgent: ${summary || 'no summary'} (R${review_rounds})`, () => {
      const task = attentionTask('pipeline', 'needs_you', {
        summary, review_rounds, herdr_state: 'closed', herdr_pane_id: 'w1:p21', last_event_at: RECENT,
      })
      expect(isClosedOrIdleNoise(task)).toBe(false)
      expect(selectAttentionTasks([task], ATTENTION_NOW)).toEqual({ urgent: [task], liveRunning: 0, readyCount: 0 })
      expect(diffToasts({}, [task], true).toasts).toEqual(['ocx | pipeline needs you'])
    })
  }

  for (const summary of ['', 'waiting for permission', 'waiting for answer', 'waiting for your answer',
    'executor blocked', 'blocked in herdr']) {
    test(`closed interactive prompt clears: ${summary || 'no summary'}`, () => {
      const task = attentionTask('prompt', 'needs_you', {
        summary, herdr_state: 'closed', herdr_pane_id: 'w1:p21', last_event_at: RECENT,
      })
      expect(isClosedOrIdleNoise(task)).toBe(true)
      expect(selectAttentionTasks([task], ATTENTION_NOW)).toEqual({ urgent: [], liveRunning: 0, readyCount: 0 })
      expect(diffToasts({}, [task], true).toasts).toEqual([])
    })
  }

  test('closed alerts expire and cannot steal ownership of a reused pane', () => {
    for (const task of [
      attentionTask('failed', 'failed', { herdr_state: 'closed', summary: 'Stage 1 failed: acceptance' }),
      attentionTask('ended-failed', 'failed', { summary: 'executor session ended' }),
      attentionTask('pipeline', 'needs_you', { herdr_state: 'closed', summary: 'Round 3 cap hit', review_rounds: 3 }),
    ]) {
      const stale = { ...task, herdr_pane_id: 'w1:p21', last_event_at: OLD }
      expect(selectAttentionTasks([stale], ATTENTION_NOW)).toEqual({ urgent: [], liveRunning: 0, readyCount: 0 })
      expect(selectFreshTasks([stale], ATTENTION_NOW)).toEqual({ active: [], staleCount: 1 })
      const fresh = { ...stale, last_event_at: RECENT }
      const owner = attentionTask('owner', 'running', { herdr_pane_id: 'w1:p21', last_event_at: OLD })
      for (const tasks of [[fresh, owner], [owner, fresh]]) {
        expect(selectAttentionTasks(tasks, ATTENTION_NOW)).toEqual({ urgent: [fresh], liveRunning: 1, readyCount: 0 })
        expect(selectFreshTasks(tasks, ATTENTION_NOW).active).toHaveLength(2)
      }
    }
  })

  test('idle prompt notices are quiet while real questions and failures remain urgent', () => {
    const tasks = [
      attentionTask('idle', 'needs_you', { summary: '  ExEcUtOr IdLe  ', herdr_pane_id: 'w1:p21' }),
      attentionTask('question', 'needs_you', { summary: 'executor idle: may I continue?' }),
      attentionTask('failed', 'failed', { summary: 'executor idle' }),
      attentionTask('finished', 'needs_you', { summary: 'executor turn finished: confirm deployment?' }),
    ]
    expect(selectAttentionTasks(tasks, ATTENTION_NOW).urgent.map(task => task.task_id))
      .toEqual(['question', 'failed', 'finished'])
    expect(diffToasts({}, tasks, true).toasts)
      .toEqual(['ocx | question needs you', 'ocx | failed failed', 'ocx | finished needs you'])
  })

  test('ready tasks count quietly within the ready window or with their own pane', () => {
    const tasks = [
      attentionTask('fresh-ready', 'ready_to_merge', { last_event_at: RECENT }),
      attentionTask('boundary-ready', 'ready_to_merge', { last_event_at: '2026-12-04T06:00:00Z' }),
      attentionTask('old-ready', 'ready_to_merge', { last_event_at: OLD }),
      attentionTask('live-ready', 'ready_to_merge', { last_event_at: OLD, herdr_pane_id: 'w1:p21' }),
      attentionTask('undated-ready', 'ready_to_merge'),
    ]
    expect(selectAttentionTasks(tasks, ATTENTION_NOW)).toEqual({ urgent: [], liveRunning: 0, readyCount: 3 })
    expect(selectAttentionTasks(tasks, ATTENTION_NOW, 0).readyCount).toBe(1)
    expect(diffToasts({}, tasks, true).toasts).toEqual([])
    expect(diffToasts({ '["repo-alpha","fresh-ready"]': 'needs_you' }, tasks, true).toasts).toEqual([])
    expect(formatMasterCalmStrip(1, undefined, 2).statusText).toBe('all clear · 1 live · 2 ready')
    expect(formatMasterCalmStrip(0, undefined, 0).statusText).toBe('all clear · idle')
  })

  test('stale reused panes belong only to the newest unclosed task, regardless of array order', () => {
    const tasks = [
      attentionTask('old-question', 'needs_you', { last_event_at: OLD, herdr_pane_id: 'w1:p21' }),
      attentionTask('old-failed', 'failed', { last_event_at: OLD, herdr_pane_id: 'w1:p21' }),
      attentionTask('old-ready', 'ready_to_merge', { last_event_at: OLD, herdr_pane_id: 'w1:p21' }),
      attentionTask('old-running', 'running', { last_event_at: OLD, herdr_pane_id: 'w1:p21' }),
      attentionTask('owner', 'running', { last_event_at: '2026-12-02T12:00:00Z', herdr_pane_id: 'w1:p21' }),
      attentionTask('newest-closed', 'needs_you', { last_event_at: RECENT, herdr_pane_id: 'w1:p21', herdr_state: 'closed' }),
    ]
    const expected = { urgent: [], liveRunning: 1, readyCount: 0 }
    expect(selectAttentionTasks(tasks, ATTENTION_NOW)).toEqual(expected)
    expect(selectAttentionTasks([...tasks].reverse(), ATTENTION_NOW)).toEqual(expected)
  })

  test('a newer idle prompt still owns its pane so stale questions cannot reclaim it', () => {
    const tasks = [
      attentionTask('old-question', 'needs_you', { last_event_at: OLD, herdr_pane_id: 'w1:p21' }),
      attentionTask('idle', 'needs_you', { last_event_at: RECENT, herdr_pane_id: 'w1:p21', summary: 'executor idle' }),
    ]
    expect(selectAttentionTasks(tasks, ATTENTION_NOW)).toEqual({ urgent: [], liveRunning: 0, readyCount: 0 })
  })

  test('freshness and missing timestamps preserve real questions and failures', () => {
    const tasks = [
      attentionTask('old-question', 'needs_you', { last_event_at: OLD }),
      attentionTask('old-failed', 'failed', { last_event_at: OLD, herdr_pane_id: '   ' }),
      attentionTask('fresh-question', 'needs_you', { last_event_at: RECENT }),
      attentionTask('fresh-failed', 'failed', { last_event_at: '2026-12-03T12:00:00Z' }),
      attentionTask('undated-question'),
      attentionTask('invalid-date', 'failed', { last_event_at: 'invalid' }),
      attentionTask('live-question', 'needs_you', { last_event_at: OLD, herdr_pane_id: 'w1:p22' }),
      attentionTask('undated-running', 'running'),
      attentionTask('fresh-running', 'running', { last_event_at: RECENT }),
    ]
    const selected = selectAttentionTasks(tasks, ATTENTION_NOW)
    expect(selected.urgent.map(task => task.task_id))
      .toEqual(['fresh-question', 'fresh-failed', 'undated-question', 'invalid-date', 'live-question'])
    expect(selected.liveRunning).toBe(1)
  })
})

describe('ocx-mod stale alert regression', () => {
  for (const herdr_state of ['closed', 'done']) {
    test(`restart and review update the strip with ${herdr_state} approval metadata`, async ($, on) => {
      const { state, clock } = fixture(on)
      const task = attentionTask('restarted', 'ready_to_merge', {
        herdr_state: 'closed', summary: 'executor session ended', herdr_pane_id: null,
        last_event_at: new Date().toISOString(),
      })
      state.raw = JSON.stringify({ version: 1, counts: { ready_to_merge: 1 }, tasks: [task] })
      await $.session.start(START)
      const ui = await $.ui.mount({
        plugin: 'ocx-mod', surface: 'terminal', component: 'AbovePrompt', props: PROMPT_PROPS,
      })
      expect(await ui.find({ text: CALM_IDLE })).not.toBeUndefined()
      const restarted = { ...task, state: 'running', summary: 'launched on claude (subprocess)' }
      state.raw = JSON.stringify({ version: 1, counts: { running: 1 }, tasks: [restarted] })
      state.mtimeMs += 1
      await clock.advance(5_000)
      expect(await ui.find({ text: '● 1 live · ✓ 0 ready · ▲ 0 needs-you' })).toBeUndefined()
      expect(await ui.find({ text: CALM_IDLE })).not.toBeUndefined()
      const approved = { ...task, herdr_state, summary: 'R1 approve' }
      state.raw = JSON.stringify({ version: 1, counts: { ready_to_merge: 1 }, tasks: [approved] })
      state.mtimeMs += 1
      await clock.advance(5_000)
      expect(await ui.find({ text: '● idle · ✓ 1 ready · ▲ 0 needs-you' })).toBeUndefined()
      expect(await ui.find({ text: CALM_IDLE })).not.toBeUndefined()
      expect(state.toasts).toEqual([])
    })
  }

  test('idle and eleven ready tasks stay quiet on startup and refresh', async ($, on) => {
    const { state, clock } = fixture(on)
    const tasks = [
      attentionTask('idle', 'needs_you', { summary: 'executor idle', herdr_pane_id: 'w1:p21' }),
      ...Array.from({ length: 11 }, (_, index) => attentionTask(`ready-${index}`, 'ready_to_merge', {
        herdr_pane_id: `w1:p${index}`,
      })),
    ]
    state.raw = JSON.stringify({ version: 1, counts: { needs_you: 1, ready_to_merge: 11 }, tasks })
    await $.session.start(START)
    const ui = await $.ui.mount({
      plugin: 'ocx-mod', surface: 'terminal', component: 'AbovePrompt', props: PROMPT_PROPS,
    })
    expect(await ui.find({ text: '● idle · ✓ 11 ready · ▲ 0 needs-you' })).toBeUndefined()
    expect(await ui.find({ text: CALM_IDLE })).not.toBeUndefined()
    expect(await ui.find({ text: ' 12 ACTION ' })).toBeUndefined()
    expect(await ui.find({ key: 'ocx-top-jump' })).toBeUndefined()
    state.mtimeMs += 1
    await clock.advance(5_000)
    expect(state.toasts).toEqual([])
    await $.command.run(command('open'))
    expect(await ui.find({ key: 'ocx-clear-all' })).toBeUndefined()
    expect(await ui.find({ key: 'row-repo-alpha:idle' })).toBeUndefined()
    expect(await ui.find({ key: 'row-repo-alpha:ready-0' })).toBeUndefined()
    expect(await ui.find({ key: 'ocx-refresh' })).toBeUndefined()
  })

  for (const closed of [
    { herdr_state: 'closed', summary: 'waiting for permission' },
    { herdr_state: 'closed' }, { summary: 'executor session ended' }, { summary: 'session closed' },
  ]) {
    test(`closed session auto-clears its old alert: ${JSON.stringify(closed)}`, async ($, on) => {
      const { state, clock } = fixture(on)
      await $.session.start(START)
      const ui = await $.ui.mount({
        plugin: 'ocx-mod', surface: 'terminal', component: 'AbovePrompt', props: PROMPT_PROPS,
      })
      expect(await ui.find({ text: ' 1 ACTION ' })).toBeUndefined()
      expect(await ui.find({ text: CALM_IDLE })).not.toBeUndefined()
      state.raw = JSON.stringify({
        version: 1, counts: { needs_you: 1 },
        tasks: [attentionTask('task-001', 'needs_you', { herdr_pane_id: 'w1:p21', ...closed })],
      })
      state.mtimeMs += 1
      await clock.advance(5_000)
      expect(await ui.find({ text: ' 1 ACTION ' })).toBeUndefined()
      expect(await ui.find({ text: CALM_IDLE })).not.toBeUndefined()
      expect(state.toasts).toEqual([])
    })
  }

  for (const [taskState, summary, review_rounds] of [
    ['failed', 'Stage 1 failed: acceptance', 0],
    ['needs_you', 'budget cap hit', 0],
    ['needs_you', 'Round 3 cap hit', 3],
  ] as const) {
    test(`closed ${taskState} alerts, stays visible, and can be dismissed: ${summary}`, async ($, on) => {
      on('process.run', () => ({ value: PROCESS_OK }))
      const { state, clock } = fixture(on)
      state.raw = calmSnapshot()
      await $.session.start(START)
      const task = attentionTask('closed-alert', taskState, {
        summary, review_rounds, herdr_state: 'closed', herdr_pane_id: 'w1:p21',
        last_event_at: new Date().toISOString(),
      })
      state.raw = JSON.stringify({ version: 1, counts: { [taskState]: 1 }, tasks: [task] })
      state.mtimeMs += 1
      await clock.advance(5_000)
      const ui = await $.ui.mount({
        plugin: 'ocx-mod', surface: 'terminal', component: 'AbovePrompt', props: PROMPT_PROPS,
      })
      expect(await ui.find({ text: ' 1 ACTION ' })).toBeUndefined()
      expect(await ui.find({ text: 'closed-alert' })).toBeUndefined()
      expect(state.toasts).toEqual([`ocx | closed-alert ${taskState === 'failed' ? 'failed' : 'needs you'}`])
      state.mtimeMs += 1
      await clock.advance(5_000)
      expect(state.toasts).toHaveLength(1)
      await $.command.run(command('clear closed-alert'))
      expect(await ui.find({ text: CALM_IDLE })).not.toBeUndefined()
      expect(await ui.find({ text: ' 1 ACTION ' })).toBeUndefined()
      const toastCount = state.toasts.length
      state.mtimeMs += 1
      await clock.advance(5_000)
      expect(await ui.find({ text: CALM_IDLE })).not.toBeUndefined()
      expect(state.toasts).toHaveLength(toastCount)
    })
  }

  for (const clearCommand of ['clear owner', 'clear all', 'external archival']) {
    test(`reused panes never revive stale alerts after ${clearCommand} removes the owner`, async ($, on) => {
      on('process.run', () => ({ value: PROCESS_OK }))
      const { state, clock } = fixture(on)
      state.raw = calmSnapshot()
      await $.session.start(START)
      const tasks = [
        attentionTask('old-question', 'needs_you', { last_event_at: '2000-01-01T00:00:00Z', herdr_pane_id: 'w1:p21' }),
        attentionTask('owner', 'needs_you', {
          last_event_at: new Date().toISOString(), herdr_pane_id: 'w1:p21', worktree: '/tmp/removed-worktree',
        }),
      ]
      state.raw = JSON.stringify({ version: 1, counts: { needs_you: 2 }, tasks })
      state.mtimeMs += 1
      await clock.advance(5_000)
      const ui = await $.ui.mount({
        plugin: 'ocx-mod', surface: 'terminal', component: 'AbovePrompt', props: PROMPT_PROPS,
      })
      expect(await ui.find({ text: ' 1 ACTION ' })).toBeUndefined()
      expect(await ui.find({ text: 'owner' })).toBeUndefined()
      expect(state.toasts).toEqual(['ocx | owner needs you'])
      if (clearCommand !== 'external archival') {
        await $.command.run(command(clearCommand))
        expect(await ui.find({ text: CALM_IDLE })).not.toBeUndefined()
      }
      const toastCount = state.toasts.length
      state.raw = JSON.stringify({ version: 1, counts: { needs_you: 1 }, tasks: [tasks[0]] })
      state.mtimeMs += 1
      await clock.advance(5_000)
      expect(state.current?.snapshot?.tasks.map(task => task.task_id)).toEqual(['old-question'])
      expect(state.current?.paneOwners?.['w1:p21']?.key).toBe('repo-alpha:owner')
      expect(selectAttentionTasks(state.current!.snapshot!.tasks, undefined, 6, state.current?.paneOwners).urgent).toEqual([])
      expect(selectFreshTasks(state.current!.snapshot!.tasks, undefined, 24, state.current?.paneOwners).active).toEqual([])
      expect(await ui.find({ text: CALM_IDLE })).not.toBeUndefined()
      expect(await ui.find({ text: 'old-question' })).toBeUndefined()
      expect(state.toasts).toHaveLength(toastCount)
      expect(state.toasts.some(message => message.includes('old-question'))).toBe(false)
      expect((await $.command.run(command('clear all'))).text).toBe('Nothing to clear.')
    })
  }

  for (const clearCommand of ['clear owner', 'clear all']) {
    test(`${clearCommand} remembers a closed owner with no timestamp`, async ($, on) => {
      on('process.run', () => ({ value: PROCESS_OK }))
      const { state, clock } = fixture(on)
      const owner = attentionTask('owner', 'needs_you', {
        last_event_at: null, herdr_pane_id: 'w1:p21', herdr_state: 'closed', summary: 'budget cap hit',
      })
      state.raw = JSON.stringify({ version: 1, counts: { needs_you: 1 }, tasks: [owner] })
      await $.session.start(START)
      expect(state.current?.paneOwners?.['w1:p21']).toBeUndefined()
      await $.command.run(command(clearCommand))
      expect(state.current?.paneOwners?.['w1:p21']?.key).toBe('repo-alpha:owner')
      expect(Number.isFinite(state.current?.paneOwners?.['w1:p21']?.epochMs)).toBe(true)
      const stale = attentionTask('old-question', 'needs_you', {
        last_event_at: '2000-01-01T00:00:00Z', herdr_pane_id: 'w1:p21',
      })
      state.raw = JSON.stringify({ version: 1, counts: { needs_you: 1 }, tasks: [stale] })
      const toastCount = state.toasts.length
      state.mtimeMs += 1
      await clock.advance(5_000)
      const ui = await $.ui.mount({
        plugin: 'ocx-mod', surface: 'terminal', component: 'AbovePrompt', props: PROMPT_PROPS,
      })
      expect(await ui.find({ text: CALM_IDLE })).not.toBeUndefined()
      expect(state.toasts).toHaveLength(toastCount)
      expect((await $.command.run(command('clear all'))).text).toBe('Nothing to clear.')
    })
  }
})

describe('ocx-mod workspace profile state resolution', () => {
  const HOME = '/home/tester'
  const REGISTRY = '/home/tester/.config/pitloop/profiles.toml'
  const REGISTRY_TOML = [
    '# registry',
    'default_profile = "fallback"',
    '',
    '[profiles.work]',
    'match_paths = ["~/ws/work", "/srv/work"]  # trailing comment',
    '',
    '[profiles.deep]',
    'match_paths = [',
    '  "~/ws/work/deep",',
    ']',
    '',
    '[profiles.prefix]',
    'match_paths = ["/a/b"]',
    '',
    '[profiles.custom]',
    'roots = ["~/ws/custom"]',
    'state_path = "~/custom/state.json"',
    '',
    '[profiles.dated]',
    'roots = ["~/ws/dated"]',
    'data_dir = "~/data/dated/"',
    '',
    '[profiles.fallback]',
    'match_paths = []',
    '',
  ].join('\n')

  async function resolved(
    on: On, environment: Record<string, string>, cwd: string, registry: string | null = REGISTRY_TOML,
  ): Promise<{ statePath: string | null, registryReads: string[] }> {
    mock.env(on, { HOME, OCX_ROLE: 'master', ...environment })
    mock.clock(on)
    let statePath: string | null = null
    const registryReads: string[] = []
    on('session.cwd', () => ({ value: cwd }))
    on('session.start', (_api, event) => ({ cwd: event.cwd }))
    on('command.register', (_api, event) => ({ value: { command: event.name } }))
    on('fs.read', (_api, event) => {
      if (event.path.endsWith('profiles.toml')) {
        registryReads.push(event.path)
        return registry === null ? { deny: 'missing registry' } : { value: registry }
      }
      return { deny: 'no state file' }
    })
    on('fs.stat', () => ({ deny: 'no state file' }))
    on('state.set', { plugin: 'ocx-mod', key: 'view' }, (_api, event, next) => {
      statePath = event.value.statePath
      return next(event)
    })
    return { get statePath() { return statePath }, registryReads }
  }

  test('cwd inside a profile root resolves that profile default state path', async ($, on) => {
    const out = await resolved(on, {}, '/home/tester/ws/work/repo')
    await $.session.start({ ...START, cwd: '/home/tester/ws/work/repo' })
    expect(out.statePath).toBe(`${HOME}/.local/share/pitloop/profiles/work/state.json`)
    expect(out.registryReads).toEqual([REGISTRY])
  })

  test('longest matching root wins', async ($, on) => {
    const out = await resolved(on, {}, '/home/tester/ws/work/deep/repo')
    await $.session.start({ ...START, cwd: '/home/tester/ws/work/deep/repo' })
    expect(out.statePath).toBe(`${HOME}/.local/share/pitloop/profiles/deep/state.json`)
  })

  test('root boundary: /a/b matches /a/b and /a/b/c but never /a/b2', async ($, on) => {
    for (const [cwd, expected] of [
      ['/a/b', 'prefix'], ['/a/b/c', 'prefix'], ['/a/b2', 'fallback'], ['/a/b2/c', 'fallback'],
    ] as const) {
      const out = await resolved(on, {}, cwd)
      await $.session.start({ ...START, cwd })
      expect(out.statePath).toBe(`${HOME}/.local/share/pitloop/profiles/${expected}/state.json`)
    }
  })

  test('PITLOOP_PROFILE overrides cwd matching; unknown names fall back to cwd matching', async ($, on) => {
    const forced = await resolved(on, { PITLOOP_PROFILE: 'prefix' }, '/home/tester/ws/work/repo')
    await $.session.start({ ...START, cwd: '/home/tester/ws/work/repo' })
    expect(forced.statePath).toBe(`${HOME}/.local/share/pitloop/profiles/prefix/state.json`)
    const unknown = await resolved(on, { PITLOOP_PROFILE: 'nope' }, '/home/tester/ws/work/repo')
    await $.session.start({ ...START, cwd: '/home/tester/ws/work/repo' })
    expect(unknown.statePath).toBe(`${HOME}/.local/share/pitloop/profiles/work/state.json`)
  })

  test('explicit state_path and data_dir are honored with tilde expansion', async ($, on) => {
    const custom = await resolved(on, {}, '/home/tester/ws/custom/repo')
    await $.session.start({ ...START, cwd: '/home/tester/ws/custom/repo' })
    expect(custom.statePath).toBe('/home/tester/custom/state.json')
    const dated = await resolved(on, {}, '/home/tester/ws/dated')
    await $.session.start({ ...START, cwd: '/home/tester/ws/dated' })
    expect(dated.statePath).toBe('/home/tester/data/dated/state.json')
  })

  test('top-level default applies only when no root matches', async ($, on) => {
    const out = await resolved(on, {}, '/elsewhere')
    await $.session.start({ ...START, cwd: '/elsewhere' })
    expect(out.statePath).toBe(`${HOME}/.local/share/pitloop/profiles/fallback/state.json`)
  })

  test('PITLOOP_PROFILES_PATH selects the registry file', async ($, on) => {
    const out = await resolved(on, { PITLOOP_PROFILES_PATH: '~/alt/profiles.toml' }, '/home/tester/ws/work/repo')
    await $.session.start({ ...START, cwd: '/home/tester/ws/work/repo' })
    expect(out.registryReads).toEqual(['/home/tester/alt/profiles.toml'])
    expect(out.statePath).toBe(`${HOME}/.local/share/pitloop/profiles/work/state.json`)
  })

  test('missing or unreadable registry falls back to the legacy ocx state path', async ($, on) => {
    const out = await resolved(on, {}, '/home/tester/ws/work/repo', null)
    await $.session.start({ ...START, cwd: '/home/tester/ws/work/repo' })
    expect(out.statePath).toBe(`${HOME}/.local/share/ocx/state.json`)
  })

  test('registry with no matching profile and no default falls back to the legacy path', async ($, on) => {
    const out = await resolved(on, {}, '/elsewhere', '[profiles.work]\nmatch_paths = ["/srv/work"]\n')
    await $.session.start({ ...START, cwd: '/elsewhere' })
    expect(out.statePath).toBe(`${HOME}/.local/share/ocx/state.json`)
  })

  test('OCX_STATE_PATH beats every profile and never reads the registry', async ($, on) => {
    const out = await resolved(
      on, { OCX_STATE_PATH: TEST_STATE_PATH, PITLOOP_PROFILE: 'work' }, '/home/tester/ws/work/repo',
    )
    await $.session.start({ ...START, cwd: '/home/tester/ws/work/repo' })
    expect(out.statePath).toBe(TEST_STATE_PATH)
    expect(out.registryReads).toEqual([])
  })
  for (const [profile, cwd, badge] of [
    ['work', '/home/tester/ws/work/repo', '· work'],
    ['personal', '/home/tester/ws/personal/repo', '· personal'],
  ] as const) {
    test(`the strip badge names the resolved ${profile} profile`, async ($, on) => {
      const registry = `[profiles.${profile}]\nmatch_paths = ["~/ws/${profile}"]\n`
      const out = await resolved(on, {}, cwd, registry)
      await $.session.start({ ...START, cwd })
      const ui = await $.ui.mount({
        plugin: 'ocx-mod', surface: 'terminal', component: 'AbovePrompt', props: PROMPT_PROPS,
      })
      expect(out.statePath).toBe(`${HOME}/.local/share/pitloop/profiles/${profile}/state.json`)
      expect(await ui.find({ text: 'PITLOOP' })).not.toBeUndefined()
      expect(await ui.find({ text: badge })).not.toBeUndefined()
    })
  }

  test('the strip badge is plain PITLOOP when no profile matched (legacy path)', async ($, on) => {
    await resolved(on, {}, '/home/tester/ws/work/repo', null)
    await $.session.start({ ...START, cwd: '/home/tester/ws/work/repo' })
    const ui = await $.ui.mount({
      plugin: 'ocx-mod', surface: 'terminal', component: 'AbovePrompt', props: PROMPT_PROPS,
    })
    expect(await ui.find({ text: 'PITLOOP' })).not.toBeUndefined()
    expect(await ui.find({ text: '· work' })).toBeUndefined()
  })
})

describe('ocx-mod Option 4 planner waits', () => {
  const waitRow = (pane_id: string, planner_name: string, extra = {}) => ({
    pane_id, session: null, planner_name, project: null, harness: 'claude',
    reason: 'waiting for your answer', updated_at: new Date().toISOString(), ...extra,
  })

  test('waiting planners show an amber summary and focus buttons, minus the session own pane', async ($, on) => {
    const commandsRun: string[][] = []
    on('process.run', (_api, event) => {
      commandsRun.push([...event.argv])
      return { value: PROCESS_OK }
    })
    const { state } = fixture(on, { HERDR_PANE_ID: 'w9:p9' }, GLOBAL_CWD)
    state.raw = JSON.stringify({
      version: 1, counts: {}, tasks: [], goals: [OPEN_GOAL],
      planner_waits: [
        waitRow('w2:p2', 'billing-api-planner', { session: 'work-s1' }),
        waitRow('w9:p9', 'self-planner'),
        waitRow('w3:p1', 'Atlas-planner', { reason: 'permission prompt' }),
      ],
    })
    await $.session.start({ ...START, cwd: GLOBAL_CWD })
    const ui = await $.ui.mount({
      plugin: 'ocx-mod', surface: 'terminal', component: 'AbovePrompt', props: PROMPT_PROPS,
    })
    expect(await ui.find({ text: '▲ 2 planners waiting' })).not.toBeUndefined()
    expect(await ui.find({ text: '▸ billing-api-planner (w2:p2) · waiting for your answer · now' })).not.toBeUndefined()
    expect(await ui.find({ text: '▸ Atlas-planner (w3:p1) · permission prompt · now' })).not.toBeUndefined()
    expect(await ui.find({ text: 'self-planner' })).toBeUndefined()
    const hotkeys = [
      (await ui.find({ key: 'planner-wait-w2:p2' }))?.props.hotkey,
      (await ui.find({ key: 'planner-wait-w3:p1' }))?.props.hotkey,
    ].sort()
    expect(hotkeys).toEqual(['1', '2'])
    // Goals stay visible below the alerts; executor counts and tokens never appear.
    expect(await ui.find({ text: '▸ repo-alpha · plan-3' })).not.toBeUndefined()
    expect(await ui.find({ text: TOKEN_TEXT })).toBeUndefined()

    await ui.press({ key: 'planner-wait-w2:p2' })
    expect(commandsRun.some(argv => argv[0] === 'herdr' && argv.includes('focus') && argv.includes('w2:p2'))).toBe(true)
    // A non-empty session is passed through so cross-session jumps target the right herdr session.
    expect(commandsRun).toContainEqual(['herdr', '--session', 'work-s1', 'agent', 'focus', 'w2:p2'])
  })

  test('four waiting planners count in the header, get three jump buttons, and list the overflow', async ($, on) => {
    const { state } = fixture(on, {}, GLOBAL_CWD)
    state.raw = JSON.stringify({
      version: 1, counts: {}, tasks: [], goals: [OPEN_GOAL],
      planner_waits: ['w1:p1', 'w2:p2', 'w3:p3', 'w4:p4'].map((pane, index) => waitRow(pane, `planner-${index}`, {
        updated_at: new Date(Date.now() - index * 1000).toISOString(),
      })),
    })
    await $.session.start({ ...START, cwd: GLOBAL_CWD })
    const ui = await $.ui.mount({
      plugin: 'ocx-mod', surface: 'terminal', component: 'AbovePrompt', props: PROMPT_PROPS,
    })
    expect(await ui.find({ text: '▲ 4 planners waiting' })).not.toBeUndefined()
    expect(await ui.find({ text: '+1 more waiting' })).not.toBeUndefined()
    for (const [index, pane] of ['w1:p1', 'w2:p2', 'w3:p3'].entries()) {
      expect((await ui.find({ key: `planner-wait-${pane}` }))?.props.hotkey).toBe(String(index + 1))
    }
    expect(await ui.find({ key: 'planner-wait-w4:p4' })).toBeUndefined()
  })

  test('the quiet state keeps the same hairline frame as the busy card', async ($, on) => {
    const { state } = fixture(on, {}, GLOBAL_CWD)
    state.raw = calmSnapshot()
    await $.session.start({ ...START, cwd: GLOBAL_CWD })
    const ui = await $.ui.mount({
      plugin: 'ocx-mod', surface: 'terminal', component: 'AbovePrompt', props: PROMPT_PROPS,
    })
    expect(await ui.find({ text: CALM_IDLE })).not.toBeUndefined()
    const frames = await ui.findAll({ type: 'Box' })
    expect(frames.some(box => box.props.borderStyle === 'round')).toBe(true)
  })

  test('without waiting planners the summary is the quiet active-goal count and no jump buttons render', async ($, on) => {
    const { state } = fixture(on, { HERDR_PANE_ID: 'w9:p9' }, GLOBAL_CWD)
    state.raw = JSON.stringify({
      version: 1, counts: {}, tasks: [], goals: [OPEN_GOAL],
      planner_waits: [waitRow('w9:p9', 'self-planner'), waitRow('w4:p4', 'stale-planner', { updated_at: '2020-01-01T00:00:00Z' })],
    })
    await $.session.start({ ...START, cwd: GLOBAL_CWD })
    const ui = await $.ui.mount({
      plugin: 'ocx-mod', surface: 'terminal', component: 'AbovePrompt', props: PROMPT_PROPS,
    })
    expect(await ui.find({ text: '1 active goal' })).not.toBeUndefined()
    expect(await ui.find({ key: 'planner-wait-w9:p9' })).toBeUndefined()
    expect(await ui.find({ key: 'planner-wait-w4:p4' })).toBeUndefined()
    expect(await ui.find({ text: '▲ 1 planner waiting' })).toBeUndefined()
  })

  test('a waiting planner alone still renders the framed card without goals', async ($, on) => {
    const { state } = fixture(on, {}, GLOBAL_CWD)
    state.raw = JSON.stringify({ version: 1, counts: {}, tasks: [], planner_waits: [waitRow('w2:p2', 'billing-api-planner')] })
    await $.session.start({ ...START, cwd: GLOBAL_CWD })
    const ui = await $.ui.mount({
      plugin: 'ocx-mod', surface: 'terminal', component: 'AbovePrompt', props: PROMPT_PROPS,
    })
    expect(await ui.find({ text: '▲ 1 planner waiting' })).not.toBeUndefined()
    expect(await ui.find({ text: CALM_IDLE })).toBeUndefined()
    expect(await ui.find({ key: 'ocx-open' })).toBeUndefined()
    expect(await ui.find({ key: 'ocx-goal-next' })).toBeUndefined()
  })
})
