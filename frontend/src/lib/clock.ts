/**
 * Wall-clock helpers pinned to the room's display time zone, so everyone sees
 * the same times regardless of their browser's local zone.
 * Change DISPLAY_TIME_ZONE (an IANA name) to move the whole room to another zone.
 */
export const DISPLAY_TIME_ZONE = 'Asia/Shanghai'

export interface WallClock { year: number; month: number; day: number; hour: number; minute: number }

const partsFormat = new Intl.DateTimeFormat('en-US', {
  timeZone: DISPLAY_TIME_ZONE,
  year: 'numeric', month: 'numeric', day: 'numeric',
  hour: 'numeric', minute: 'numeric', hourCycle: 'h23',
})

export function wallClock(at: Date): WallClock {
  const out: Record<string, number> = {}
  for (const p of partsFormat.formatToParts(at)) if (p.type !== 'literal') out[p.type] = Number(p.value)
  return { year: out.year, month: out.month, day: out.day, hour: out.hour % 24, minute: out.minute }
}

const pad = (n: number) => String(n).padStart(2, '0')

/** "HH:MM" in the display zone. */
export function clockText(at: Date): string {
  const w = wallClock(at)
  return `${pad(w.hour)}:${pad(w.minute)}`
}

/** "YYYY/M/D HH:MM:SS" in the display zone. */
export function fullTimeText(at: Date): string {
  return at.toLocaleString('zh-CN', { timeZone: DISPLAY_TIME_ZONE, hour12: false })
}

/** Day index (days since epoch) of the display-zone calendar date. */
export function dayNumber(at: Date): number {
  const w = wallClock(at)
  return Math.round(Date.UTC(w.year, w.month - 1, w.day) / 86_400_000)
}
