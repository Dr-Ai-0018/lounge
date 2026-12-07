import { parseServerEvent } from './protocol'
import type { ClientEvent, ServerEvent } from './protocol'

export type ConnectionState = 'connecting' | 'connected' | 'disconnected'

interface SocketOptions {
  onEvent: (event: ServerEvent) => void
  onState: (state: ConnectionState) => void
  onSent: (clientId: string) => void
  onError: (message: string) => void
  /** The server closed with 4401: the session is missing or expired. No reconnect follows. */
  onUnauthorized?: () => void
}

export const UNAUTHORIZED = 4401

export function socketUrl(location: Location): string {
  const url = new URL('/ws', location.href)
  url.protocol = location.protocol === 'https:' ? 'wss:' : 'ws:'
  const token = new URLSearchParams(location.search).get('token')
  if (token !== null) url.searchParams.set('token', token)
  return url.toString()
}

export function createRoomSocket(options: SocketOptions) {
  let socket: WebSocket | null = null
  let timer: ReturnType<typeof setTimeout> | undefined
  let handshake: ReturnType<typeof setTimeout> | undefined
  let stopped = true
  let ready = false
  let attempt = 0
  const queue: ClientEvent[] = []

  function transmit(event: ClientEvent): boolean {
    if (!ready || socket?.readyState !== WebSocket.OPEN) return false
    try {
      socket.send(JSON.stringify(event))
      if (event.type === 'message.send' && event.client_id) options.onSent(event.client_id)
      return true
    } catch {
      socket.close()
      return false
    }
  }

  function connect() {
    if (stopped) return
    ready = false
    options.onState('connecting')
    const current = new WebSocket(socketUrl(window.location))
    socket = current
    handshake = setTimeout(() => current.close(), 12_000)
    current.onmessage = (frame) => {
      if (current !== socket || stopped) return
      let event: ServerEvent | null
      try {
        event = typeof frame.data === 'string' ? parseServerEvent(frame.data) : null
      } catch {
        event = null
      }
      if (!event) {
        options.onError('收到无法识别的数据，正在重新同步房间。')
        current.close()
        return
      }
      if (!ready && event.type !== 'snapshot') return
      options.onEvent(event)
      if (event.type === 'snapshot') {
        clearTimeout(handshake)
        attempt = 0
        ready = true
        options.onState('connected')
        while (queue.length && transmit(queue[0]!)) queue.shift()
      }
    }
    current.onclose = (event) => {
      if (current !== socket || stopped) return
      clearTimeout(handshake)
      ready = false
      if (event.code === UNAUTHORIZED) {
        stopped = true
        socket = null
        queue.length = 0
        options.onUnauthorized?.()
        return
      }
      options.onState('disconnected')
      if (event.code === 1008) options.onError('连接被拒绝，请检查访问令牌和同源设置。')
      const delay = Math.min(500 * 2 ** attempt++, 10_000)
      timer = setTimeout(connect, delay)
    }
    // Browsers report handshake failures through close; keep one retry path.
    current.onerror = () => current.close()
  }

  return {
    start() {
      if (!stopped) return
      stopped = false
      connect()
    },
    send(event: ClientEvent): boolean {
      if (stopped) return false
      if (transmit(event)) return true
      // Only unsent messages survive reconnect. Presence/history must never be replayed.
      if (event.type !== 'message.send') return false
      queue.push(event)
      return true
    },
    stop() {
      stopped = true
      ready = false
      clearTimeout(timer)
      clearTimeout(handshake)
      socket?.close()
      socket = null
      queue.length = 0
    },
  }
}
