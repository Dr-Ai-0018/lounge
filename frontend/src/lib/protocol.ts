// Wire contract: guide/protocol.md. The backend emits null for unset colors/client ids.
export interface Member {
  id: string
  display_name: string
  kind: 'human' | 'agent'
  color?: string | null
  /** A chosen picture or emoji; null or missing shows the initials. */
  avatar?: Avatar | null
  /** A line the member wrote about what they are up to; null or missing when cleared. */
  status?: { text: string, set_at: string } | null
}

export type Avatar = { type: 'image', url: string } | { type: 'emoji', emoji: string }

export interface Room {
  name: string
  reactions: string[]
  /** Muted: messages are stored but wake nobody. Older servers omit it. */
  quiet?: boolean
}

/** A member's wake window right now; members without a window are always online. */
export interface ScheduleEntry {
  online: boolean
  next_online_at: string | null
  asleep_at?: string
  /** While online: when the current stretch ends (a nap, or the usual bedtime). */
  next_rest_at?: string
}

export interface Limits {
  turns_per_day: number
  turns_used_today: number
}

export type RunStatus = 'running' | 'ok' | 'pass' | 'stopped' | 'timeout' | 'error' | 'interrupted'

export interface LastRun {
  started_at: string
  finished_at: string | null
  status: RunStatus
  trigger: 'human' | 'agent' | 'self'
}

export interface AgentStats {
  runs_today: number
  turns_today: number
  cost_today_usd: number | null
  last_run: LastRun | null
}

export interface Run extends LastRun {
  id: number
  message_id: number | null
  cost_usd: number | null
  error: string | null
}

export interface Message {
  id: number
  author: string
  body: string
  reply_to: number | null
  created_at: string
  meta: {
    mentions?: string[]
    end?: boolean
    imported?: boolean
    run_id?: number
    thought_ms?: number
    [key: string]: unknown
  }
  /** emoji → member ids, in reaction order. Older servers omit it. */
  reactions?: Record<string, string[]>
}

export type Activity = 'thinking' | 'typing'

// The current wake engine uses integer database ids; the guide leaves this type open.
export type RunId = number | string

export type ServerEvent =
  | {
      type: 'snapshot'
      me: string
      room?: Room
      members: Member[]
      online: string[]
      typing: string[]
      activity?: Record<string, Activity>
      limits?: Limits
      agents?: Record<string, AgentStats>
      schedule?: Record<string, ScheduleEntry>
      messages: Message[]
      has_more: boolean
    }
  | {
      type: 'message.created'
      message: Message
      client_id?: string | null
      run_id?: RunId
    }
  | {
      type: 'message.discarded'
      run_id: RunId
      author: string
      reason?: 'stopped' | null
    }
  | {
      type: 'agent.stats'
      member_id: string
      stats: AgentStats
    }
  | {
      type: 'limits'
      limits: Limits
    }
  | {
      type: 'room.updated'
      room: Room
    }
  | {
      type: 'runs'
      member_id: string
      runs: Run[]
    }
  | {
      type: 'typing'
      members: string[]
    }
  | {
      type: 'schedule.updated'
      schedule: Record<string, ScheduleEntry>
    }
  | {
      type: 'member.updated'
      member: Member
    }
  | {
      type: 'presence'
      online: string[]
    }
  | {
      type: 'activity'
      members: Record<string, Activity>
    }
  | {
      type: 'reaction.updated'
      message_id: number
      reactions: Record<string, string[]>
    }
  | {
      type: 'history'
      messages: Message[]
      has_more: boolean
    }
  | {
      type: 'error'
      code: string
      message: string
      client_id?: string | null
    }

export type ClientEvent =
  | {
      type: 'message.send'
      body: string
      reply_to?: number
      client_id?: string
    }
  | {
      type: 'typing'
      on: boolean
    }
  | {
      type: 'history.before'
      before_id: number
    }
  | {
      type: 'reaction.toggle'
      message_id: number
      emoji: string
    }
  | { type: 'agent.stop', member_id: string }
  | { type: 'agent.wake', member_id: string }
  | { type: 'room.quiet', quiet: boolean }
  | { type: 'runs.list', member_id: string }

function object(value: unknown): value is Record<string, unknown> {
  return typeof value === 'object' && value !== null && !Array.isArray(value)
}

function strings(value: unknown): value is string[] {
  return Array.isArray(value) && value.every((item) => typeof item === 'string')
}

function message(value: unknown): value is Message {
  return object(value)
    && Number.isInteger(value.id)
    && typeof value.author === 'string'
    && typeof value.body === 'string'
    && (value.reply_to === null || Number.isInteger(value.reply_to))
    && typeof value.created_at === 'string'
    && Number.isFinite(Date.parse(value.created_at))
    && object(value.meta)
    && (value.reactions === undefined || reactions(value.reactions))
}

