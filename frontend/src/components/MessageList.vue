<script setup lang="ts">
import { computed, nextTick, onBeforeUnmount, onBeforeUpdate, onMounted, onUpdated, ref, watch } from 'vue'
import type { ChatRow, RoomStore } from '../stores/room'
import MessageItem from './MessageItem.vue'
import { buildTimeline } from '../lib/timeline'
import { initials, memberColor } from '../lib/presentation'
import { reducedMotion } from '../lib/motion'

const props = defineProps<{ room: RoomStore }>()
const emit = defineEmits<{ reply: [row: ChatRow] }>()
const scroller = ref<HTMLElement>()
const content = ref<HTMLElement>()
const nearBottom = ref(true)
const unread = ref(0)
// First message that arrived while you were scrolled up; a divider marks it until you reply.
const unreadFrom = ref<number | null>(null)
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
  // Following the bottom while the tab is hidden is not the same as reading: keep the count.
  if (!document.hidden) unread.value = 0
}

function onScroll() {
  const element = scroller.value!
  nearBottom.value = element.scrollHeight - element.scrollTop - element.clientHeight < 72
  if (nearBottom.value && !document.hidden) unread.value = 0
  if (element.scrollTop <= 48) props.room.loadHistory()
}

// Someone typing (or an agent thinking) who has no streaming draft on screen yet.
const typers = computed(() => {
  const streaming = new Set(rows.value.filter((row) => row.draft).map((row) => row.author))
  return props.room.state.typing
    .filter((id) => id !== props.room.state.me && !streaming.has(id))
    .map((id) => ({ member: props.room.member(id), thinking: props.room.state.activity[id] === 'thinking' }))
})

const timeline = computed(() => {
  const room = props.room.roomName.value
  return buildTimeline(rows.value, {
    importStart: '以下是从别处搬来的旧话',
    importEnd: `旧话就到这里，欢迎来到${room}`,
    roundEnd: (name) => `${name}收了个尾，${room}安静下来了`,
  }, (id) => props.room.member(id).display_name)
})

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
  typers: typers.value.map((typer) => typer.member.id).join(','),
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
})

// Count messages from others that land while you are reading further up.
watch(() => props.room.state.messages.at(-1)?.id, (last, before) => {
  if (last === undefined || before === undefined || last <= before) return
  const fresh = props.room.state.messages.filter((message) => message.id > before && message.author !== props.room.state.me)
  if (!fresh.length) return
  if (nearBottom.value && !document.hidden) return
  if (unread.value === 0) unreadFrom.value = fresh[0]!.id
  unread.value += fresh.length
})
watch(() => props.room.state.pending.length, (now, before) => {
  if (now > before) unreadFrom.value = null
})
watch(() => props.room.state.snapshotVersion, () => {
  unread.value = 0
  unreadFrom.value = null
})

function observeDrafts() {
  observer?.disconnect()
  visible.value = new Set()
  for (const node of content.value?.querySelectorAll('.draft') ?? []) observer?.observe(node)
}

function onVisibility() {
  pageVisible.value = !document.hidden
  if (pageVisible.value && nearBottom.value) unread.value = 0
}

watch(content, (element, old) => {
  if (old) resize?.unobserve(old)
  if (element) resize?.observe(element)
})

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
  // Follow the bottom while the viewport resizes or content grows (streamed text being revealed).
  resize = new ResizeObserver(() => { if (nearBottom.value) goBottom() })
  if (scroller.value) resize.observe(scroller.value)
  if (content.value) resize.observe(content.value)
  document.addEventListener('visibilitychange', onVisibility)
  goBottom()
})

onBeforeUnmount(() => {
  observer?.disconnect()
  resize?.disconnect()
  clearTimeout(highlightTimer)
  document.removeEventListener('visibilitychange', onVisibility)
})

// When two replies stream at once and the second finishes first, it is stored first and moves
// above the other. Slide the rows that changed places instead of letting them jump (FLIP).
let before: Map<string, number> | undefined
function rowTops() {
  const tops = new Map<string, number>()
  for (const node of content.value?.querySelectorAll<HTMLElement>('.message-row') ?? []) {
    tops.set(node.dataset.messageKey!, node.offsetTop)
  }
  return tops
}
function sameOrder(a: string[], b: string[]) {
  const shared = new Set(a.filter((key) => b.includes(key)))
  const x = a.filter((key) => shared.has(key))
  const y = b.filter((key) => shared.has(key))
  return x.every((key, index) => key === y[index])
}
onBeforeUpdate(() => {
  before = undefined
  if (reducedMotion.value || !content.value) return
  // Only pay for layout reads when the upcoming rows actually change relative order.
  const shownKeys = [...content.value.querySelectorAll<HTMLElement>('.message-row')].map((node) => node.dataset.messageKey!)
  if (!sameOrder(shownKeys, rows.value.map((row) => row.key))) before = rowTops()
})
onUpdated(() => {
  if (!before?.size) return
  const old = [...before.keys()]
  const now = rowTops()
  const common = (keys: string[]) => keys.filter((key) => before!.has(key) && now.has(key))
  const was = common(old)
  const is = common([...now.keys()])
  if (was.join() === is.join()) return
  is.forEach((key, index) => {
    if (was[index] === key) return
    const node = content.value?.querySelector<HTMLElement>(`[data-message-key="${CSS.escape(key)}"]`)
    const delta = before!.get(key)! - now.get(key)!
    if (!node || !delta) return
    node.animate([{ transform: `translateY(${delta}px)` }, { transform: 'none' }], {
      duration: 220,
      easing: 'cubic-bezier(0.2, 0.8, 0.2, 1)',
    })
  })
})

