import assert from 'node:assert/strict'
import { describe, test } from 'node:test'

import {
  detectScope,
  parseStateJson,
  filterTasksForScope,
  formatCompactLine,
  formatExpandedLines,
  diffToasts,
  selectFreshTasks,
  buildStripModel,
  formatMeter,
  formatAge,
  selectAttentionTasks,
  updatePaneOwners,
  isClosedOrIdleNoise,
  whyAttention,
  formatTokenCompact,
  formatMasterCalmStrip,
  formatGoalCompact,
  formatGoalRows,
  filterGoalsForScope,
  formatGoalRail,
  formatGoalBar,
  sortGoalsForRail,
  formatBrandBadge,
  formatFleetStatus,
  formatThinRail,
  selectActiveGoals,
  formatOption4GoalRows,
  selectPlannerWaits,
  formatPlannerWaitRow,
  formatOption4Status,
  formatOption4GoalDetail,
} from './format.ts'

const GLOBAL = { role: 'global', project: null }
const PROJECT = { role: 'project', project: 'repo-alpha' }
const EXECUTOR = { role: 'executor', project: null }

function task(taskId, state = 'running', overrides = {}) {
  return {
    task_id: taskId,
    project: 'repo-alpha',
    state,
    executor: 'sonnet',
    model: 'claude-sonnet-5-5',
    worktree: '/home/tester/work/repo-alpha-worktrees/task',
    herdr_pane_id: 'w1:p5',
    herdr_agent: 'claude',
    herdr_state: 'working',
    review_rounds: 1,
    last_review_lane: 'gpt',
    last_event_at: '2026-12-01T21:34:45Z',
    elapsed_sec: 240,
    summary: 'running (sonnet) · 1 review',
    ...overrides,
  }
}

function snapshot(tasks = [], overrides = {}) {
  return {
    version: 1,
    updated_at: '2026-12-01T21:45:00Z',
    counts: { needs_you: 0, ready_to_merge: 0, running: tasks.length, failed: 0 },
    tasks,
    ...overrides,
  }
}

describe('detectScope', () => {
  const cases = [
    ['/home/tester/work', GLOBAL],
    ['/', GLOBAL],
    ['', GLOBAL],
    ['/home/tester/projects', { role: 'project', project: null }],
    ['/workspace/projects', { role: 'project', project: null }],
    ['/home/tester/projects/repo-alpha', PROJECT],
    ['/home/tester/projects/repo-alpha/src/hooks', PROJECT],
    ['/home/tester/projects/repo-alpha/', PROJECT],
    ['/home/tester/projects/repo-alpha/projects/nested', PROJECT],
    ['/home/tester/projects/Clones/repo-alpha', PROJECT],
    ['/home/tester/projects/Clones/repo-alpha/src', PROJECT],
    ['/home/tester/projects/Clones', { role: 'project', project: null }],
    ['/home/tester/projects/Clones/', { role: 'project', project: null }],
    ['/home/tester/projects/.claude/worktrees/feature', EXECUTOR],
    ['/home/tester/projects/repo-alpha/.claude/worktrees/task-001/src', EXECUTOR],
    ['/home/tester/projects/repo-alpha-worktrees/task-001', EXECUTOR],
    ['/home/tester/work/repo-alpha-worktrees/task-001', EXECUTOR],
    ['/home/tester/work/.claude/worktrees', EXECUTOR],
    ['/home/tester/projects/repo-alpha-worktrees', EXECUTOR],
    ['/home/tester/projects/repo-alpha-worktrees-extra', { role: 'project', project: 'repo-alpha-worktrees-extra' }],
  ]
  for (const [cwd, expected] of cases) {
    test(JSON.stringify(cwd), () => assert.deepEqual(detectScope(cwd), expected))
  }
})

describe('parseStateJson', () => {
  test('accepts the full v1 contract without changing its fields', () => {
    const expected = snapshot([task('task-001')])
    assert.deepEqual(parseStateJson(JSON.stringify(expected)), expected)
  })

  test('accepts an empty snapshot and optional metadata', () => {
    assert.deepEqual(parseStateJson('{"version":1,"tasks":[],"counts":{}}'), {
      version: 1, tasks: [], counts: {},
    })
  })

  test('accepts minimal tasks and null optional text metadata', () => {
    const expected = snapshot([{
      task_id: 'task-001', project: 'repo-alpha', state: 'running', executor: null, herdr_pane_id: null,
    }])
    assert.deepEqual(parseStateJson(JSON.stringify(expected)), expected)
  })

  test('accepts null elapsed_sec as emitted by Python state.json', () => {
    const parsed = parseStateJson(JSON.stringify({
      version: 1,
      updated_at: '2026-12-01T22:00:00Z',
      counts: { needs_you: 0, ready_to_merge: 1, running: 0, failed: 0 },
      tasks: [
        {
          task_id: 'task-null-elapsed',
          project: 'repo-alpha',
          state: 'ready_to_merge',
          executor: 'sonnet',
          model: 'claude-sonnet',
          worktree: '/tmp/wt',
          herdr_pane_id: null,
          herdr_agent: null,
          herdr_state: null,
          review_rounds: 1,
          last_review_lane: 'gpt',
          last_event_at: '2026-12-01T21:55:00Z',
          elapsed_sec: null,
          summary: 'ready to merge',
        },
      ],
    }))
    assert.ok(parsed)
    assert.equal(parsed.tasks[0].elapsed_sec, null)
  })

  test('accepts every active state and fractional elapsed time', () => {
    const tasks = ['running', 'needs_you', 'failed', 'ready_to_merge']
      .map((state, index) => task('task-' + index, state, { elapsed_sec: 0.5 }))
    assert.equal(parseStateJson(JSON.stringify(snapshot(tasks)))?.tasks.length, 4)
  })

  test('accepts the same task id in different projects', () => {
    const expected = snapshot([
      task('task-001'), task('task-001', 'failed', { project: 'repo-beta' }),
    ])
    assert.deepEqual(parseStateJson(JSON.stringify(expected)), expected)
  })

  const invalidCases = [
    ['invalid JSON', '{'],
    ['null', 'null'],
    ['an array', '[]'],
    ['a primitive', '"snapshot"'],
    ['missing version', { tasks: [], counts: {} }],
    ['the wrong version', snapshot([], { version: 2 })],
    ['a string version', snapshot([], { version: '1' })],
    ['missing tasks', { version: 1, counts: {} }],
    ['non-array tasks', snapshot([], { tasks: {} })],
    ['missing counts', { version: 1, tasks: [] }],
    ['null counts', snapshot([], { counts: null })],
    ['array counts', snapshot([], { counts: [] })],
    ['string counts', snapshot([], { counts: 'running' })],
    ['negative counts', snapshot([], { counts: { running: -1 } })],
    ['fractional counts', snapshot([], { counts: { running: 1.5 } })],
    ['string counts values', snapshot([], { counts: { running: '1' } })],
    ['null counts values', snapshot([], { counts: { running: null } })],
    ['unsafe counts', snapshot([], { counts: { running: Number.MAX_SAFE_INTEGER + 1 } })],
    ['a non-text timestamp', snapshot([], { updated_at: 123 })],
    ['a null task', snapshot([null])],
    ['a primitive task', snapshot(['task-001'])],
    ['a missing task id', snapshot([{ project: 'repo-alpha', state: 'running' }])],
    ['an empty task id', snapshot([task(' ')])],
    ['a non-text task id', snapshot([task(42)])],
    ['an empty project', snapshot([task('task-001', 'running', { project: '' })])],
    ['a non-text project', snapshot([task('task-001', 'running', { project: null })])],
    ['an unknown state', snapshot([task('task-001', 'archived')])],
    ['a non-text state', snapshot([task('task-001', null)])],
    ['a non-text executor', snapshot([task('task-001', 'running', { executor: {} })])],
    ['a non-text pane id', snapshot([task('task-001', 'running', { herdr_pane_id: 5 })])],
    ['negative reviews', snapshot([task('task-001', 'running', { review_rounds: -1 })])],
    ['fractional reviews', snapshot([task('task-001', 'running', { review_rounds: 0.5 })])],
    ['null reviews', snapshot([task('task-001', 'running', { review_rounds: null })])],
    ['negative elapsed time', snapshot([task('task-001', 'running', { elapsed_sec: -1 })])],
    ['non-numeric elapsed time', snapshot([task('task-001', 'running', { elapsed_sec: '10' })])],
  ]
  for (const [name, value] of invalidCases) {
    test('rejects ' + name, () => {
      assert.equal(parseStateJson(typeof value === 'string' ? value : JSON.stringify(value)), null)
    })
  }
})

describe('filterTasksForScope', () => {
  const tasks = [
    task('task-001'),
    task('task-002', 'needs_you', { project: 'repo-beta' }),
    task('task-003', 'running', { project: 'repo-alpha-extra' }),
  ]

  test('hides all executor tasks', () => {
    assert.deepEqual(filterTasksForScope(snapshot(tasks), EXECUTOR), [])
  })

  test('matches the project exactly', () => {
    assert.deepEqual(filterTasksForScope(snapshot(tasks), PROJECT), [tasks[0]])
  })

  test('returns all tasks for the global planner', () => {
    assert.deepEqual(filterTasksForScope(snapshot(tasks), GLOBAL), tasks)
  })

  test('returns no tasks for an unknown project', () => {
    assert.deepEqual(filterTasksForScope(snapshot(tasks), { role: 'project', project: 'missing' }), [])
  })

  test('does not change the snapshot', () => {
    const original = snapshot(tasks)
    const before = structuredClone(original)
    filterTasksForScope(original, PROJECT)
    assert.deepEqual(original, before)
  })
})