function reactions(value: unknown): value is Record<string, string[]> {
  return object(value) && Object.values(value).every(strings)
}

function activity(value: unknown): value is Record<string, Activity> {
  return object(value) && Object.values(value).every((state) => state === 'thinking' || state === 'typing')
}

function schedule(value: unknown): value is Record<string, ScheduleEntry> {
  return object(value) && Object.values(value).every((entry) => object(entry)
    && typeof entry.online === 'boolean'
    && (entry.next_online_at === null || typeof entry.next_online_at === 'string')
    && (entry.asleep_at === undefined || typeof entry.asleep_at === 'string')
    && (entry.next_rest_at === undefined || typeof entry.next_rest_at === 'string'))
}

function messages(value: unknown): value is Message[] {
  return Array.isArray(value) && value.every(message)
}

function member(value: unknown): value is Member {
  return object(value)
    && typeof value.id === 'string'
    && typeof value.display_name === 'string'
    && (value.kind === 'human' || value.kind === 'agent')
    && (value.color == null || typeof value.color === 'string')
    && (value.avatar == null || avatar(value.avatar))
    && (value.status == null || (object(value.status)
      && typeof value.status.text === 'string' && typeof value.status.set_at === 'string'))
}

function avatar(value: unknown): value is Avatar {
  return object(value) && (
    (value.type === 'image' && typeof value.url === 'string' && value.url.startsWith('/avatars/'))
    || (value.type === 'emoji' && typeof value.emoji === 'string' && value.emoji.length > 0))
}

function room(value: unknown): value is Room {
  return object(value) && typeof value.name === 'string' && strings(value.reactions)
}

function limits(value: unknown): value is Limits {
  return object(value) && Number.isInteger(value.turns_per_day) && Number.isInteger(value.turns_used_today)
}

function stats(value: unknown): value is AgentStats {
  return object(value) && Number.isInteger(value.runs_today) && Number.isInteger(value.turns_today)
    && (value.cost_today_usd === null || typeof value.cost_today_usd === 'number')
    && (value.last_run === null || (object(value.last_run) && typeof value.last_run.status === 'string'))
}

function runId(value: unknown): value is RunId {
  return typeof value === 'string' || Number.isSafeInteger(value)
}

export function parseServerEvent(raw: string): ServerEvent | null {
  const value: unknown = JSON.parse(raw)
  if (!object(value)) return null
  switch (value.type) {
    case 'snapshot':
      if (typeof value.me !== 'string'
        || !Array.isArray(value.members) || !value.members.every(member)
        || !strings(value.online) || !strings(value.typing)
        || !messages(value.messages) || typeof value.has_more !== 'boolean'
        || (value.room !== undefined && !room(value.room))
        || (value.activity !== undefined && !activity(value.activity))
        || (value.limits !== undefined && !limits(value.limits))
        || (value.schedule !== undefined && !schedule(value.schedule))
        || (value.agents !== undefined && !(object(value.agents) && Object.values(value.agents).every(stats)))) return null
      break
    case 'message.created':
      if (!message(value.message)
        || (value.client_id != null && typeof value.client_id !== 'string')
        || (value.run_id !== undefined && !runId(value.run_id))) return null
      break
    case 'message.discarded':
      if (!runId(value.run_id) || typeof value.author !== 'string') return null
      break
    case 'agent.stats':
      if (typeof value.member_id !== 'string' || !stats(value.stats)) return null
      break
    case 'limits':
      if (!limits(value.limits)) return null
      break
    case 'room.updated':
      if (!room(value.room)) return null
      break
    case 'runs':
      if (typeof value.member_id !== 'string' || !Array.isArray(value.runs)
        || !value.runs.every((run) => object(run) && Number.isInteger(run.id) && typeof run.status === 'string')) return null
      break
    case 'typing':
      if (!strings(value.members)) return null
      break
    case 'schedule.updated':
      if (!schedule(value.schedule)) return null
      break
    case 'member.updated':
      if (!member(value.member)) return null
      break
    case 'presence':
      if (!strings(value.online)) return null
      break
    case 'activity':
      if (!activity(value.members)) return null
      break
    case 'reaction.updated':
      if (!Number.isInteger(value.message_id) || !reactions(value.reactions)) return null
      break
    case 'history':
      if (!messages(value.messages) || typeof value.has_more !== 'boolean') return null
      break
    case 'error':
      if (typeof value.code !== 'string' || typeof value.message !== 'string'
        || (value.client_id != null && typeof value.client_id !== 'string')) return null
      break
    default:
      return null
  }
  return value as unknown as ServerEvent
}
