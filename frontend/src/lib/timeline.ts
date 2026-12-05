// Turns the flat list of chat rows into what the message list draws: time separators,
// system lines and bubble groups. Pure, so it can be tested without a browser.

export interface TimelineRow {
  key: string
  id: number | null
  author: string
  created_at: string
  meta: { end?: boolean, imported?: boolean, [key: string]: unknown }
}

export type GroupPosition = 'single' | 'first' | 'middle' | 'last'

export type TimelineItem<R extends TimelineRow> =
  | { kind: 'time', key: string, label: string }
  | { kind: 'system', key: string, text: string }
  | { kind: 'row', key: string, row: R, position: GroupPosition }

export interface TimelineText {
  importStart: string
  importEnd: string
  roundEnd: (author: string) => string
}

/** Gap after which a new time separator is shown and bubble groups break. */
export const TIME_GAP_MS = 5 * 60 * 1000

export function timeLabel(at: Date, now: Date = new Date()): string {
  const clock = at.toLocaleTimeString('zh-CN', { hour: '2-digit', minute: '2-digit', hour12: false })
  const day = (date: Date) => new Date(date.getFullYear(), date.getMonth(), date.getDate()).getTime()
  const days = Math.round((day(now) - day(at)) / 86_400_000)
  if (days === 0) return `今天 ${clock}`
  if (days === 1) return `昨天 ${clock}`
  const date = `${at.getMonth() + 1}月${at.getDate()}日`
  if (at.getFullYear() === now.getFullYear()) return `${date} ${clock}`
  return `${at.getFullYear()}年${date} ${clock}`
}

export function buildTimeline<R extends TimelineRow>(
  rows: readonly R[],
  text: TimelineText,
  authorName: (id: string) => string,
  now: Date = new Date(),
): TimelineItem<R>[] {
  const items: TimelineItem<R>[] = []
  let previous: R | undefined
  // Drafts and pending rows carry this browser's clock, which may disagree with the server.
  // They never get their own separator; they simply follow the last stored message.
  let lastTime: number | undefined
  let breakGroup = true
  let lastRow: Extract<TimelineItem<R>, { kind: 'row' }> | undefined

  const closeGroup = () => { breakGroup = true }

  for (const row of rows) {
    const stored = row.id !== null
    const imported = row.meta.imported === true
    const wasImported = previous?.meta.imported === true

    if (stored && imported && !wasImported) {
      closeGroup()
      items.push({ kind: 'system', key: `import-start-${row.key}`, text: text.importStart })
    } else if (previous && wasImported && !imported) {
      closeGroup()
      items.push({ kind: 'system', key: `import-end-${row.key}`, text: text.importEnd })
    }

    if (stored) {
      const at = Date.parse(row.created_at)
      const newDay = lastTime !== undefined && new Date(at).toDateString() !== new Date(lastTime).toDateString()
      if (Number.isFinite(at) && (lastTime === undefined || newDay || at - lastTime >= TIME_GAP_MS)) {
        closeGroup()
        items.push({ kind: 'time', key: `time-${row.key}`, label: timeLabel(new Date(at), now) })
      }
      if (Number.isFinite(at)) lastTime = at
    }

    const joins = !breakGroup && lastRow !== undefined && lastRow.row.author === row.author
    if (joins) {
      lastRow!.position = lastRow!.position === 'single' ? 'first' : 'middle'
    }
    const item = { kind: 'row' as const, key: row.key, row, position: (joins ? 'last' : 'single') as GroupPosition }
    items.push(item)
    lastRow = item
    breakGroup = false

    if (row.meta.end === true) {
      closeGroup()
      items.push({ kind: 'system', key: `end-${row.key}`, text: text.roundEnd(authorName(row.author)) })
    }
    previous = row
  }
  if (previous?.meta.imported === true) {
    items.push({ kind: 'system', key: 'import-end-tail', text: text.importEnd })
  }
  return items
}