describe('formatCompactLine', () => {
  test('hides executor panes even when tasks are active', () => {
    assert.equal(formatCompactLine([task('task-001')], EXECUTOR), null)
  })

  test('stays invisible when idle in either planner scope', () => {
    assert.equal(formatCompactLine([], GLOBAL), null)
    assert.equal(formatCompactLine([], PROJECT), null)
  })

  test('shows a crisp global line with attention task ids', () => {
    const tasks = [
      task('task-001', 'needs_you'), task('task-002', 'ready_to_merge'),
      task('task-003'), task('task-004'),
    ]
    assert.equal(formatCompactLine(tasks, GLOBAL),
      'ocx | 2 running | 1 needs you: task-001 | 1 ready: task-002  (/ocx)')
  })

  test('shows the project name for a project planner', () => {
    assert.equal(formatCompactLine([task('task-002', 'ready_to_merge'), task('task-003')], PROJECT),
      'ocx [repo-alpha] | 1 running | 1 ready: task-002  (/ocx)')
  })

  test('includes failures and all attention ids', () => {
    const line = formatCompactLine([
      task('task-001', 'failed'), task('task-002', 'needs_you'), task('task-003', 'needs_you'),
    ], GLOBAL)
    assert.equal(line, 'ocx | 2 needs you: task-002, task-003 | 1 failed: task-001  (/ocx)')
  })

  test('uses counts from the given tasks', () => {
    assert.equal(formatCompactLine([task('task-001')], GLOBAL), 'ocx | 1 running  (/ocx)')
  })

  test('truncates at the default width without newlines', () => {
    const line = formatCompactLine([task('task-' + 'x'.repeat(200), 'failed')], GLOBAL)
    assert.ok(line.length <= 110)
    assert.ok(line.endsWith('...'))
    assert.ok(!line.includes('\n'))
  })

  test('honors custom and tiny width budgets', () => {
    for (const width of [0, 1, 2, 3, 4, 17, 50]) {
      const line = formatCompactLine([task('task-' + 'x'.repeat(200), 'failed')], GLOBAL, width)
      assert.ok(line.length <= width)
      assert.ok(width < 3 ? line === '.'.repeat(width) : line.endsWith('...'))
    }
  })

  test('normalizes negative, fractional, and non-finite widths', () => {
    const tasks = [task('task-001', 'failed')]
    assert.equal(formatCompactLine(tasks, GLOBAL, -5), '')
    assert.equal(formatCompactLine(tasks, GLOBAL, 5.9), 'oc...')
    assert.equal(formatCompactLine(tasks, GLOBAL, NaN), formatCompactLine(tasks, GLOBAL))
    assert.equal(formatCompactLine(tasks, GLOBAL, Infinity), formatCompactLine(tasks, GLOBAL))
  })

  test('cleans task and scope text into a single line', () => {
    const line = formatCompactLine([task('task-\n001\t', 'failed')], {
      role: 'project', project: 'repo\r\nalpha',
    })
    assert.ok(!/[\r\n\t]/.test(line))
    assert.ok(line.includes('ocx [repo alpha]'))
    assert.ok(line.includes('task- 001'))
  })

  test('does not split Unicode surrogate pairs when truncating', () => {
    const line = formatCompactLine([task('😀'.repeat(100), 'failed')], GLOBAL, 34)
    assert.ok(Array.from(line).length <= 34)
    assert.ok(line.endsWith('...'))
    assert.equal(line.isWellFormed(), true)
  })
})

describe('formatExpandedLines', () => {
  test('hides executor panes even when expanded', () => {
    assert.deepEqual(formatExpandedLines([task('task-001')], EXECUTOR), [])
  })

  test('groups states by attention priority', () => {
    const lines = formatExpandedLines([
      task('task-running'), task('task-ready', 'ready_to_merge'),
      task('task-failed', 'failed'), task('task-needs', 'needs_you'),
    ], GLOBAL, 20)
    assert.deepEqual(lines.filter(line => line.tone === 'header').map(line => line.text), [
      'NEEDS YOU (1)', 'FAILED (1)', 'READY TO MERGE (1)', 'RUNNING (1)',
    ])
    assert.deepEqual(lines.filter(line => !['header', 'dim'].includes(line.tone)).map(line => line.tone),
      ['needs_you', 'failed', 'ready', 'running'])
  })

  test('includes project, executor, review count, and pane in global task rows', () => {
    const lines = formatExpandedLines([task('task-001', 'needs_you')], GLOBAL)
    assert.equal(lines[1].text, 'task-001 · repo-alpha · sonnet · 1 review · pane w1:p5')
    assert.equal(lines[1].tone, 'needs_you')
  })

  test('omits the project from scoped task rows', () => {
    const lines = formatExpandedLines([task('task-001')], PROJECT)
    assert.equal(lines[1].text, 'task-001 · sonnet · 1 review · pane w1:p5')
  })

  test('handles absent optional fields and plural review counts', () => {
    const minimal = { task_id: 'task-001', project: 'repo-alpha', state: 'running' }
    const lines = formatExpandedLines([minimal], GLOBAL)
    assert.equal(lines[1].text, 'task-001 · repo-alpha · unknown executor · 0 reviews')
    assert.ok(!lines[1].text.includes('pane'))
    assert.ok(formatExpandedLines([task('task-002', 'running', { review_rounds: 3 })], GLOBAL)[1].text.includes('3 reviews'))
  })

  test('caps all lines including the footer and reports hidden tasks', () => {
    const tasks = Array.from({ length: 12 }, (_, index) => task('task-' + index))
    const lines = formatExpandedLines(tasks, GLOBAL)
    assert.equal(lines.length, 8)
    assert.equal(lines.at(-1).text, '+6 more · /ocx to collapse · ocx jump <id>')
    assert.equal(lines.at(-1).tone, 'dim')
  })

  test('never leaves an empty group header at the cap', () => {
    const lines = formatExpandedLines([
      task('task-001', 'needs_you'), task('task-002', 'failed'),
    ], GLOBAL, 4)
    assert.equal(lines.at(-2).tone, 'needs_you')
    assert.ok(lines.at(-1).text.startsWith('+1 more'))
  })

  test('shows a footer even when all tasks fit', () => {
    const lines = formatExpandedLines([task('task-001')], GLOBAL)
    assert.equal(lines.at(-1).text, '/ocx to collapse · ocx jump <id>')
  })

  test('keeps expanded idle mode calm and useful', () => {
    const lines = formatExpandedLines([], PROJECT)
    assert.deepEqual(lines, [
      { text: 'ocx [repo-alpha] | No active tasks.', tone: 'dim' },
      { text: '/ocx to collapse · ocx jump <id>', tone: 'dim' },
    ])
  })

  test('honors zero, tiny, fractional, and non-finite row budgets', () => {
    const tasks = [task('task-001')]
    assert.deepEqual(formatExpandedLines(tasks, GLOBAL, 0), [])
    assert.deepEqual(formatExpandedLines(tasks, GLOBAL, -1), [])
    assert.equal(formatExpandedLines(tasks, GLOBAL, 1).length, 1)
    assert.ok(formatExpandedLines(tasks, GLOBAL, 2).length <= 2)
    assert.equal(formatExpandedLines(tasks, GLOBAL, 3.9).length, 3)
    assert.deepEqual(formatExpandedLines(tasks, GLOBAL, NaN), formatExpandedLines(tasks, GLOBAL))
    assert.deepEqual(formatExpandedLines(tasks, GLOBAL, Infinity), formatExpandedLines(tasks, GLOBAL))
  })

  test('cleans and limits task row text', () => {
    const lines = formatExpandedLines([task('task-\n001', 'running', {
      project: 'repo\talpha', executor: 'sonnet\r\nworker', herdr_pane_id: 'w1:p5\nextra',
    })], GLOBAL)
    assert.ok(!/[\r\n\t]/.test(lines[1].text))
    const longLines = formatExpandedLines([task('task-' + 'x'.repeat(200))], GLOBAL)
    assert.ok(longLines[1].text.length <= 110)
    assert.ok(longLines[1].text.endsWith('...'))
  })

  test('does not change the task list', () => {
    const tasks = [task('task-001'), task('task-002', 'failed')]
    const before = structuredClone(tasks)
    formatExpandedLines(tasks, GLOBAL)
    assert.deepEqual(tasks, before)
  })
})

