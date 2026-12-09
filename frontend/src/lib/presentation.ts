import type { Member, ScheduleEntry } from './protocol'

// Muted, warm-leaning hues: they tint avatars and names, never whole bubbles.
const palette = ['#c0704a', '#6f8f5e', '#5f7fa0', '#9a6a9a', '#b08a3e', '#4f8c86']

export function memberColor(member: Member): string {
  if (member.color && /^#[\da-f]{6}$/i.test(member.color)) return member.color
  let hash = 0
  for (const char of member.id) hash = (hash * 31 + char.charCodeAt(0)) | 0
  return palette[(hash >>> 0) % palette.length]!
}

export function initials(name: string): string {
  const chars = Array.from(name.trim())
  // One CJK character reads as a name on its own; Latin names take their initials.
  if (/\p{Script=Han}|\p{Script=Hiragana}|\p{Script=Katakana}|\p{Script=Hangul}/u.test(chars[0] ?? '')) return chars[0]!
  const words = name.trim().split(/\s+/).filter(Boolean)
  const letters = words.length > 1 ? words.slice(0, 2).map((word) => Array.from(word)[0]) : chars.slice(0, 1)
  return letters.join('').toLocaleUpperCase()
}

export function summary(body: string): string {
  // A one-line preview: drop code fences and the common markdown punctuation.
  const plain = body
    .replace(/```[^\n]*\n?/g, '')
    .replace(/!?\[([^\]]*)\]\([^)]*\)/g, '$1')
    .replace(/(^|\s)[>#-]+\s/g, '$1')
    .replace(/[*_`~]+/g, '')
  return plain.replace(/\s+/g, ' ').trim().slice(0, 90) || '（空消息）'
}

export function mentionParts(body: string, members: Member[]) {
  const names = members.flatMap((member) => [
    {
      text: member.display_name,
      boundary: false,
    },
    {
      text: member.id,
      boundary: true,
    },
  ]).filter((name) => name.text)
    .sort((a, b) => b.text.length - a.text.length)
    .map((name) => name.text.replace(/[.*+?^${}()|[\]\\]/g, '\\$&')
      + (name.boundary ? '(?![\\p{L}\\p{N}_-])' : ''))
  if (!names.length) return [{
    text: body,
    mention: false,
  }]
  // Match backend/chat.py: display names are literal prefixes; ids require a boundary.
  const expression = new RegExp(`@(?:${names.join('|')})`, 'giu')
  const parts: {
    text: string
    mention: boolean
  }[] = []
  let end = 0
  for (const match of body.matchAll(expression)) {
    const index = match.index!
    if (index > end) parts.push({
      text: body.slice(end, index),
      mention: false,
    })
    parts.push({
      text: match[0],
      mention: true,
    })
    end = index + match[0].length
  }
  if (end < body.length) parts.push({
    text: body.slice(end),
    mention: false,
  })
  return parts
}

export type PresenceTone = 'thinking' | 'typing' | 'idle' | 'resting' | 'online' | 'away'

interface PresenceState {
  me: string
  online: string[]
  typing: string[]
  activity: Record<string, string>
  schedule?: Record<string, ScheduleEntry>
}

/** The time is the room's wall clock, as the server wrote it. */
function restingLabel(rest: ScheduleEntry): string {
  const time = rest.next_online_at?.match(/T(\d{2}):(\d{2})/)
  const label = rest.asleep_at ? '睡了' : '休息中'
  const action = rest.asleep_at ? '醒' : '回来'
  return time ? `${label} · ${Number(time[1])}:${time[2]} ${action}` : label
}

/** The wake button's hint: resting members can still be woken on purpose. */
export function wakeHint(state: PresenceState, member: Member): string {
  const rest = state.schedule?.[member.id]
  if (!rest || rest.online) return `叫醒${member.display_name}`
  return `${member.display_name}${rest.asleep_at ? '睡着了' : '在休息'}，按一下把人叫起来`
}

/** The wall-clock "H:MM" of a server timestamp, as the room's clock wrote it. */
function clock(stamp: string): string | null {
  const time = stamp.match(/T(\d{2}):(\d{2})/)
  return time ? `${Number(time[1])}:${time[2]}` : null
}

/** An online agent's life line: what they wrote about themselves, and when they rest next. */
export function lifeLine(state: PresenceState, member: Member, now = Date.now()): string {
  const parts = [member.status?.text || '在客厅']
  const rest = state.schedule?.[member.id]?.next_rest_at
  if (rest && Date.parse(rest) > now) {
    const time = clock(rest)
    const hour = Number(rest.match(/T(\d{2})/)?.[1])
    if (time) parts.push(`${time} ${hour >= 19 || hour < 5 ? '睡' : '休息'}`)
  }
  return parts.join(' · ')
}

/** What a member is up to right now, as a short label and a tone for the status dot. */
export function presence(state: PresenceState, member: Member): { label: string, tone: PresenceTone } {
  if (state.activity[member.id] === 'thinking') return { label: '在想…', tone: 'thinking' }
  if (state.typing.includes(member.id)) return { label: '正在输入…', tone: 'typing' }
  const rest = state.schedule?.[member.id]
  if (rest && !rest.online) return { label: restingLabel(rest), tone: 'resting' }
  if (member.kind === 'agent') return { label: '空闲', tone: 'idle' }
  if (member.id === state.me || state.online.includes(member.id)) return { label: '在线', tone: 'online' }
  return { label: '不在', tone: 'away' }
}

/** Join names the Chinese way: 甲、乙和丙. */
export function joinNames(list: string[]): string {
  if (list.length <= 1) return list.join('')
  return `${list.slice(0, -1).join('、')}和${list.at(-1)}`
}

export function money(usd: number | null | undefined): string {
  if (usd == null) return ''
  return usd < 0.01 && usd > 0 ? '<$0.01' : `$${usd.toFixed(2)}`
}

export function ago(at: string, now = Date.now()): string {
  const minutes = Math.round((now - Date.parse(at)) / 60000)
  if (minutes < 1) return '刚刚'
  if (minutes < 60) return `${minutes} 分钟前`
  const hours = Math.round(minutes / 60)
  if (hours < 24) return `${hours} 小时前`
  return `${Math.round(hours / 24)} 天前`
}

export const RUN_STATUS: Record<string, string> = {
  running: '进行中',
  ok: '说了话',
  pass: '没说话',
  stopped: '被叫停',
  timeout: '超时',
  error: '出错',
  interrupted: '被中断',
}

export function duration(start: string, end: string | null): string {
  if (!end) return ''
  const seconds = Math.max(0, Math.round((Date.parse(end) - Date.parse(start)) / 1000))
  return seconds < 60 ? `${seconds} 秒` : `${Math.floor(seconds / 60)} 分 ${seconds % 60} 秒`
}