defineExpose({ goBottom })
</script>

<template>
  <section class="message-area" :class="{ paused: !pageVisible }" aria-label="聊天区域">
    <div ref="scroller" class="message-scroll" tabindex="0" aria-label="聊天消息，可向上滚动加载历史" @scroll.passive="onScroll">
      <div v-if="!room.state.loaded" class="room-placeholder" role="status">
        <span class="placeholder-lamp" aria-hidden="true" />
        <p>{{ room.state.connection === 'disconnected' ? '暂时连不上客厅' : '正在推开客厅的门…' }}</p>
        <small>{{ room.state.connection === 'disconnected' ? '正在自动重试，请检查网络或访问令牌' : '稍等，灯马上就亮' }}</small>
      </div>
      <div v-else-if="!rows.length" class="room-placeholder">
        <span class="placeholder-lamp lit" aria-hidden="true" />
        <p>{{ room.roomName.value }}里还没有人说话</p>
        <small>泡杯茶，打个招呼吧</small>
      </div>
      <div v-else ref="content" class="message-feed" role="log" aria-live="off" aria-label="消息记录">
        <div class="history-status">
          <button v-if="room.state.hasMore" class="text-button" :disabled="room.state.loadingHistory || room.state.connection !== 'connected'" @click="room.loadHistory">
            {{ room.state.loadingHistory ? '正在翻出更早的话…' : '看看更早的话' }}
          </button>
          <span v-else>故事从这里开始</span>
        </div>
        <template v-for="item in timeline" :key="item.key">
          <div v-if="item.kind === 'time'" class="time-marker"><span>{{ item.label }}</span></div>
          <div v-else-if="item.kind === 'system'" class="system-line" role="note"><span>{{ item.text }}</span></div>
          <template v-else>
          <div v-if="item.row.id !== null && item.row.id === unreadFrom" class="unread-divider" role="note"><span>以下是新消息</span></div>
          <MessageItem
            :row="item.row"
            :room="room"
            :position="item.position"
            :active="activeId === item.row.id && item.row.id !== null"
            :animate="pageVisible && visible.has(item.row.key)"
            @reply="emit('reply', $event)"
            @jump="jump"
          />
          </template>
        </template>
        <TransitionGroup name="typing" tag="div" class="typing-rows">
          <div v-for="{ member, thinking } in typers" :key="member.id" class="typing-row" :class="{ thinking }" :style="{ '--member-color': memberColor(member) }">
            <span class="avatar" aria-hidden="true">{{ initials(member.display_name) }}</span>
            <span class="typing-bubble" role="img" :aria-label="`${member.display_name}${thinking ? '在想' : '正在输入'}`">
              <i /><i /><i />
            </span>
            <span v-if="thinking" class="typing-note" aria-hidden="true">在想…</span>
          </div>
        </TransitionGroup>
      </div>
    </div>
    <div v-if="notice" class="list-notice" role="status">{{ notice }}<button class="text-button" aria-label="关闭提示" @click="notice = ''">关闭</button></div>
    <Transition name="pop">
      <button v-if="!nearBottom && room.state.loaded" class="to-bottom" :aria-label="unread ? `回到最新，${unread} 条新消息` : '回到最新'" @click="goBottom">
        <svg width="20" height="20" viewBox="0 0 24 24" fill="none" aria-hidden="true"><path d="m6 9 6 6 6-6" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round" /></svg>
        <span v-if="unread" class="badge">{{ unread > 99 ? '99+' : unread }}</span>
      </button>
    </Transition>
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
  max-width: 920px;
  margin: 0 auto;
  padding: 0 var(--space-5) var(--space-4);
}

.history-status {
  min-height: 44px;
  padding-top: var(--space-3);
  color: var(--muted);
  text-align: center;
  font-size: 12px;
}

.time-marker,
.system-line {
  display: flex;
  justify-content: center;
  margin: 18px 0 4px;
  text-align: center;
  font-size: 12px;
  line-height: 1.5;
}

.time-marker span {
  color: var(--muted);
}

.system-line span {
  max-width: 90%;
  padding: 3px 12px;
  border-radius: 999px;
  background: color-mix(in srgb, var(--accent-soft) 70%, transparent);
  color: var(--muted);
}