describe('diffToasts', () => {
  function baseline(tasks) {
    return diffToasts({}, tasks, false).nextStates
  }

  test('seeds old attention tasks without startup spam', () => {
    const tasks = [
      task('task-001', 'needs_you'), task('task-002', 'failed'), task('task-003', 'ready_to_merge'),
    ]
    assert.deepEqual(diffToasts({}, tasks, false), {
      toasts: [],
      nextStates: {
        '["repo-alpha","task-001"]': 'needs_you',
        '["repo-alpha","task-002"]': 'failed',
        '["repo-alpha","task-003"]': 'ready_to_merge',
      },
    })
  })

  test('treats an omitted seeded flag and empty map as an initial baseline', () => {
    assert.deepEqual(diffToasts({}, [task('task-001', 'needs_you')]).toasts, [])
  })

  test('honors an explicit startup baseline even with stale previous states', () => {
    assert.deepEqual(diffToasts(baseline([task('task-001')]), [task('task-001', 'failed')], false).toasts, [])
  })

  for (const [state, label] of [
    ['needs_you', 'needs you'], ['failed', 'failed'],
  ]) {
    test('alerts only once on a transition into ' + state, () => {
      const tasks = [task('task-001', state)]
      const changed = diffToasts(baseline([task('task-001')]), tasks, true)
      assert.deepEqual(changed.toasts, ['ocx | task-001 ' + label])
      assert.deepEqual(diffToasts(changed.nextStates, tasks, true).toasts, [])
    })
  }

  test('alerts for new attention tasks after a seeded empty snapshot', () => {
    assert.deepEqual(diffToasts({}, [task('task-001', 'needs_you')], true).toasts, [
      'ocx | task-001 needs you',
    ])
  })

  test('does not alert for new or resumed running tasks', () => {
    assert.deepEqual(diffToasts({}, [task('task-001')], true).toasts, [])
    assert.deepEqual(diffToasts(baseline([task('task-001', 'failed')]), [task('task-001')], true).toasts, [])
  })

  test('tracks new and transitioned ready tasks without toasts', () => {
    const tasks = [task('task-001', 'ready_to_merge')]
    for (const previous of [{}, baseline([task('task-001')]), baseline([task('task-001', 'needs_you')])]) {
      const changed = diffToasts(previous, tasks, true)
      assert.deepEqual(changed.toasts, [])
      assert.deepEqual(changed.nextStates, baseline(tasks))
    }
  })

  test('alerts when moving between attention states', () => {
    assert.deepEqual(diffToasts(baseline([task('task-001', 'needs_you')]), [
      task('task-001', 'failed'),
    ], true).toasts, ['ocx | task-001 failed'])
    assert.deepEqual(diffToasts(baseline([task('task-001', 'failed')]), [
      task('task-001', 'needs_you'),
    ], true).toasts, ['ocx | task-001 needs you'])
  })

  test('drops archived tasks and never mutates the previous map', () => {
    const previous = baseline([task('task-001'), task('archived', 'failed')])
    const before = structuredClone(previous)
    const result = diffToasts(previous, [task('task-001')], true)
    assert.deepEqual(result.nextStates, baseline([task('task-001')]))
    assert.deepEqual(previous, before)
  })

  test('only alerts on tasks in the selected project', () => {
    const tasks = filterTasksForScope(snapshot([
      task('task-001', 'needs_you'), task('task-002', 'failed', { project: 'repo-beta' }),
    ]), PROJECT)
    assert.deepEqual(diffToasts({}, tasks, true).toasts, ['ocx | task-001 needs you'])
  })

  test('handles task ids that match object prototype properties', () => {
    const tasks = [task('__proto__', 'failed'), task('constructor', 'needs_you')]
    const initial = diffToasts({}, tasks, true)
    assert.equal(Object.getPrototypeOf(initial.nextStates), Object.prototype)
    assert.deepEqual(Object.values(initial.nextStates), ['failed', 'needs_you'])
    assert.equal(initial.toasts.length, 2)
    assert.deepEqual(diffToasts(initial.nextStates, tasks, true).toasts, [])
  })

  test('tracks repeated task ids independently across projects', () => {
    const tasks = [task('task-001'), task('task-001', 'failed', { project: 'repo-beta' })]
    const previous = baseline(tasks)
    assert.equal(Object.keys(previous).length, 2)
    assert.deepEqual(diffToasts(previous, tasks, true).toasts, [])
    const changed = diffToasts(previous, [
      task('task-001', 'failed'), tasks[1],
    ], true)
    assert.deepEqual(changed.toasts, ['ocx | task-001 failed'])
    assert.deepEqual(diffToasts(changed.nextStates, [tasks[1]], true).toasts, [])
  })

  test('alerts for an added project even when its task id and state already exist', () => {
    const tasks = [task('task-001', 'needs_you')]
    assert.deepEqual(diffToasts(baseline(tasks), [
      ...tasks, task('task-001', 'needs_you', { project: 'repo-beta' }),
    ], true).toasts, ['ocx | task-001 needs you'])
  })

  test('uses unambiguous keys when project or task names contain separators', () => {
    const tasks = [
      task('task', 'failed', { project: 'repo/alpha' }),
      task('alpha/task', 'needs_you', { project: 'repo' }),
    ]
    const previous = baseline(tasks)
    assert.equal(Object.keys(previous).length, 2)
    assert.deepEqual(diffToasts(previous, tasks, true).toasts, [])
  })

  test('keeps toast text concise and on one line', () => {
    const line = diffToasts({}, [task('task-\n' + 'x'.repeat(200), 'failed')], true).toasts[0]
    assert.ok(line.length <= 110)
    assert.ok(line.endsWith('...'))
    assert.ok(!line.includes('\n'))
  })
})

describe('selectFreshTasks and buildStripModel', () => {
  const nowMs = Date.parse('2026-12-01T22:00:00Z')
  const sampleTasks = [
    {
      task_id: 'live-worker',
      project: 'repo-alpha',
      state: 'running',
      executor: 'sonnet',
      herdr_pane_id: 'w1:p5',
      herdr_state: 'working',
      review_rounds: 0,
      last_event_at: '2026-11-10T10:00:00Z',
    },
    {
      task_id: 'fresh-ready',
      project: 'repo-alpha',
      state: 'ready_to_merge',
      executor: 'gpt',
      herdr_pane_id: null,
      review_rounds: 1,
      last_event_at: '2026-12-01T20:00:00Z',
    },
    {
      task_id: 'stale-old-wt',
      project: 'repo-alpha',
      state: 'failed',
      executor: 'sonnet',
      herdr_pane_id: null,
      review_rounds: 3,
      last_event_at: '2026-11-18T10:00:00Z',
    },
  ]

  test('keeps live Herdr tasks and recent (<24h) tasks while hiding stale worktrees', () => {
    const { active, staleCount } = selectFreshTasks(sampleTasks, nowMs, 24)
    assert.deepEqual(active.map(item => item.task_id), ['live-worker', 'fresh-ready'])
    assert.equal(staleCount, 1)
  })

  test('buildStripModel returns structured chips and hides stale noise', () => {
    const model = buildStripModel(sampleTasks, { role: 'global', project: null }, nowMs, 24)
    assert.ok(model)
    assert.equal(model.staleHidden, 1)
    assert.deepEqual(model.chips.map(chip => `${chip.count} ${chip.label}`), ['1 live', '1 ready'])
    assert.equal(model.highlight?.taskId, 'live-worker')
    assert.equal(model.highlight?.paneId, 'w1:p5')
  })

  test('buildStripModel returns null for executors', () => {
    assert.equal(buildStripModel(sampleTasks, { role: 'executor', project: null }, nowMs, 24), null)
  })
})

describe('formatMeter and formatAge', () => {
  test('renders proportional meter glyphs cleanly', () => {
    assert.deepEqual(formatMeter(0, 5, 5), { filled: '', empty: '▱▱▱▱▱' })
    assert.deepEqual(formatMeter(2, 4, 6), { filled: '▰▰▰', empty: '▱▱▱' })
    assert.deepEqual(formatMeter(1, 10, 5), { filled: '▰', empty: '▱▱▱▱' })
  })

  test('formats compact relative age labels', () => {
    const ref = Date.parse('2026-12-01T22:00:00Z')
    assert.equal(formatAge('2026-12-01T21:59:30Z', ref), 'now')
    assert.equal(formatAge('2026-12-01T21:45:00Z', ref), '15m')
    assert.equal(formatAge('2026-12-01T19:00:00Z', ref), '3h')
    assert.equal(formatAge('2026-11-28T22:00:00Z', ref), '3d')
    assert.equal(formatAge('invalid', ref), '')
  })
})

describe('selectAttentionTasks (attention-only filtering)', () => {
  const nowMs = Date.parse('2026-12-01T22:00:00Z')
  const mixed = [
    { task_id: 'still-working', project: 'p', state: 'running', herdr_pane_id: 'w1:p1', last_event_at: '2026-12-01T21:55:00Z' },
    { task_id: 'blocked-one', project: 'p', state: 'needs_you', herdr_pane_id: 'w1:p2', last_event_at: '2026-12-01T21:50:00Z' },
    { task_id: 'crashed-one', project: 'p', state: 'failed', herdr_pane_id: null, last_event_at: '2026-12-01T20:00:00Z' },
    { task_id: 'just-finished', project: 'p', state: 'ready_to_merge', herdr_pane_id: 'w1:p3', last_event_at: '2026-12-01T21:40:00Z' },
    { task_id: 'old-ready-12h', project: 'p', state: 'ready_to_merge', herdr_pane_id: null, last_event_at: '2026-12-01T08:00:00Z' },
    { task_id: 'stale-fail-5d', project: 'p', state: 'failed', herdr_pane_id: null, last_event_at: '2026-11-25T08:00:00Z' },
  ]

  test('hides running tasks and stale worktrees, keeping only actionable tasks', () => {
    const { urgent, liveRunning, readyCount } = selectAttentionTasks(mixed, nowMs, 6)
    assert.equal(liveRunning, 1)
    assert.equal(readyCount, 1)
    assert.deepEqual(
      urgent.map(item => item.task_id),
      ['blocked-one', 'crashed-one'],
    )
  })
})

