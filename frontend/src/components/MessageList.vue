<script setup lang="ts">
import { computed, nextTick, onBeforeUnmount, onMounted, ref, watch } from 'vue'
import type { ChatRow, RoomStore } from '../stores/room'
import MessageItem from './MessageItem.vue'

const props = defineProps<{ room: RoomStore }>()
const emit = defineEmits<{ reply: [row: ChatRow] }>()
const scroller = ref<HTMLElement>()
const content = ref<HTMLElement>()
const nearBottom = ref(true)
const hasNew = ref(false)
const notice = ref('')
const activeId = ref<number | null>(null)
const visible = ref(new Set<string>())
const pageVisible = ref(!document.hidden)
let highlightTimer: ReturnType<typeof setTimeout> | undefined
let observer: IntersectionObserver | undefined
let resize: ResizeObserver | undefined
const rows = computed(() => props.room.rows.value)

function goBottom() {
  const element = scroller.value
  if (!element) return
  element.scrollTop = element.scrollHeight
  nearBottom.value = true
  hasNew.value = false
}

function onScroll() {
  const element = scroller.value!
  nearBottom.value = element.scrollHeight - element.scrollTop - element.clientHeight < 72
  if (nearBottom.value) hasNew.value = false
  if (element.scrollTop <= 48) props.room.loadHistory()
}

function dateKey(row: ChatRow) {
  return new Date(row.created_at).toLocaleDateString('zh-CN')
}

function dateLabel(row: ChatRow) {
  if (dateKey(row) === new Date().toLocaleDateString('zh-CN')) return '今天'
  return new Date(row.created_at).toLocaleDateString('zh-CN', {
    year: 'numeric',
    month: 'long',
    day: 'numeric',
  })
}

function startsDay(index: number) {
  return index === 0 || dateKey(rows.value[index]!) !== dateKey(rows.value[index - 1]!)
}

function grouped(index: number) {
  return index > 0 && !startsDay(index) && rows.value[index - 1]!.author === rows.value[index]!.author
}

function jump(id: number) {
  const target = document.getElementById(`message-${id}`)
  if (!target) {
    notice.value = '更早的消息，向上翻阅后可查看原文。'
    return
  }
  notice.value = ''
  target.scrollIntoView({
    block: 'center',
    behavior: 'instant',
  })
  target.focus({ preventScroll: true })
  activeId.value = id
  clearTimeout(highlightTimer)
  highlightTimer = setTimeout(() => { activeId.value = null }, 1800)
}

watch(() => ({
  snapshot: props.room.state.snapshotVersion,
  history: props.room.state.historyVersion,
  signature: rows.value.map((row) => `${row.key}:${row.body}:${row.delivery}`).join('\0'),
  tail: rows.value.at(-1)?.key,
}), async (value, previous) => {
  const element = scroller.value
  if (!element) return
  const pinned = nearBottom.value
  const top = element.scrollTop
  const height = element.scrollHeight
  const historyChanged = previous && value.history !== previous.history
  const anchor = historyChanged
    ? [...element.querySelectorAll<HTMLElement>('[data-message-key]')]
      .find((node) => node.getBoundingClientRect().bottom > element.getBoundingClientRect().top)
    : undefined
  const offset = anchor?.getBoundingClientRect().top
  await nextTick()
  if (!previous || value.snapshot !== previous.snapshot) goBottom()
  else if (historyChanged) {
    if (anchor?.isConnected && offset !== undefined) {
      element.scrollTop = top + anchor.getBoundingClientRect().top - offset
    } else element.scrollTop = top + element.scrollHeight - height
  } else if (pinned) goBottom()
  else if (value.tail !== previous.tail) hasNew.value = true
})

function observeDrafts() {
  observer?.disconnect()
  visible.value = new Set()
  for (const node of content.value?.querySelectorAll('.draft') ?? []) observer?.observe(node)
}

function onVisibility() {
  pageVisible.value = !document.hidden
}

watch(() => rows.value.filter((row) => row.draft).map((row) => row.key).join(','), async () => {
  await nextTick()
  observeDrafts()
})

onMounted(() => {
  observer = new IntersectionObserver((entries) => {
    const next = new Set(visible.value)
    for (const entry of entries) {
      const key = (entry.target as HTMLElement).dataset.messageKey!
      if (entry.isIntersecting) next.add(key)
      else next.delete(key)
    }
    visible.value = next
  }, { root: scroller.value })
  observeDrafts()
  resize = new ResizeObserver(() => { if (nearBottom.value) goBottom() })
  if (scroller.value) resize.observe(scroller.value)
  document.addEventListener('visibilitychange', onVisibility)
  goBottom()
})