.room-placeholder {
  display: flex;
  align-items: center;
  justify-content: center;
  flex-direction: column;
  gap: var(--space-2);
  min-height: 100%;
  padding: var(--space-5);
  text-align: center;
}

.room-placeholder p {
  font-size: 16px;
}

.room-placeholder small {
  color: var(--muted);
  font-size: 13px;
}

.placeholder-lamp {
  width: 18px;
  height: 18px;
  margin-bottom: var(--space-3);
  border-radius: 50%;
  background: var(--line);
}

.placeholder-lamp.lit {
  background: var(--lamp);
  box-shadow: 0 0 0 10px color-mix(in srgb, var(--lamp) 18%, transparent), 0 0 46px 18px color-mix(in srgb, var(--lamp) 30%, transparent);
}

.to-bottom {
  position: absolute;
  right: var(--space-5);
  bottom: var(--space-4);
  display: grid;
  place-items: center;
  width: 42px;
  height: 42px;
  border-radius: 50%;
  color: var(--muted);
  background: var(--bubble);
  box-shadow: var(--shadow-float);
}

.to-bottom:hover {
  color: var(--accent);
}

.badge {
  position: absolute;
  top: -6px;
  left: 50%;
  min-width: 20px;
  height: 20px;
  padding: 0 6px;
  transform: translateX(-50%);
  border-radius: 999px;
  background: var(--accent-strong);
  color: var(--on-accent);
  font-size: 11.5px;
  font-weight: 600;
  line-height: 20px;
  text-align: center;
}

.pop-enter-active,
.pop-leave-active {
  transition: opacity 0.15s ease, transform 0.15s ease;
}

.pop-enter-from,
.pop-leave-to {
  opacity: 0;
  transform: translateY(6px) scale(0.9);
}

.unread-divider {
  display: flex;
  align-items: center;
  gap: 12px;
  margin: 18px 0 4px;
  color: var(--accent);
  font-size: 12px;
}

.unread-divider::before,
.unread-divider::after {
  content: "";
  flex: 1;
  height: 1px;
  background: color-mix(in srgb, var(--accent-strong) 35%, transparent);
}

/* Nothing breathes or bounces while the tab is in the background. */
.paused :deep(*),
.paused :deep(*::after) {
  animation-play-state: paused !important;
}

.typing-rows {
  position: relative;
}

/* Typing: a small bubble of three breathing dots beside the typer's avatar. */
.typing-row {
  display: flex;
  align-items: center;
  gap: 10px;
  margin-top: 14px;
}

.typing-bubble {
  display: inline-flex;
  align-items: center;
  gap: 4px;
  height: 36px;
  padding: 0 14px;
  border-radius: var(--radius) var(--radius) var(--radius) var(--radius-tight);
  background: var(--bubble);
  box-shadow: var(--shadow);
}

.typing-bubble i {
  width: 6px;
  height: 6px;
  border-radius: 50%;
  background: var(--muted);
  opacity: 0.5;
  animation: typing-dot 1.2s ease-in-out infinite;
}

.typing-bubble i:nth-child(2) { animation-delay: 0.15s; }
.typing-bubble i:nth-child(3) { animation-delay: 0.3s; }

/* Thinking: the dots glow slowly, like a lamp breathing, instead of bouncing. */
.typing-row.thinking .typing-bubble i {
  background: var(--accent-strong);
  animation: thinking-dot 1.8s ease-in-out infinite;
}

.typing-row.thinking .typing-bubble i:nth-child(2) { animation-delay: 0.3s; }
.typing-row.thinking .typing-bubble i:nth-child(3) { animation-delay: 0.6s; }

.typing-note {
  color: var(--muted);
  font-size: 12px;
}

@keyframes thinking-dot {
  0%, 100% { opacity: 0.25; }
  50% { opacity: 0.85; }
}

@keyframes typing-dot {
  0%, 60%, 100% { opacity: 0.35; transform: translateY(0); }
  30% { opacity: 0.9; transform: translateY(-3px); }
}

.typing-enter-active,
.typing-leave-active {
  transition: opacity 0.15s ease, transform 0.15s ease;
}

.typing-enter-from,
.typing-leave-to {
  opacity: 0;
  transform: translateY(6px);
}

.typing-leave-active {
  position: absolute;
}

.list-notice {
  position: absolute;
  bottom: var(--space-4);
  left: var(--space-4);
  max-width: calc(100% - 32px);
  padding: var(--space-2) var(--space-3);
  background: var(--bubble);
  border-radius: var(--radius-sm);
  box-shadow: var(--shadow-float);
  font-size: 13px;
}

@media (max-width: 600px) {
  .message-feed {
    padding-inline: var(--space-3);
  }

  .typing-row .avatar {
    width: 30px;
    height: 30px;
    font-size: 12px;
  }

  .to-bottom {
    right: var(--space-3);
  }
}
</style>