describe('attention after a session closes', () => {
  const nowMs = Date.parse('2026-12-04T12:00:00Z')
  const recent = '2026-12-04T11:00:00Z'
  const old = '2026-12-01T11:00:00Z'

  for (const [state, summary, review_rounds] of [
    ['failed', 'Stage 1 failed: acceptance', 0],
    ['failed', 'executor session crashed', 0],
    ['failed', 'executor session error', 0],
    ['failed', 'executor session ended', 0],
    ['failed', 'executor idle', 0],
    ['failed', '', 0],
    ['needs_you', 'budget cap hit', 0],
    ['needs_you', 'Round 3 cap hit', 3],
    ['needs_you', '', 3],
    ['needs_you', 'Stage 2 requires a decision', 0],
    ['needs_you', 'Tier C approval required', 0],
  ]) {
    test(`preserves closed ${state}: ${summary || 'no summary'} (R${review_rounds})`, () => {
      const closed = task('closed', state, {
        herdr_state: 'closed', summary, review_rounds, last_event_at: recent,
      })
      const parsed = parseStateJson(JSON.stringify(snapshot([closed])))
      assert.notEqual(parsed, null)
      const selected = selectAttentionTasks(parsed.tasks, nowMs)
      assert.deepEqual(selected, { urgent: [closed], liveRunning: 0, readyCount: 0 })
      assert.deepEqual(selectFreshTasks(parsed.tasks, nowMs).active, [closed])
      assert.deepEqual(diffToasts({}, selected.urgent, false).toasts, [])
      const changed = diffToasts({}, selected.urgent, true)
      assert.deepEqual(changed.toasts, [`ocx | closed ${state === 'failed' ? 'failed' : 'needs you'}`])
      assert.deepEqual(diffToasts(changed.nextStates, selected.urgent, true).toasts, [])
    })
  }

  test('auto-clears closed prompts and normal sessions without toasts or ready counts', () => {
    const tasks = [
      ...['', 'waiting for permission', 'waiting for answer', 'waiting for your answer',
        'executor idle', 'executor blocked', 'blocked in herdr'].map(summary =>
        task(summary || 'empty', 'needs_you', { summary, herdr_state: 'closed' })),
      task('idle', 'needs_you', { summary: 'executor idle', review_rounds: 3 }),
      task('ended-prompt', 'needs_you', { summary: 'executor session ended' }),
      task('closed-prompt', 'needs_you', { summary: 'session closed' }),
      task('finished-closed', 'ready_to_merge', { summary: 'executor turn finished', herdr_state: 'closed' }),
      ...['running', 'ready_to_merge'].flatMap(state => [
        task(`${state}-ended`, state, { summary: 'executor session ended' }),
        task(`${state}-summary-closed`, state, { summary: 'session closed' }),
      ]),
    ].map(item => ({ ...item, last_event_at: recent }))
    assert.deepEqual(selectAttentionTasks(tasks, nowMs), { urgent: [], liveRunning: 0, readyCount: 0 })
    assert.deepEqual(selectFreshTasks(tasks, nowMs), { active: [], staleCount: 0 })
    assert.deepEqual(diffToasts({}, tasks, true).toasts, [])
  })

  for (const herdr_state of ['closed', 'working', null]) {
    test(`restarted worker counts live with Herdr state ${herdr_state}`, () => {
      const restarted = task('restarted', 'running', {
        herdr_state, summary: 'launched on claude (subprocess)', last_event_at: recent,
      })
      assert.equal(isClosedOrIdleNoise(restarted), false)
      assert.deepEqual(selectAttentionTasks([restarted], nowMs), { urgent: [], liveRunning: 1, readyCount: 0 })
      assert.deepEqual(selectFreshTasks([restarted], nowMs).active, [restarted])
      assert.deepEqual(diffToasts({}, [restarted], true).toasts, [])
    })
  }

  for (const [herdr_state, summary] of [
    ['closed', 'R1 approve'], ['done', 'R1 approve'], [null, 'R1 approve'],
    ['done', 'ready to merge'], ['done', 'executor turn finished'],
  ]) {
    test(`reviewed task counts ready with ${herdr_state}: ${summary}`, () => {
      const approved = task('approved', 'ready_to_merge', { herdr_state, summary, last_event_at: recent })
      assert.equal(isClosedOrIdleNoise(approved), false)
      assert.deepEqual(selectAttentionTasks([approved], nowMs), { urgent: [], liveRunning: 0, readyCount: 1 })
      assert.deepEqual(selectFreshTasks([approved], nowMs).active, [approved])
      assert.deepEqual(diffToasts({}, [approved], true).toasts, [])
    })
  }

  for (const summary of ['', 'ready', 'ready_to_merge', 'ready to merge',
    'ready to merge (claude)', 'executor turn finished', 'executor turn finished (claude)']) {
    test(`closed generic ready summary stays quiet: ${summary}`, () => {
      const closed = task('closed', 'ready_to_merge', { herdr_state: 'closed', summary, last_event_at: recent })
      assert.equal(isClosedOrIdleNoise(closed), true)
      assert.deepEqual(selectAttentionTasks([closed], nowMs), { urgent: [], liveRunning: 0, readyCount: 0 })
    })
  }

  test('leftover closed metadata cannot claim a reused pane after restart or approval', () => {
    const owner = task('live-owner', 'running', { last_event_at: old })
    for (const state of ['running', 'ready_to_merge']) {
      const restarted = task('restarted', state, {
        herdr_state: 'closed', summary: state === 'running' ? 'launched on claude (subprocess)' : 'R1 approve',
        last_event_at: recent,
      })
      for (const tasks of [[owner, restarted], [restarted, owner]]) {
        assert.deepEqual(selectAttentionTasks(tasks, nowMs), {
          urgent: [], liveRunning: state === 'running' ? 2 : 1, readyCount: state === 'ready_to_merge' ? 1 : 0,
        })
        const staleRestart = { ...restarted, last_event_at: old }
        assert.deepEqual(selectAttentionTasks([staleRestart, owner], nowMs), { urgent: [], liveRunning: 1, readyCount: 0 })
      }
    }
  })

  test('closed failures and pipeline alerts expire even with a pane id', () => {
    const tasks = [
      task('failed', 'failed', { herdr_state: 'closed', summary: 'Stage 1 failed: acceptance' }),
      task('ended-failed', 'failed', { summary: 'executor session ended' }),
      task('pipeline', 'needs_you', { herdr_state: 'closed', summary: 'budget cap hit', review_rounds: 3 }),
    ].map(item => ({ ...item, last_event_at: old }))
    assert.deepEqual(selectAttentionTasks(tasks, nowMs), { urgent: [], liveRunning: 0, readyCount: 0 })
    assert.deepEqual(selectFreshTasks(tasks, nowMs), { active: [], staleCount: tasks.length })
  })

  test('closed alerts cannot take pane ownership from a live worker', () => {
    const owner = task('live-owner', 'running', { last_event_at: old })
    for (const closed of [
      task('failed', 'failed', { herdr_state: 'closed', summary: 'Stage 1 failed: acceptance' }),
      task('ended-failed', 'failed', { summary: 'executor session ended' }),
      task('pipeline', 'needs_you', { herdr_state: 'closed', summary: 'Round 3 cap hit', review_rounds: 3 }),
    ].map(item => ({ ...item, last_event_at: recent }))) {
      for (const tasks of [[owner, closed], [closed, owner]]) {
        assert.deepEqual(selectAttentionTasks(tasks, nowMs), { urgent: [closed], liveRunning: 1, readyCount: 0 })
        assert.equal(selectFreshTasks(tasks, nowMs).active.length, 2)
      }
    }
  })
})

describe('pane ownership across snapshots', () => {
  const nowMs = Date.parse('2026-12-04T12:00:00Z')
  const owner = task('owner', 'needs_you', { last_event_at: '2026-12-04T11:00:00Z' })

  test('removed owners keep stale tasks expired in both selectors', () => {
    for (const state of ['needs_you', 'failed', 'running', 'ready_to_merge']) {
      const stale = task('old', state, { last_event_at: '2000-01-01T00:00:00Z' })
      for (const tasks of [[stale, owner], [owner, stale]]) {
        const recorded = updatePaneOwners(undefined, tasks)
        const afterArchive = updatePaneOwners(recorded, [stale])
        assert.deepEqual(afterArchive, recorded)
        assert.deepEqual(selectAttentionTasks([stale], nowMs, 6, afterArchive), {
          urgent: [], liveRunning: 0, readyCount: 0,
        })
        assert.deepEqual(selectFreshTasks([stale], nowMs, 24, afterArchive), { active: [], staleCount: 1 })
      }
    }
  })

  test('history preserves ties, ignores closed panes, and allows newer claims', () => {
    const previous = updatePaneOwners(undefined, [owner])
    const tied = { ...owner, project: 'other-project' }
    const undated = { ...tied, last_event_at: null }
    const closed = { ...tied, herdr_state: 'closed', last_event_at: '2026-12-04T12:00:00Z' }
    const ended = { ...closed, herdr_state: 'working', summary: 'executor session ended' }
    const blank = { ...closed, herdr_state: 'working', herdr_pane_id: ' ' }
    const next = updatePaneOwners(previous, [tied, undated, closed, ended, blank])
    assert.notEqual(next, previous)
    assert.deepEqual(next, previous)
    for (const candidate of [tied, undated]) {
      assert.equal(selectAttentionTasks([candidate], nowMs, 6, next).liveRunning, 0)
      // Fresh tasks still use their timestamps, even when they do not own the pane.
      assert.deepEqual(selectAttentionTasks([candidate], nowMs, 6, next).urgent, [candidate])
    }
    const newer = { ...tied, last_event_at: '2026-12-04T12:00:00Z' }
    const reclaimed = updatePaneOwners(next, [newer])
    assert.equal(previous['w1:p5'].key, 'repo-alpha:owner')
    assert.equal(reclaimed['w1:p5'].key, 'other-project:owner')
    assert.deepEqual(selectAttentionTasks([newer], nowMs, 6, reclaimed).urgent, [newer])
    assert.deepEqual(selectFreshTasks([owner], nowMs, 24, previous).active, [owner])
  })

  test('missing timestamps sort oldest and cannot steal a dated pane claim', () => {
    const undated = task('undated', 'running', { last_event_at: null })
    const initial = updatePaneOwners(undefined, [undated])
    assert.equal(initial['w1:p5'].epochMs, -Infinity)
    assert.equal(selectAttentionTasks([undated], nowMs, 6, initial).liveRunning, 1)
    const dated = updatePaneOwners(initial, [owner])
    assert.equal(selectAttentionTasks([undated], nowMs, 6, dated).liveRunning, 0)
  })
})

