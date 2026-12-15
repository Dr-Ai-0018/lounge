import assert from 'node:assert/strict'
import { readFileSync } from 'node:fs'
import { createRequire } from 'node:module'
import { test } from 'node:test'
import vm from 'node:vm'
import ts from 'typescript'

const require = createRequire(import.meta.url)

function load(name, imports = {}) {
  const source = readFileSync(new URL(`../src/lib/${name}.ts`, import.meta.url), 'utf8')
  const compiled = ts.transpileModule(source, {
    compilerOptions: { module: ts.ModuleKind.CommonJS, target: ts.ScriptTarget.ES2022, esModuleInterop: true },
  }).outputText
  const context = {
    exports: {},
    Date,
    require: (path) => {
      assert.ok(path in imports, `Unexpected import: ${path}`)
      return imports[path]
    },
  }
  vm.runInNewContext(compiled, context)
  return context.exports
}

const presentation = load('presentation')
const protocol = load('protocol')
const markdown = load('markdown', { 'markdown-it': require('markdown-it'), './presentation': presentation })
const clock = load('clock')
const timeline = load('timeline', { './clock': clock })

const members = [
  { id: 'alex', display_name: 'Alex', kind: 'human' },
  { id: 'willow', display_name: 'Willow', kind: 'agent' },
]

test('schedule events display sleep separately from a scheduled break', () => {
  const state = { activity: {}, typing: [], schedule: {} }
  const rest = { online: false, next_online_at: '2026-01-07T08:30:00+08:00' }
  const parseSchedule = (entry) => protocol.parseServerEvent(JSON.stringify({
    type: 'schedule.updated',
    schedule: { willow: entry },
  }))
  state.schedule = parseSchedule(rest).schedule
  assert.equal(presentation.presence(state, members[1]).label, '休息中 · 8:30 回来')
  state.schedule = parseSchedule({ ...rest, asleep_at: '2026-01-06T22:15:00+08:00' }).schedule
  assert.equal(presentation.presence(state, members[1]).label, '睡了 · 8:30 醒')
  assert.equal(parseSchedule({ ...rest, asleep_at: true }), null)
})

test('online agents show their own status and when they rest next', () => {
  const now = Date.parse('2026-01-07T10:00:00+08:00')
  const willow = { ...members[1], status: { text: '在翻昨天的聊天', set_at: '2026-01-07T01:00:00Z' } }
  const state = { activity: {}, typing: [], schedule: { willow: { online: true, next_online_at: null, next_rest_at: '2026-01-07T13:30:00+08:00' } } }
  assert.equal(presentation.lifeLine(state, willow, now), '在翻昨天的聊天 · 13:30 休息')
  state.schedule.willow.next_rest_at = '2026-01-08T01:00:00+08:00'
  assert.equal(presentation.lifeLine(state, { ...willow, status: null }, now), '在客厅 · 1:00 睡')
  state.schedule.willow.next_rest_at = '2026-01-07T09:00:00+08:00'
  assert.equal(presentation.lifeLine(state, willow, now), '在翻昨天的聊天')
  const event = protocol.parseServerEvent(JSON.stringify({ type: 'member.updated', member: { ...willow, status: { text: 1 } } }))
  assert.equal(event, null)
})

test('markdown never renders raw html, scripts or javascript: links', () => {
  const html = markdown.renderMarkdown([
    '<img src=x onerror="alert(1)">',
    '<script>alert(2)</script>',
    '[click](javascript:alert(3))',
    '[data](data:text/html;base64,PHNjcmlwdD4=)',
    '![pic](https://example.com/a.png)',
  ].join('\n\n'), members)
  assert.doesNotMatch(html, /<img|<script|href="javascript:|href="data:/i)
  assert.match(html, /&lt;img src=x onerror=/)
})

test('markdown links open safely in a new tab and code blocks get a copy button', () => {
  const html = markdown.renderMarkdown('see https://example.com\n\n```py\nprint("<b>")\n```', members)
  assert.match(html, /<a href="https:\/\/example.com" target="_blank" rel="noopener noreferrer nofollow">/)
  assert.match(html, /class="code-copy"/)
  assert.match(html, /print\(&quot;&lt;b&gt;&quot;\)/)
})

