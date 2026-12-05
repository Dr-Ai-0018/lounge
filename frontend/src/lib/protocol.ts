// Wire contract: guide/protocol.md. The backend emits null for unset colors/client ids.
export interface Member {
  id: string
  display_name: string
  kind: 'human' | 'agent'
  color?: string | null
}

export interface Room {
  name: string
  reactions: string[]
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
      type: 'message.delta'
      run_id: RunId
      author: string
      text: string
    }
  | {
      type: 'message.discarded'
      run_id: RunId
      author: string
    }
  | {
      type: 'typing'
      members: string[]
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

function messages(value: unknown): value is Message[] {
  return Array.isArray(value) && value.every(message)
}

function member(value: unknown): value is Member {
  return object(value)
    && typeof value.id === 'string'
    && typeof value.display_name === 'string'
    && (value.kind === 'human' || value.kind === 'agent')
    && (value.color == null || typeof value.color === 'string')
}

function room(value: unknown): value is Room {
  return object(value) && typeof value.name === 'string' && strings(value.reactions)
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
        || (value.activity !== undefined && !activity(value.activity))) return null
      break
    case 'message.created':
      if (!message(value.message)
        || (value.client_id != null && typeof value.client_id !== 'string')
        || (value.run_id !== undefined && !runId(value.run_id))) return null
      break
    case 'message.delta':
      if (!runId(value.run_id) || typeof value.author !== 'string'
        || typeof value.text !== 'string') return null
      break
    case 'message.discarded':
      if (!runId(value.run_id) || typeof value.author !== 'string') return null
      break
    case 'typing':
      if (!strings(value.members)) return null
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