describe('whyAttention', () => {
  for (const [state, summary] of [
    ['needs_you', 'waiting for permission'],
    ['needs_you', 'waiting for answer'],
    ['needs_you', 'executor idle'],
    ['failed', 'executor session crashed'],
    ['ready_to_merge', 'executor turn finished'],
    ['ready_to_merge', 'executor session ended'],
  ]) {
    test('shows Phase 2 reason "' + summary + '" for ' + state, () => {
      assert.equal(whyAttention(task('task-001', state, { summary, herdr_state: 'blocked' })), summary)
    })
  }

  test('keeps specific reasons ahead of generic pane and review explanations', () => {
    assert.equal(whyAttention(task('task-001', 'needs_you', {
      summary: 'waiting for permission', review_rounds: 4, herdr_state: 'blocked',
    })), 'waiting for permission')
  })

  test('strips repeated state prefixes and legacy dispatch boilerplate', () => {
    for (const [state, summary, expected] of [
      ['needs_you', 'needs_you · waiting for answer', 'waiting for answer'],
      ['ready_to_merge', 'ready to merge: executor turn finished', 'executor turn finished'],
      ['failed', 'dispatch failed · exit code 2', 'exit code 2'],
      ['failed', 'failed: executor session error', 'executor session error'],
    ]) {
      assert.equal(whyAttention(task('task-001', state, { summary })), expected)
    }
  })

  test('falls back for empty or generic summaries', () => {
    for (const summary of [null, '', ' \n ', 'needs_you', 'blocked in herdr', 'running (sonnet) · 1 review']) {
      assert.equal(whyAttention(task('task-001', 'needs_you', {
        summary, herdr_state: 'blocked',
      })), 'waiting for your answer')
    }
    assert.equal(whyAttention(task('task-001', 'needs_you', {
      summary: null, herdr_state: null, review_rounds: 3,
    })), 'review stuck (R3)')
    assert.equal(whyAttention(task('task-001', 'needs_you', {
      summary: null, herdr_state: null,
    })), 'needs decision')
    assert.equal(whyAttention(task('task-001', 'failed', { summary: 'failed' })), 'failed')
    assert.equal(whyAttention(task('task-001', 'ready_to_merge', {
      summary: 'ready_to_merge', herdr_state: 'done',
    })), 'finished · ready to review')
    assert.equal(whyAttention(task('task-001', 'ready_to_merge', { summary: null })), 'R1 clean · merge')
    assert.equal(whyAttention(task('task-001', 'ready_to_merge', {
      summary: null, review_rounds: 0,
    })), 'ready to merge')
    assert.equal(whyAttention(task('task-001', 'running', { summary: null })), 'working')
  })

  test('normalizes control characters and whitespace in reasons', () => {
    assert.equal(whyAttention(task('task-001', 'needs_you', {
      summary: ' waiting\nfor\tpermission\u001b\u2028 ',
    })), 'waiting for permission')
  })
})


describe('parseStateJson telemetry', () => {
  test('keeps legacy snapshots without telemetry valid', () => {
    const expected = snapshot()
    const parsed = parseStateJson(JSON.stringify(expected))
    assert.deepEqual(parsed, expected)
    assert.ok(!Object.hasOwn(parsed, 'telemetry'))
  })

  for (const telemetry of [
    null,
    { today_total_tokens: 0 },
    { today_total_tokens: 950 },
    {
      today_total_tokens: 142_300, today_input_tokens: 31_200,
      today_cache_read_tokens: 98_400, today_output_tokens: 12_700,
      cache_hit_ratio: 0.76, shunt_tokens_saved: 48_200,
    },
    {
      today_total_tokens: 0, today_input_tokens: 0, today_cache_read_tokens: 0,
      today_output_tokens: 0, cache_hit_ratio: 0, shunt_tokens_saved: 0,
    },
    { today_total_tokens: 1, cache_hit_ratio: 1 },
  ]) {
    test('preserves valid telemetry ' + JSON.stringify(telemetry), () => {
      const expected = snapshot([], { telemetry })
      assert.deepEqual(parseStateJson(JSON.stringify(expected)), expected)
    })
  }

  for (const telemetry of [[], 'tokens', 42, true, {}, { cache_hit_ratio: 0.5 }]) {
    test('rejects malformed telemetry ' + JSON.stringify(telemetry), () => {
      assert.equal(parseStateJson(JSON.stringify(snapshot([], { telemetry }))), null)
    })
  }

  for (const field of [
    'today_total_tokens', 'today_input_tokens', 'today_cache_read_tokens',
    'today_output_tokens', 'cache_hit_ratio', 'shunt_tokens_saved',
  ]) {
    for (const value of [-1, '1', null, true, {}, []]) {
      test(`rejects telemetry ${field}=${JSON.stringify(value)}`, () => {
        const telemetry = { today_total_tokens: 100, [field]: value }
        assert.equal(parseStateJson(JSON.stringify(snapshot([], { telemetry }))), null)
      })
    }
    for (const literal of ['1e400', '-1e400']) {
      test(`rejects non-finite telemetry ${field}=${literal}`, () => {
        const base = JSON.stringify(snapshot())
        const total = field === 'today_total_tokens' ? '' : '"today_total_tokens":100,'
        const raw = base.slice(0, -1) + `,"telemetry":{${total}"${field}":${literal}}}`
        assert.equal(parseStateJson(raw), null)
      })
    }
  }

  test('rejects cache ratios greater than one', () => {
    assert.equal(parseStateJson(JSON.stringify(snapshot([], {
      telemetry: { today_total_tokens: 100, cache_hit_ratio: 1.01 },
    }))), null)
  })
})

describe('formatTokenCompact', () => {
  for (const telemetry of [undefined, null, { today_total_tokens: 0 }, {
    today_total_tokens: 0, cache_hit_ratio: 0.76, shunt_tokens_saved: 0,
  }]) {
    test('omits absent or empty totals ' + JSON.stringify(telemetry), () => {
      assert.equal(formatTokenCompact(telemetry), null)
    })
  }

  for (const [total, expected] of [
    [1, '1 tok'], [950, '950 tok'], [999, '999 tok'], [1_000, '1k tok'],
    [1_250, '1.3k tok'], [48_200, '48.2k tok'], [99_999, '100k tok'],
    [100_000, '100k tok'], [142_300, '142k tok'], [999_000, '999k tok'],
    [999_999, '1M tok'], [1_000_000, '1M tok'], [1_250_000, '1.3M tok'],
    [12_500_000, '12.5M tok'],
  ]) {
    test('formats ' + total + ' tokens', () => {
      assert.equal(formatTokenCompact({ today_total_tokens: total }), expected)
    })
  }

  test('accepts optional telemetry fields explicitly set to undefined', () => {
    assert.equal(formatTokenCompact({
      today_total_tokens: 950, today_input_tokens: undefined, today_cache_read_tokens: undefined,
      today_output_tokens: undefined, cache_hit_ratio: undefined, shunt_tokens_saved: undefined,
    }), '950 tok')
  })

  test('appends a rounded positive cache percentage', () => {
    assert.equal(formatTokenCompact({ today_total_tokens: 142_300, cache_hit_ratio: 0.764 }),
      '142k tok · 76% cache')
    assert.equal(formatTokenCompact({ today_total_tokens: 950, cache_hit_ratio: 1 }),
      '950 tok · 100% cache')
  })

  test('omits zero cache percentages and zero savings', () => {
    assert.equal(formatTokenCompact({
      today_total_tokens: 950, cache_hit_ratio: 0, shunt_tokens_saved: 0,
    }), '950 tok')
  })

  for (const [saved, expected] of [
    [950, '950'], [1_000, '1k'], [48_200, '48k'], [1_250_000, '1.3M'],
  ]) {
    test('appends compact shunt savings ' + saved, () => {
      assert.equal(formatTokenCompact({ today_total_tokens: 142_300, shunt_tokens_saved: saved }),
        `142k tok · -${expected} shunted`)
    })
  }

  test('shows shunt savings even with no token usage today', () => {
    assert.equal(formatTokenCompact({ today_total_tokens: 0, shunt_tokens_saved: 48_200 }),
      '0 tok · -48k shunted')
  })

  test('combines token usage, cache rate, and savings without changing the input', () => {
    const telemetry = Object.freeze({
      today_total_tokens: 142_300, cache_hit_ratio: 0.76, shunt_tokens_saved: 48_200,
    })
    assert.equal(formatTokenCompact(telemetry), '142k tok · 76% cache · -48k shunted')
  })

  for (const telemetry of [
    { today_total_tokens: -1 }, { today_total_tokens: NaN }, { today_total_tokens: Infinity },
    { today_total_tokens: 1, cache_hit_ratio: 2 },
    { today_total_tokens: 1, shunt_tokens_saved: -1 },
  ]) {
    test('safely omits invalid direct input ' + String(telemetry.today_total_tokens) +
      '/' + String(telemetry.cache_hit_ratio) + '/' + String(telemetry.shunt_tokens_saved), () => {
      assert.equal(formatTokenCompact(telemetry), null)
    })
  }
})

