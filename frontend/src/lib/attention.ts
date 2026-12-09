import { onBeforeUnmount, ref, watch } from 'vue'
import type { Message } from './protocol'
import type { RoomStore } from '../stores/room'

const KEY = 'lounge:notify'

function preview(body: string): string {
  const text = body
    .replace(/```[\s\S]*?```/g, ' ')
    .replace(/^\s*(?:[-*+]|\d+\.)\s+/gm, '')
    .replace(/[`*_>#~[\]()!]/g, '')
    .replace(/\s+/g, ' ')
    .trim() || '（代码）'
  return text.length > 80 ? `${text.slice(0, 80)}…` : text
}

/** Tab unread count and opt-in desktop notifications while the page is in the background. */
export function useAttention(room: RoomStore) {
  const supported = typeof window !== 'undefined' && 'Notification' in window
  const enabled = ref(supported && localStorage.getItem(KEY) === '1' && Notification.permission === 'granted')
  const denied = ref(supported && Notification.permission === 'denied')
  const unread = ref(0)
  const away = () => document.hidden || !document.hasFocus()

  const off = room.onIncoming((message: Message) => {
    if (!away()) return
    unread.value += 1
    if (!enabled.value) return
    const note = new Notification(room.member(message.author).display_name, {
      body: preview(message.body),
      tag: 'lounge',
      icon: '/favicon.svg',
    })
    note.onclick = () => { window.focus(); note.close() }
  })

  const back = () => { if (!away()) unread.value = 0 }
  window.addEventListener('focus', back)
  document.addEventListener('visibilitychange', back)
  onBeforeUnmount(() => {
    off()
    window.removeEventListener('focus', back)
    document.removeEventListener('visibilitychange', back)
  })

  watch([unread, () => room.roomName.value], ([count, name]) => {
    document.title = count ? `(${count > 99 ? '99+' : count}) ${name}` : name
  }, { immediate: true })

  async function toggle() {
    if (!supported) return
    if (enabled.value) {
      enabled.value = false
      localStorage.setItem(KEY, '0')
      return
    }
    const permission = Notification.permission === 'default' ? await Notification.requestPermission() : Notification.permission
    denied.value = permission === 'denied'
    enabled.value = permission === 'granted'
    localStorage.setItem(KEY, enabled.value ? '1' : '0')
  }

  return { supported, enabled, denied, toggle }
}

export type Attention = ReturnType<typeof useAttention>
