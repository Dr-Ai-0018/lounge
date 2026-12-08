import { computed, reactive } from 'vue'
import type { Activity, AgentStats, Limits, Member, Message, Room, Run, RunId, ScheduleEntry, ServerEvent } from '../lib/protocol'
import { createRoomSocket } from '../lib/socket'
import { logout, sessionState } from '../lib/auth'
import type { ConnectionState } from '../lib/socket'

export interface ChatRow extends Omit<Message, 'id'> {
  id: number | null
  key: string
  draft?: boolean
  run_id?: RunId
  client_id?: string
  delivery?: 'queued' | 'sending' | 'failed'
  error?: string
}

export function createRoomStore() {
  const state = reactive({
    connection: 'connecting' as ConnectionState,
    /** checking: asking the server; login: the login page is shown; in: connected or connecting. */
    auth: 'checking' as 'checking' | 'login' | 'in',
    /** The server asks for a login, so signing out means something. */
    authEnabled: false,
    loaded: false,
    me: '',
    room: null as Room | null,
    members: [] as Member[],
    online: [] as string[],
    typing: [] as string[],
    activity: {} as Record<string, Activity>,
    limits: null as Limits | null,
    schedule: {} as Record<string, ScheduleEntry>,
    agents: {} as Record<string, AgentStats>,
    runs: {} as Record<string, Run[]>,
    notice: '',
    messages: [] as Message[],
    pending: [] as ChatRow[],
    drafts: [] as ChatRow[],
    hasMore: false,
    loadingHistory: false,
    error: '',
    snapshotVersion: 0,
    historyVersion: 0,
    replyTo: null as Message | null,
  })
  // A confirmed message keeps the key of the draft or pending row it replaces, so the list
  // patches the same element in place instead of removing one bubble and adding another.
  const aliases = reactive(new Map<number, string>())
  // Rows that arrived with a snapshot or history page appear without an entrance animation.
  const settled = new Set<string>()
  // reaction.updated for a message we have not loaded yet, kept while a history page is on its
  // way: the page may have been read before the reaction changed.
  const lateReactions = new Map<number, Record<string, string[]>>()
  let historyTimer: ReturnType<typeof setTimeout> | undefined
  const acknowledgements = new Map<string, ReturnType<typeof setTimeout>>()

  const socket = createRoomSocket({
    onEvent: receive,
    onUnauthorized() {
      state.auth = 'login'
      state.loaded = false
      state.connection = 'connecting'
    },
    onState(connection) {
      state.connection = connection
      if (connection === 'disconnected') {
        state.online = []
        state.typing = []
        state.activity = {}
        finishHistory()
        for (const pending of state.pending) {
          if (pending.delivery === 'sending') {
            fail(pending, '连接中断，未确认是否送达；请核对后重试。')
          }
        }
      }
    },
    onSent(clientId) {
      const pending = state.pending.find((item) => item.client_id === clientId)
      if (!pending) return
      pending.delivery = 'sending'
      acknowledgements.set(clientId, setTimeout(() => {
        fail(pending, '暂未收到送达确认；请核对后重试。')
      }, 20_000))
    },
    onError(message) {
      state.error = message
    },
  })

  function clearAcknowledgement(clientId?: string) {
    if (!clientId) return
    clearTimeout(acknowledgements.get(clientId))
    acknowledgements.delete(clientId)
  }

  function fail(pending: ChatRow, error: string) {
    clearAcknowledgement(pending.client_id)
    pending.delivery = 'failed'
    pending.error = error
  }

  function finishHistory() {
    clearTimeout(historyTimer)
    state.loadingHistory = false
  }

  function unique(messages: Message[]) {
    return [...new Map(messages.map((message) => [message.id, message])).values()]
      .sort((a, b) => a.id - b.id)
  }

  function keyOf(message: Message) {
    return aliases.get(message.id) ?? `message-${message.id}`
  }

  function settle(messages: Message[]) {
    for (const message of messages) settled.add(keyOf(message))
  }

  function receive(event: ServerEvent) {
    switch (event.type) {
      case 'snapshot': {
        // A snapshot replaces everything on screen, so only its own messages need their keys
        // remembered; this keeps both tables bounded across reconnects.
        const ids = new Set(event.messages.map((message) => message.id))
        for (const id of [...aliases.keys()]) if (!ids.has(id)) aliases.delete(id)
        settled.clear()
        state.me = event.me
        state.room = event.room ?? null
        state.members = event.members
        state.online = event.online
        state.typing = event.typing
        state.activity = event.activity ?? {}
        state.limits = event.limits ?? null
        state.schedule = event.schedule ?? {}
        state.agents = event.agents ?? {}
        settle(event.messages)
        state.messages = unique(event.messages)
        state.hasMore = event.has_more
        state.drafts = []
        state.error = ''
        state.loaded = true
        finishHistory()
        state.snapshotVersion++
        break
      }
      case 'message.created': {
        const replaced = state.pending.find((item) => event.client_id && item.client_id === event.client_id)
          ?? state.drafts.find((item) => event.run_id !== undefined && item.run_id === event.run_id)
        if (replaced) aliases.set(event.message.id, replaced.key)
        clearAcknowledgement(event.client_id ?? undefined)
        state.pending = state.pending.filter((item) => item.client_id !== event.client_id)
        if (event.run_id !== undefined) {
          state.drafts = state.drafts.filter((item) => item.run_id !== event.run_id)
        }
        state.messages = unique([...state.messages, event.message])
        break
      }
      case 'message.delta': {
        const draft = state.drafts.find((item) => item.run_id === event.run_id)
        if (draft) draft.body += event.text
        else state.drafts.push({
          key: `draft-${typeof event.run_id}-${event.run_id}`,
          id: null,
          author: event.author,
          body: event.text,
          reply_to: null,
          created_at: new Date().toISOString(),
          meta: {},
          draft: true,
          run_id: event.run_id,
        })
        break
      }
      case 'message.discarded':
        state.drafts = state.drafts.filter((item) => item.run_id !== event.run_id)
        if (event.reason === 'stopped') notify(`已让${member(event.author).display_name}停下`)
        break
      case 'agent.stats':
        state.agents = { ...state.agents, [event.member_id]: event.stats }
        break
      case 'limits':
        state.limits = event.limits
        break
      case 'room.updated':
        if (state.room?.quiet !== event.room.quiet) notify(event.room.quiet ? '客厅静音了，大家先不说话' : '静音解除，大家又能聊天了')
        state.room = event.room
        break
      case 'runs':
        state.runs = { ...state.runs, [event.member_id]: event.runs }
        break
      case 'typing':
        state.typing = event.members
        break
      case 'schedule.updated':
        state.schedule = event.schedule
        break
      case 'presence':
        state.online = event.online
        break
      case 'activity':
        state.activity = event.members
        break
      case 'reaction.updated': {
        const index = state.messages.findIndex((message) => message.id === event.message_id)
        if (index >= 0) state.messages[index] = { ...state.messages[index]!, reactions: event.reactions }
        else if (state.loadingHistory) lateReactions.set(event.message_id, event.reactions)
        break
      }
      case 'history': {
        settle(event.messages)
        const page = event.messages.map((message) => lateReactions.has(message.id)
          ? { ...message, reactions: lateReactions.get(message.id) }
          : message)
        lateReactions.clear()
        state.messages = unique([...page, ...state.messages])
        state.hasMore = event.has_more
        finishHistory()
        state.historyVersion++
        break
      }
      case 'error': {
        const pending = state.pending.find((item) => item.client_id === event.client_id)
        if (pending) fail(pending, `发送失败：${translateError(event.message)}`)
        else {
          state.error = translateError(event.message)
          finishHistory()
        }
        break
      }
    }
  }

  // Order never compares timestamps from different clocks: stored messages follow server ids,
  // then this browser's unconfirmed messages, then streaming drafts in arrival order. A
  // browser clock running behind the server would otherwise slot drafts above newer messages.
  const rows = computed<ChatRow[]>(() => [
    ...state.messages.map((message) => ({
      ...message,
      key: keyOf(message),
    })),
    ...state.pending,
    ...state.drafts,
  ])
  const roomName = computed(() => state.room?.name.trim() || '客厅')
  const memberMap = computed(() => new Map(state.members.map((member) => [member.id, member])))
  const messageMap = computed(() => new Map(state.messages.map((message) => [message.id, message])))

  function member(id: string): Member {
    return memberMap.value.get(id) ?? {
      id,
      display_name: id,
      kind: 'human',
    }
  }

  function send(body: string, replyTo: number | null = state.replyTo?.id ?? null): boolean {
    if (!state.loaded || !body.trim()) return false
    const clientId = crypto.randomUUID?.() ?? `${Date.now()}-${Math.random().toString(36).slice(2)}`
    const pending: ChatRow = {
      key: `pending-${clientId}`,
      id: null,
      author: state.me,
      body: body.trim(),
      reply_to: replyTo ?? null,
      created_at: new Date().toISOString(),
      meta: {},
      client_id: clientId,
      delivery: 'queued',
    }
    state.pending.push(pending)
    socket.send({
      type: 'message.send',
      body: pending.body,
      reply_to: replyTo ?? undefined,
      client_id: clientId,
    })
    state.replyTo = null
    return true
  }

  function retry(row: ChatRow) {
    if (row.delivery !== 'failed') return
    const selectedReply = state.replyTo
    if (send(row.body, row.reply_to)) {
      state.pending = state.pending.filter((item) => item.key !== row.key)
    }
    state.replyTo = selectedReply
  }

  function loadHistory() {
    const first = state.messages[0]
    if (!first || !state.hasMore || state.loadingHistory || state.connection !== 'connected') return
    state.loadingHistory = true
    if (!socket.send({
      type: 'history.before',
      before_id: first.id,
    })) {
      finishHistory()
      return
    }
    historyTimer = setTimeout(() => {
      finishHistory()
      state.error = '历史消息加载超时，请重试。'
    }, 12_000)
  }

  let noticeTimer: ReturnType<typeof setTimeout> | undefined
  function notify(text: string) {
    state.notice = text
    clearTimeout(noticeTimer)
    noticeTimer = setTimeout(() => { state.notice = '' }, 3200)
  }

  return {
    state,
    stopAgent: (id: string) => socket.send({ type: 'agent.stop', member_id: id }),
    wakeAgent(id: string) {
      if (socket.send({ type: 'agent.wake', member_id: id })) notify(`去叫${member(id).display_name}了`)
    },
    setQuiet: (quiet: boolean) => socket.send({ type: 'room.quiet', quiet }),
    listRuns: (id: string) => socket.send({ type: 'runs.list', member_id: id }),
    rows,
    roomName,
    member,
    message: (id: number) => messageMap.value.get(id),
    isSettled: (key: string) => settled.has(key),
    send,
    retry,
    loadHistory,
    react: (messageId: number, emoji: string) => socket.send({
      type: 'reaction.toggle',
      message_id: messageId,
      emoji,
    }),
    setTyping: (on: boolean) => socket.send({
      type: 'typing',
      on,
    }),
    async start() {
      state.auth = 'checking'
      let session: 'in' | 'out' | 'off' = state.authEnabled ? 'in' : 'off'
      try {
        session = await sessionState()
      } catch {
        // Offline or the server is restarting: the socket's own retry loop takes it from here.
      }
      if (session !== 'off') state.authEnabled = true
      state.auth = session === 'out' ? 'login' : 'in'
      if (session !== 'out') socket.start()
    },
    async signOut(everywhere = false) {
      await logout(everywhere).catch(() => undefined)
      socket.stop()
      state.loaded = false
      state.auth = 'login'
    },
    stop() {
      socket.stop()
      finishHistory()
      for (const timer of acknowledgements.values()) clearTimeout(timer)
      acknowledgements.clear()
      clearTimeout(noticeTimer)
    },
  }
}

function translateError(message: string): string {
  if (message === 'message is empty') return '消息不能为空。'
  const length = message.match(/^message is longer than (\d+) characters$/)
  if (length) return `消息过长，最多允许 ${length[1]} 个字符。`
  if (/reply_to|reply target|replied|reply.*exist/i.test(message)) return '被回复的消息不存在。'
  return '请求未被接受，请检查消息内容后重试。'
}

export type RoomStore = ReturnType<typeof createRoomStore>