describe('formatMasterCalmStrip', () => {
  test('shows idle before telemetry is published', () => {
    assert.deepEqual(formatMasterCalmStrip(0), { statusText: 'all clear · idle', tokenText: null, goalText: null })
  })

  test('shows a live count with no telemetry', () => {
    assert.deepEqual(formatMasterCalmStrip(3, null), { statusText: 'all clear · 3 live', tokenText: null, goalText: null })
  })

  test('shows live status and published token telemetry together', () => {
    assert.deepEqual(formatMasterCalmStrip(1, { today_total_tokens: 142_300, cache_hit_ratio: 0.76 }), {
      statusText: 'all clear · 1 live', tokenText: '142k tok · 76% cache', goalText: null,
    })
  })

  test('keeps idle telemetry visible and omits empty totals', () => {
    assert.deepEqual(formatMasterCalmStrip(0, { today_total_tokens: 950 }), {
      statusText: 'all clear · idle', tokenText: '950 tok', goalText: null,
    })
    assert.deepEqual(formatMasterCalmStrip(2, { today_total_tokens: 0 }), {
      statusText: 'all clear · 2 live', tokenText: null, goalText: null,
    })
  })

  test('shows savings when no token usage is published yet', () => {
    assert.deepEqual(formatMasterCalmStrip(0, { today_total_tokens: 0, shunt_tokens_saved: 48_200 }), {
      statusText: 'all clear · idle', tokenText: '0 tok · -48k shunted', goalText: null,
    })
  })

  test('includes compact goal progress when active goals are present', () => {
    const goals = [
      {
        goal_id: 'plan-3', title: 'Goal UI', project: 'repo-alpha', wave_branch: 'wave/plan-3',
        planned: 5, running: 2, ready: 1, merged: 2, needs_you: 0, failed: 0,
      },
    ]
    assert.deepEqual(
      formatMasterCalmStrip(2, { today_total_tokens: 142_300 }, 1, goals),
      {
        statusText: 'all clear · 2 live · 1 ready',
        tokenText: '142k tok',
        goalText: 'Goal plan-3 · 2/5 merged · 2 live · 1 ready',
      },
    )
    assert.equal(formatMasterCalmStrip(0, null, 0, []).goalText, null)
    assert.equal(formatMasterCalmStrip(0, null, 0, null).goalText, null)
  })
})

function goal(goalId = 'goal-001', overrides = {}) {
  return {
    goal_id: goalId,
    title: 'Ship wave',
    project: 'repo-alpha',
    wave_branch: 'wave/goal-001',
    planned: 5,
    running: 1,
    ready: 1,
    merged: 2,
    needs_you: 0,
    failed: 0,
    ...overrides,
  }
}

describe('parseStateJson goals', () => {
  test('accepts omitted, null, empty, and valid goals arrays', () => {
    const omitted = parseStateJson(JSON.stringify(snapshot()))
    assert.ok(omitted)
    assert.ok(!Object.hasOwn(omitted, 'goals'))

    assert.deepEqual(parseStateJson(JSON.stringify(snapshot([], { goals: null })))?.goals, null)
    assert.deepEqual(parseStateJson(JSON.stringify(snapshot([], { goals: [] })))?.goals, [])

    const minimal = {
      goal_id: 'g-min', title: 'Minimal goal',
      planned: 3, running: 0, ready: 0, merged: 0, needs_you: 0, failed: 0,
    }
    const nullable = goal('g-null', { project: null, wave_branch: null })
    const expected = snapshot([], { goals: [goal('g-full'), minimal, nullable] })
    assert.deepEqual(parseStateJson(JSON.stringify(expected)), expected)
  })

  for (const badGoals of [{}, 'goals', 42, true, [null], ['g-1'], [{}]]) {
    test('rejects malformed goals ' + JSON.stringify(badGoals), () => {
      assert.equal(parseStateJson(JSON.stringify(snapshot([], { goals: badGoals }))), null)
    })
  }

  for (const [label, patch] of [
    ['missing goal_id', { goal_id: undefined }],
    ['empty goal_id', { goal_id: '' }],
    ['whitespace goal_id', { goal_id: '   ' }],
    ['non-string goal_id', { goal_id: 7 }],
    ['missing title', { title: undefined }],
    ['empty title', { title: '' }],
    ['whitespace title', { title: ' \t ' }],
    ['non-string title', { title: false }],
    ['non-string project', { project: 123 }],
    ['object project', { project: {} }],
    ['non-string wave_branch', { wave_branch: 456 }],
    ['array wave_branch', { wave_branch: [] }],
  ]) {
    test('rejects goal with ' + label, () => {
      const candidate = { ...goal(), ...patch }
      if (patch.goal_id === undefined && Object.hasOwn(patch, 'goal_id')) delete candidate.goal_id
      if (patch.title === undefined && Object.hasOwn(patch, 'title')) delete candidate.title
      assert.equal(parseStateJson(JSON.stringify(snapshot([], { goals: [candidate] }))), null)
    })
  }

  for (const field of ['planned', 'running', 'ready', 'merged', 'needs_you', 'failed']) {
    for (const value of [-1, 1.5, '1', null, true, {}, Number.MAX_SAFE_INTEGER + 1]) {
      test(`rejects goal ${field}=${JSON.stringify(value)}`, () => {
        const candidate = goal('g-bad', { [field]: value })
        assert.equal(parseStateJson(JSON.stringify(snapshot([], { goals: [candidate] }))), null)
      })
    }
    test(`rejects missing goal ${field}`, () => {
      const candidate = goal('g-missing')
      delete candidate[field]
      assert.equal(parseStateJson(JSON.stringify(snapshot([], { goals: [candidate] }))), null)
    })
  }
})

describe('formatGoalCompact', () => {
  test('returns null for absent, empty, or invalid goals', () => {
    assert.equal(formatGoalCompact(undefined), null)
    assert.equal(formatGoalCompact(null), null)
    assert.equal(formatGoalCompact([]), null)
    assert.equal(formatGoalCompact([{ goal_id: '', title: 'bad' }]), null)
  })

  test('formats a single active goal with only non-zero trailing counts', () => {
    assert.equal(
      formatGoalCompact([goal('g-1', { planned: 4, merged: 4, running: 0, ready: 0, needs_you: 0, failed: 0 })]),
      'Goal g-1 · 4/4 merged',
    )
    assert.equal(
      formatGoalCompact([goal('g-2', { planned: 5, merged: 2, running: 1, ready: 1, needs_you: 0, failed: 0 })]),
      'Goal g-2 · 2/5 merged · 1 live · 1 ready',
    )
    assert.equal(
      formatGoalCompact([goal('g-3', { planned: 8, merged: 3, running: 2, ready: 1, needs_you: 1, failed: 1 })]),
      'Goal g-3 · 3/8 merged · 2 live · 1 ready · 1 needs you · 1 failed',
    )
  })

  test('aggregates multiple active goals cleanly', () => {
    const goals = Object.freeze([
      Object.freeze(goal('g-1', { planned: 4, merged: 2, running: 1, ready: 0, needs_you: 1, failed: 0 })),
      Object.freeze(goal('g-2', { planned: 3, merged: 1, running: 2, ready: 0, needs_you: 0, failed: 0 })),
    ])
    assert.equal(formatGoalCompact(goals), '2 goals · 3/7 merged · 3 live · 1 needs you')

    const withReadyAndFailed = [
      goal('g-1', { planned: 4, merged: 1, running: 1, ready: 2, needs_you: 0, failed: 1 }),
      goal('g-2', { planned: 2, merged: 1, running: 0, ready: 0, needs_you: 1, failed: 0 }),
    ]
    assert.equal(
      formatGoalCompact(withReadyAndFailed),
      '2 goals · 2/6 merged · 1 live · 2 ready · 1 needs you · 1 failed',
    )
  })

  test('normalizes whitespace and control chars in goal_id', () => {
    assert.equal(
      formatGoalCompact([goal('goal\n\t01', { running: 0, ready: 0 })]),
      'Goal goal 01 · 2/5 merged',
    )
  })
})