onBeforeUnmount(() => {
  observer?.disconnect()
  resize?.disconnect()
  clearTimeout(highlightTimer)
  document.removeEventListener('visibilitychange', onVisibility)
})

defineExpose({ goBottom })
</script>

<template>
  <section class="message-area" aria-label="聊天区域">
    <div ref="scroller" class="message-scroll" tabindex="0" aria-label="聊天消息，可向上滚动加载历史" @scroll.passive="onScroll">
      <div v-if="!room.state.loaded" class="room-placeholder" role="status">
        <span class="placeholder-mark" aria-hidden="true">L</span>
        <p>{{ room.state.connection === 'disconnected' ? '暂时连接不上客厅' : '正在连接客厅…' }}</p>
        <small>{{ room.state.connection === 'disconnected' ? '正在自动重试，请检查网络或访问令牌' : '稍等，大家的消息马上就来' }}</small>
      </div>
      <div v-else-if="!rows.length" class="room-placeholder">
        <span class="placeholder-mark" aria-hidden="true">L</span>
        <p>还没有消息，打个招呼吧</p>
        <small>人和灵感，都在这里相遇</small>
      </div>
      <div v-else ref="content" class="message-feed" role="log" aria-live="off" aria-label="消息记录">
        <div class="history-status">
          <button v-if="room.state.hasMore" class="text-button" :disabled="room.state.loadingHistory || room.state.connection !== 'connected'" @click="room.loadHistory">
            {{ room.state.loadingHistory ? '正在加载历史…' : '加载更早的消息' }}
          </button>
          <span v-else>聊天从这里开始</span>
        </div>
        <template v-for="(row, index) in rows" :key="row.key">
          <div v-if="startsDay(index)" class="day-marker">{{ dateLabel(row) }}</div>
          <MessageItem
            :row="row"
            :room="room"
            :grouped="grouped(index)"
            :active="activeId === row.id && row.id !== null"
            :animate="pageVisible && visible.has(row.key)"
            @reply="emit('reply', $event)"
            @jump="jump"
          />
        </template>
      </div>
    </div>
    <div v-if="notice" class="list-notice" role="status">{{ notice }}<button class="text-button" aria-label="关闭提示" @click="notice = ''">关闭</button></div>
    <button v-if="hasNew" class="new-message" @click="goBottom">有新消息 ↓</button>
  </section>
</template>

<style scoped>
.message-area {
  position: relative;
  flex: 1;
  min-height: 0;
  background: var(--chat);
}

.message-scroll {
  height: 100%;
  overflow-y: auto;
  overscroll-behavior-y: contain;
  overflow-anchor: none;
  scroll-padding-block: var(--space-4);
}

.message-feed {
  padding: 0 var(--space-5) var(--space-5);
}

.history-status,
.day-marker {
  color: var(--muted);
  text-align: center;
  font-size: 11px;
}

.history-status {
  min-height: 44px;
  padding-top: var(--space-3);
}

.day-marker {
  margin: var(--space-3) 0 var(--space-5);
}

.room-placeholder {
  display: flex;
  align-items: center;
  justify-content: center;
  flex-direction: column;
  gap: var(--space-3);
  min-height: 100%;
  padding: var(--space-5);
  text-align: center;
}

.placeholder-mark {
  color: var(--accent);
  font-size: 36px;
  font-weight: 300;
}

.room-placeholder small {
  color: var(--muted);
}

.new-message {
  position: absolute;
  right: var(--space-5);
  bottom: var(--space-4);
  padding: 10px var(--space-4);
  color: var(--accent);
  background: var(--surface);
  border: 1px solid var(--line);
  border-radius: 24px;
  box-shadow: var(--shadow);
  font-size: 13px;
}

.list-notice {
  position: absolute;
  bottom: var(--space-4);
  left: var(--space-4);
  max-width: calc(100% - 32px);
  padding: var(--space-2) var(--space-3);
  background: var(--surface);
  border: 1px solid var(--line);
  border-radius: var(--radius-sm);
  box-shadow: var(--shadow);
  font-size: 12px;
}

@media (max-width: 600px) {
  .message-feed {
    padding-inline: var(--space-3);
  }
}
</style>