test('mentions are highlighted in text but not inside code', () => {
  const html = markdown.renderMarkdown('hi @Willow and `@willow`', members)
  assert.match(html, /<span class="mention">@Willow<\/span>/)
  assert.match(html, /<code>@willow<\/code>/)
})

const T = (minutes) => new Date(Date.UTC(2026, 0, 1, 12, minutes)).toISOString()
const row = (id, author, minutes, meta = {}) => ({ key: `m${id}`, id, author, created_at: T(minutes), meta })
const text = { importStart: 'IMPORT', importEnd: 'MOVED IN', roundEnd: (name) => `${name} END` }
const kinds = (items) => [...items].map((item) => item.kind === 'row' ? `${item.row.key.replace(/^m/, '')}:${item.position}` : item.kind === 'time' ? 'time' : item.text)

test('timeline groups consecutive messages and breaks on gaps, authors and system lines', () => {
  const items = timeline.buildTimeline([
    row(1, 'alex', 0), row(2, 'alex', 1), row(3, 'alex', 2),
    row(4, 'willow', 3),
    row(5, 'willow', 20), row(6, 'willow', 21, { end: true }),
    row(7, 'willow', 22),
  ], text, (id) => id)
  assert.deepEqual(kinds(items), [
    'time', '1:first', '2:middle', '3:last', '4:single',
    'time', '5:first', '6:last', 'willow END', '7:single',
  ])
})

test('imported history is framed and pending rows follow without their own time separator', () => {
  const pending = { key: 'd', id: null, author: 'willow', created_at: T(-600), meta: {} }
  const items = timeline.buildTimeline([
    row(1, 'alex', 0, { imported: true }), row(2, 'alex', 1, { imported: true }),
    row(3, 'alex', 2), pending,
  ], text, (id) => id)
  assert.deepEqual(kinds(items), ['IMPORT', 'time', '1:first', '2:last', 'MOVED IN', '3:single', 'd:single'])
})

test('time labels say today, yesterday, a date, or a dated year', () => {
  // Times are given in UTC; the room always shows them in UTC+8.
  const at = (y, m, d, h, min) => new Date(Date.UTC(y, m, d, h - 8, min))
  const now = at(2026, 11, 5, 20, 0)
  assert.equal(timeline.timeLabel(at(2026, 11, 5, 19, 53), now), '今天 19:53')
  assert.equal(timeline.timeLabel(at(2026, 11, 4, 8, 10), now), '昨天 08:10')
  assert.equal(timeline.timeLabel(at(2026, 11, 1, 21, 0), now), '12月1日 21:00')
  assert.equal(timeline.timeLabel(at(2025, 11, 1, 21, 0), now), '2025年12月1日 21:00')
})

test('clock shows UTC+8 regardless of the browser zone', () => {
  const lateUtc = new Date(Date.UTC(2026, 11, 14, 16, 19)) // 00:19 on the 15th in UTC+8
  assert.equal(clock.clockText(lateUtc), '00:19')
  assert.equal(timeline.timeLabel(lateUtc, new Date(Date.UTC(2026, 11, 15, 2, 0))), '今天 00:19')
  assert.deepEqual({ ...clock.wallClock(lateUtc) }, { year: 2026, month: 12, day: 15, hour: 0, minute: 19 })
})

test('Shanghai midnight starts a separator and trailing imported history is closed', () => {
  const late = {
    ...row(1, 'alex', 0, { imported: true }),
    created_at: '2026-01-01T15:59:00Z',
  }
  const early = {
    ...row(2, 'alex', 0, { imported: true }),
    created_at: '2026-01-01T16:01:00Z',
  }
  assert.deepEqual(kinds(timeline.buildTimeline([late, early], text, (id) => id)), [
    'IMPORT', 'time', '1:single', 'time', '2:single', 'MOVED IN',
  ])
})

test('midnight elsewhere does not split a group on the same Shanghai day', () => {
  for (const offset of ['Z', '-08:00', '+13:00']) {
    const messages = [
      { ...row(1, 'alex', 0), created_at: `2026-01-01T23:59:00${offset}` },
      { ...row(2, 'alex', 0), created_at: `2026-01-02T00:01:00${offset}` },
    ]
    assert.deepEqual(kinds(timeline.buildTimeline(messages, text, (id) => id)), ['time', '1:first', '2:last'])
  }
})