describe('formatGoalRows', () => {
  test('returns empty array when no goals or zero budget', () => {
    assert.deepEqual(formatGoalRows(undefined), [])
    assert.deepEqual(formatGoalRows(null), [])
    assert.deepEqual(formatGoalRows([]), [])
    assert.deepEqual(formatGoalRows([goal()], 0), [])
    assert.deepEqual(formatGoalRows([goal()], -2), [])
  })

  test('formats per-goal rows with counts and optional wave branch', () => {
    assert.deepEqual(
      formatGoalRows([
        goal('plan-3', { planned: 5, merged: 2, running: 1, ready: 1, needs_you: 0, failed: 0, wave_branch: 'wave/plan-3' }),
        goal('plan-4', { planned: 3, merged: 0, running: 2, ready: 0, needs_you: 1, failed: 1, wave_branch: null }),
      ]),
      [
        'plan-3 · 2/5 merged · 1 live · 1 ready · wave/plan-3',
        'plan-4 · 0/3 merged · 2 live · 0 ready · 1 needs you · 1 failed',
      ],
    )
  })

  test('caps rows at maxRows and truncates long lines safely', () => {
    const many = Array.from({ length: 6 }, (_, i) => goal(`g-${i}`))
    assert.equal(formatGoalRows(many).length, 4)
    assert.equal(formatGoalRows(many, 2).length, 2)
    assert.equal(formatGoalRows(many, NaN).length, 4)
    const longRow = formatGoalRows([goal('g-' + 'x'.repeat(150), { wave_branch: 'wave/\nbranch' })])[0]
    assert.ok(longRow.length <= 100)
    assert.ok(longRow.endsWith('...'))
    assert.ok(!/[\r\n\t]/.test(longRow))
  })
})

describe('filterGoalsForScope', () => {
  const snap = snapshot([], {
    goals: [
      goal('g-alpha', { project: 'repo-alpha' }),
      goal('g-beta', { project: 'repo-beta' }),
      goal('g-global', { project: null }),
    ],
  })

  test('returns all goals for global, matching project goals for project, and none for executor', () => {
    assert.deepEqual(filterGoalsForScope(snap, GLOBAL).map(g => g.goal_id), ['g-alpha', 'g-beta', 'g-global'])
    assert.deepEqual(filterGoalsForScope(snap, PROJECT).map(g => g.goal_id), ['g-alpha'])
    assert.deepEqual(filterGoalsForScope(snap, { role: 'project', project: null }), [])
    assert.deepEqual(filterGoalsForScope(snap, EXECUTOR), [])
    assert.deepEqual(filterGoalsForScope(null, GLOBAL), [])
  })
})

describe('Option A mission strip helpers', () => {
  const rg = (goal_id, overrides = {}) => ({
    goal_id, title: goal_id, project: 'my-app', wave_branch: null,
    planned: 8, running: 0, ready: 0, merged: 5, needs_you: 0, failed: 0, ...overrides,
  })

  describe('formatGoalBar', () => {
    test('8-cell bar math at 0%, 50%, 62%, 100%', () => {
      assert.deepEqual(formatGoalBar(0, 8), { bar: '░░░░░░░░', percent: 0 })
      assert.deepEqual(formatGoalBar(4, 8), { bar: '▓▓▓▓░░░░', percent: 50 })
      assert.deepEqual(formatGoalBar(5, 8), { bar: '▓▓▓▓▓░░░', percent: 62 })
      assert.deepEqual(formatGoalBar(8, 8), { bar: '▓▓▓▓▓▓▓▓', percent: 100 })
    })

    test('only a finished goal fills every cell, and any progress fills at least one', () => {
      assert.equal(formatGoalBar(99, 100).bar, '▓▓▓▓▓▓▓░')
      assert.equal(formatGoalBar(1, 100).bar, '▓░░░░░░░')
    })

    test('planned 0 reads as 0% and merged above planned clamps to 100%', () => {
      assert.deepEqual(formatGoalBar(0, 0), { bar: '░░░░░░░░', percent: 0 })
      assert.deepEqual(formatGoalBar(9, 8), { bar: '▓▓▓▓▓▓▓▓', percent: 100 })
    })
  })

  describe('sortGoalsForRail', () => {
    test('open goals come before completed goals and keep their order within each group', () => {
      const done1 = rg('done-1', { merged: 4, planned: 4 })
      const open1 = rg('open-1')
      const done2 = rg('done-2', { merged: 2, planned: 2 })
      const live = rg('live-1', { merged: 3, planned: 3, running: 1 })
      const stuck = rg('stuck-1', { merged: 3, planned: 3, needs_you: 1 })
      const broken = rg('broken-1', { merged: 3, planned: 3, failed: 1 })
      const ids = sortGoalsForRail([done1, open1, done2, live, stuck, broken]).map(g => g.goal_id)
      assert.deepEqual(ids, ['open-1', 'live-1', 'stuck-1', 'broken-1', 'done-1', 'done-2'])
    })

    test('ignores invalid goals and tolerates missing input', () => {
      assert.deepEqual(sortGoalsForRail(null), [])
      assert.deepEqual(sortGoalsForRail(undefined), [])
      assert.deepEqual(sortGoalsForRail([{ goal_id: '' }, rg('ok')]).map(g => g.goal_id), ['ok'])
    })
  })

  describe('formatGoalRail', () => {
    test('renders the documented example with owner', () => {
      const line = formatGoalRail([rg('v2-launch', { owner_planner: 'app-planner' }), rg('b'), rg('c')], 0)
      assert.equal(line, '[1/3] my-app · v2-launch  ▓▓▓▓▓░░░ 62% (5/8) · owner: app-planner')
    })

    test('returns null when no goal is in scope', () => {
      assert.equal(formatGoalRail([], 0), null)
      assert.equal(formatGoalRail(null, 0), null)
      assert.equal(formatGoalRail(undefined, 3), null)
    })

    test('omits the [i/N] prefix for a single goal and the project when absent', () => {
      assert.equal(formatGoalRail([rg('solo', { project: null, merged: 4 })], 0), 'solo  ▓▓▓▓░░░░ 50% (4/8)')
    })

    test('cycles with [1/N] prefix and wraps around in both directions', () => {
      const goals = [rg('a'), rg('b'), rg('c')]
      assert.match(formatGoalRail(goals, 0), /^\[1\/3\] my-app · a /)
      assert.match(formatGoalRail(goals, 1), /^\[2\/3\] my-app · b /)
      assert.match(formatGoalRail(goals, 2), /^\[3\/3\] my-app · c /)
      assert.match(formatGoalRail(goals, 3), /^\[1\/3\] my-app · a /)
      assert.match(formatGoalRail(goals, 7), /^\[2\/3\] my-app · b /)
      assert.match(formatGoalRail(goals, -1), /^\[3\/3\] my-app · c /)
      assert.match(formatGoalRail(goals, Number.NaN), /^\[1\/3\] my-app · a /)
    })

    test('selects from the sorted order so open goals are reached first', () => {
      const goals = [rg('shipped', { merged: 8 }), rg('building')]
      assert.match(formatGoalRail(goals, 0), /^\[1\/2\] my-app · building /)
      assert.match(formatGoalRail(goals, 1), /^\[2\/2\] my-app · shipped  ▓▓▓▓▓▓▓▓ 100% \(8\/8\)/)
    })

    test('owner is shown only when set and never prints null', () => {
      assert.ok(formatGoalRail([rg('a', { owner_planner: 'p1' })], 0).endsWith(' · owner: p1'))
      for (const owner of [null, undefined, '', '   ']) {
        const line = formatGoalRail([rg('a', { owner_planner: owner })], 0)
        assert.ok(!line.includes('owner'), line)
        assert.ok(!line.includes('null'), line)
      }
    })

    test('truncates the name, never the progress or owner, when width is tight', () => {
      const line = formatGoalRail([rg('a-very-long-goal-identifier-for-width', { owner_planner: 'app-planner' })], 0, 60)
      assert.ok(Array.from(line).length <= 60, line)
      assert.ok(line.includes('...'))
      assert.ok(line.endsWith('▓▓▓▓▓░░░ 62% (5/8) · owner: app-planner'))
    })

    test('hard-truncates when even the tail does not fit', () => {
      const line = formatGoalRail([rg('a', { owner_planner: 'app-planner' })], 0, 20)
      assert.ok(Array.from(line).length <= 20, line)
    })

    test('control characters in names cannot break the line', () => {
      const line = formatGoalRail([rg('a\nb', { project: 'p\tq', owner_planner: 'o\r\nw' })], 0)
      assert.ok(!/[\n\r\t]/.test(line), JSON.stringify(line))
    })
  })

  describe('owner_planner in state and card rows', () => {
    const snapshot = owner => JSON.stringify({
      version: 1, counts: {}, tasks: [],
      goals: [rg('g1', owner === undefined ? {} : { owner_planner: owner })],
    })

    test('parseStateJson preserves owner_planner', () => {
      assert.equal(parseStateJson(snapshot('app-planner')).goals[0].owner_planner, 'app-planner')
      assert.equal(parseStateJson(snapshot(null)).goals[0].owner_planner, null)
      assert.equal(parseStateJson(snapshot(undefined)).goals[0].owner_planner, undefined)
    })

    test('parseStateJson rejects a non-string owner_planner', () => {
      assert.equal(parseStateJson(snapshot(42)), null)
    })

    test('formatGoalRows appends the owner only when set', () => {
      assert.deepEqual(
        formatGoalRows([rg('g1', { owner_planner: 'app-planner', planned: 5, merged: 2 })]),
        ['g1 · 2/5 merged · 0 live · 0 ready · owner: app-planner'],
      )
      assert.deepEqual(
        formatGoalRows([rg('g1', { owner_planner: null, planned: 5, merged: 2 })]),
        ['g1 · 2/5 merged · 0 live · 0 ready'],
      )
    })
  })

  describe('badge and fleet status', () => {
    test('brand badge names the profile or stays plain', () => {
      assert.equal(formatBrandBadge('work'), 'PITLOOP [work]')
      assert.equal(formatBrandBadge('personal'), 'PITLOOP [personal]')
      assert.equal(formatBrandBadge(null), 'PITLOOP')
      assert.equal(formatBrandBadge(undefined), 'PITLOOP')
      assert.equal(formatBrandBadge('  '), 'PITLOOP')
    })

    test('fleet status shows live, ready, and needs-you without token clutter', () => {
      assert.equal(formatFleetStatus(3, 1, 0), '● 3 live · ✓ 1 ready · ▲ 0 needs-you')
      assert.equal(formatFleetStatus(0, 0, 0), '● idle · ✓ 0 ready · ▲ 0 needs-you')
      assert.ok(!/tok|cache/.test(formatFleetStatus(2, 2, 2)))
    })

    test('formatTokenCompact stays available for the expanded card', () => {
      assert.equal(formatTokenCompact({ today_total_tokens: 142_300, cache_hit_ratio: 0.76 }), '142k tok · 76% cache')
    })
  })
})

describe('Option 4 planner waits and compact goal card', () => {
  const goal = (goal_id, planned, merged, extra = {}) => ({
    goal_id, title: goal_id, project: 'repo-alpha', planned, merged,
    running: 0, ready: 0, needs_you: 0, failed: 0, ...extra,
  })
  const wait = (pane_id, updated_at, extra = {}) => ({
    pane_id, session: null, planner_name: `${pane_id}-planner`, project: null, harness: 'claude',
    reason: 'waiting for your answer', updated_at, ...extra,
  })
  const base = { version: 1, counts: {}, tasks: [] }

  test('parseStateJson keeps planner_waits absent when absent and drops malformed entries', () => {
    assert.equal(parseStateJson(JSON.stringify(base)).planner_waits, undefined)
    const parsed = parseStateJson(JSON.stringify({
      ...base, planner_waits: [wait('w1:p1', '2026-12-10T10:00:00Z'), { pane_id: 3 }, null],
    }))
    assert.deepEqual(parsed.planner_waits.map(item => item.pane_id), ['w1:p1'])
    assert.deepEqual(parseStateJson(JSON.stringify({ ...base, planner_waits: 'nope' })).planner_waits, [])
  })

  test('formatThinRail uses hairline glyphs and never fills a partial goal', () => {
    assert.deepEqual(formatThinRail(1, 3), { filled: '━━', empty: '────' })
    assert.deepEqual(formatThinRail(0, 3), { filled: '', empty: '──────' })
    assert.deepEqual(formatThinRail(3, 3), { filled: '━━━━━━', empty: '' })
    assert.deepEqual(formatThinRail(2, 0), { filled: '━━━━━━', empty: '' })
    const partial = formatThinRail(99, 100)
    assert.equal(partial.empty, '─')
    assert.doesNotMatch(formatThinRail(1, 3).filled + formatThinRail(1, 3).empty, /[░▓█]/)
  })

  test('selectActiveGoals hides only fully merged, quiet goals', () => {
    const goals = [
      goal('done', 3, 3), goal('open', 3, 1), goal('done-but-running', 3, 3, { running: 1 }),
      goal('done-but-blocked', 3, 3, { needs_you: 1 }), goal('done-but-failed', 3, 3, { failed: 1 }),
      goal('empty', 0, 0),
    ]
    assert.deepEqual(selectActiveGoals(goals).map(item => item.goal_id),
      ['open', 'done-but-running', 'done-but-blocked', 'done-but-failed', 'empty'])
    assert.deepEqual(selectActiveGoals(null), [])
  })

  test('formatOption4GoalRows aligns rows, focuses with a marker, and shows owner', () => {
    const rows = formatOption4GoalRows([
      goal('plan-3', 5, 2, { owner_planner: 'app-planner' }),
      goal('plan-40', 3, 1),
      goal('plan-5', 4, 0),
    ], 1)
    assert.deepEqual(rows.map(row => row.focused), [false, true, false])
    assert.deepEqual(rows.map(row => row.marker), ['  ', '▸', '  '])
    assert.equal(rows[0].text, '  repo-alpha · plan-3   ━━────  40% (2/5) · app-planner')
    assert.equal(rows[1].text, '▸ repo-alpha · plan-40  ━━────  33% (1/3)')
    assert.equal(rows[2].text, '  repo-alpha · plan-5   ──────  0% (0/4)')
    assert.equal(rows[1].label, '▸ repo-alpha · plan-40')
    assert.equal(rows[0].label, '  repo-alpha · plan-3 ')
    assert.equal(rows[1].stats, '33% (1/3)')
    assert.equal(rows[1].percent, 33)
    assert.equal(rows[1].fraction, '1/3')
    assert.equal(rows[0].owner, 'app-planner')
  })

  test('formatOption4GoalRows pages by three, wraps focus, and respects width', () => {
    const goals = ['a', 'b', 'c', 'd', 'e'].map(id => goal(id, 4, 1))
    assert.equal(formatOption4GoalRows(goals, 0).length, 3)
    const second = formatOption4GoalRows(goals, 4)
    assert.deepEqual(second.map(row => row.name), ['repo-alpha · d', 'repo-alpha · e'])
    assert.equal(second[1].focused, true)
    assert.equal(formatOption4GoalRows(goals, -1)[1].focused, true)
    assert.deepEqual(formatOption4GoalRows([], 0), [])
    const long = formatOption4GoalRows([goal('x'.repeat(80), 4, 1)], 0, 3, 50)
    assert.ok(Array.from(long[0].text).length <= 50)
    assert.match(long[0].name, /\.\.\.$/)
  })

  test('formatOption4GoalDetail shows title, wave and merge breakdown only', () => {
    assert.equal(
      formatOption4GoalDetail(goal('plan-3', 5, 2, { title: 'Goals UI', wave_branch: 'wave/plan-3', running: 2, ready: 1 })),
      '  Goals UI · wave/plan-3 · 2/5 merged',
    )
    assert.equal(
      formatOption4GoalDetail(goal('p', 3, 1, { title: 'T', needs_you: 1, failed: 2 })),
      '  T · 1/3 merged · 1 needs you · 2 failed',
    )
  })

  test('formatOption4GoalRows budgets a long owner inside maxWidth', () => {
    const owner = 'a-very-long-owner-planner-name-that-would-overflow'
    for (const maxWidth of [40, 60, 86]) {
      const rows = formatOption4GoalRows([goal('plan-3', 5, 2, { owner_planner: owner }), goal('plan-4', 3, 1)], 0, 3, maxWidth)
      for (const row of rows) assert.ok(Array.from(row.text).length <= maxWidth, `${maxWidth}: ${row.text}`)
      assert.ok(rows[0].owner.length < owner.length)
    }
    const wide = formatOption4GoalRows([goal('plan-3', 5, 2, { owner_planner: 'app-planner' })], 0, 3, 86)
    assert.equal(wide[0].owner, 'app-planner')
  })

  test('selectPlannerWaits excludes own pane, drops stale rows, and sorts newest first', () => {
    const now = Date.parse('2026-12-10T12:00:00Z')
    const snap = { planner_waits: [
      wait('w1:p1', '2026-12-10T11:00:00Z'), wait('w2:p2', '2026-12-10T11:58:00Z'),
      wait('self', '2026-12-10T11:59:00Z'), wait('old', '2026-12-01T00:00:00Z'),
      wait('bad', 'not-a-date'),
    ] }
    assert.deepEqual(selectPlannerWaits(snap, { excludePaneId: 'self', nowMs: now }).map(item => item.pane_id),
      ['w2:p2', 'w1:p1'])
    assert.deepEqual(selectPlannerWaits(null), [])
    assert.deepEqual(selectPlannerWaits({}), [])
    const many = { planner_waits: ['a', 'b', 'c', 'd'].map((id, n) => wait(id, `2026-12-10T11:0${n}:00Z`)) }
    assert.equal(selectPlannerWaits(many, { nowMs: now }).length, 3)
  })

  test('formatPlannerWaitRow and header status carry no executor or token clutter', () => {
    const now = Date.parse('2026-12-10T12:00:00Z')
    assert.equal(
      formatPlannerWaitRow(wait('w2:p2', '2026-12-10T11:58:00Z', { planner_name: 'billing-api-planner' }), now),
      '▸ billing-api-planner (w2:p2) · waiting for your answer · 2m',
    )
    assert.equal(formatOption4Status(1, 3), '▲ 1 planner waiting')
    assert.equal(formatOption4Status(2, 0), '▲ 2 planners waiting')
    assert.equal(formatOption4Status(0, 2), '2 active goals')
    assert.equal(formatOption4Status(0, 1), '1 active goal')
    assert.equal(formatOption4Status(0, 0), 'all planners clear')
    for (const text of [formatOption4Status(0, 2), formatOption4Status(1, 2)]) {
      assert.doesNotMatch(text, /live|ready|needs-you|tokens/)
    }
  })
})
