<script setup lang="ts">
import MemberAvatar from './MemberAvatar.vue'
import { computed, onBeforeUnmount, ref, watch } from 'vue'
import { memberColor, summary } from '../lib/presentation'
import { renderMarkdown } from '../lib/markdown'
import type { GroupPosition } from '../lib/timeline'
import { reducedMotion } from '../lib/motion'
import type { ChatRow, RoomStore } from '../stores/room'
import TraceView from './TraceView.vue'

const props = defineProps<{
  row: ChatRow
  room: RoomStore
  position: GroupPosition
  active: boolean
}>()
const emit = defineEmits<{
  reply: [row: ChatRow]
  jump: [id: number]
}>()
const author = computed(() => props.room.member(props.row.author))
const own = computed(() => props.row.author === props.room.state.me)
const leads = computed(() => props.position === 'single' || props.position === 'first')
// New rows slide in; rows from a snapshot or history page, or drawn while the tab is hidden, don't.
const entering = !props.room.isSettled(props.row.key) && !document.hidden && !reducedMotion.value

const html = computed(() => renderMarkdown(props.row.body, props.room.state.members))
const quoted = computed(() => props.row.reply_to === null ? undefined : props.room.message(props.row.reply_to))
const time = computed(() => new Date(props.row.created_at).toLocaleTimeString('zh-CN', {
  hour: '2-digit',
  minute: '2-digit',
  hour12: false,
}))
const fullTime = computed(() => new Date(props.row.created_at).toLocaleString('zh-CN'))
const thought = computed(() => {
  const { run_id, thought_ms } = props.row.meta
  // One reply arrives as several bubbles; label only the bubble that closes the group.
  if (author.value.kind !== 'agent' || !['single', 'last'].includes(props.position)
    || typeof run_id !== 'number' || !Number.isSafeInteger(run_id) || run_id < 1
    || typeof thought_ms !== 'number' || !Number.isSafeInteger(thought_ms) || thought_ms < 0) return
  return { runId: run_id, seconds: Number((thought_ms / 1000).toFixed(1)) }
})
const traceOpen = ref(false)
const showActions = ref(false)
const picking = ref(false)
const pickButton = ref<HTMLButtonElement>()
const root = ref<HTMLElement>()
const choices = computed(() => props.room.state.room?.reactions ?? [])
const reactions = computed(() => Object.entries(props.row.reactions ?? {}).filter(([, ids]) => ids.length))

function reactionLabel(emoji: string, ids: string[]) {
  const names = ids.map((id) => id === props.room.state.me ? '你' : props.room.member(id).display_name)
  return `${names.join('、')}回应了 ${emoji}`
}

function closePicker() {
  picking.value = false
  // The picker's buttons go away with it; hand focus back to the button that opened it.
  pickButton.value?.focus()
}

// The picker floats outside the row, so leaving the row with the mouse must not close it:
// it closes on a pick, Escape, focus moving away, or a press anywhere outside this message.
function onOutsidePress(event: PointerEvent) {
  if (!root.value?.contains(event.target as Node)) picking.value = false
}
watch(picking, (open) => {
  if (open) document.addEventListener('pointerdown', onOutsidePress, true)
  else document.removeEventListener('pointerdown', onOutsidePress, true)
})
onBeforeUnmount(() => document.removeEventListener('pointerdown', onOutsidePress, true))

function react(emoji: string) {
  closePicker()
  if (props.row.id !== null) props.room.react(props.row.id, emoji)
}
let pressTimer: ReturnType<typeof setTimeout> | undefined
const copyTimers = new Map<HTMLButtonElement, ReturnType<typeof setTimeout>>()

// Long-press on touch screens reveals the action bar that hover reveals on desktop.
function pressStart(event: PointerEvent) {
  if (event.pointerType !== 'touch') return
  clearTimeout(pressTimer)
  pressTimer = setTimeout(() => { showActions.value = true }, 450)
}

function pressEnd() {
  clearTimeout(pressTimer)
}

function onFocusOut(event: FocusEvent) {
  if (!(event.currentTarget as HTMLElement).contains(event.relatedTarget as Node | null)) {
    showActions.value = false
    picking.value = false
  }
}

function onKeydown(event: KeyboardEvent) {
  if (event.key !== 'Escape') return
  if (picking.value) closePicker()
  else showActions.value = false
}

async function onBodyClick(event: MouseEvent) {
  const button = (event.target as HTMLElement).closest<HTMLButtonElement>('.code-copy')
  if (!button) return
  const code = button.closest('.code-block')?.querySelector('code')?.textContent ?? ''
  try {
    await navigator.clipboard.writeText(code)
    button.textContent = '已复制'
  } catch {
    button.textContent = '复制失败'
  }
  clearTimeout(copyTimers.get(button))
  copyTimers.set(button, setTimeout(() => {
    button.textContent = '复制'
    copyTimers.delete(button)
  }, 1600))
}

function reply() {
  showActions.value = false
  emit('reply', props.row)
}

onBeforeUnmount(() => {
  clearTimeout(pressTimer)
  for (const timer of copyTimers.values()) clearTimeout(timer)
})
</script>

<template>
  <article
    ref="root"
    :id="row.id === null ? undefined : `message-${row.id}`"
    class="message-row"
    :class="[`pos-${position}`, {
      own,
      enter: entering && !own,
      'enter-own': entering && own,
      active,
      'show-actions': showActions || picking,
    }]"
    :style="{ '--member-color': memberColor(author) }"
    :data-message-key="row.key"
    tabindex="-1"
    :aria-label="`${author.display_name}，${fullTime}`"
    @pointerdown="pressStart"
    @pointerup="pressEnd"
    @pointercancel="pressEnd"
    @pointerleave="pressEnd"
    @contextmenu="showActions && $event.preventDefault()"
    @focusout="onFocusOut"
    @keydown="onKeydown"
  >
    <div v-if="!own" class="avatar-slot">
      <MemberAvatar v-if="leads" :member="author" />
    </div>
    <div class="message-content">
      <div v-if="leads && !own" class="author-name">{{ author.display_name }}</div>
      <div class="bubble-line">
        <div class="bubble">
          <button
            v-if="row.reply_to !== null"
            class="quote"
            :style="quoted ? { '--quote-color': memberColor(room.member(quoted.author)) } : undefined"
            :aria-label="quoted ? `查看 ${room.member(quoted.author).display_name} 的原消息` : '原消息不在当前列表：更早的消息'"
            @click="emit('jump', row.reply_to)"
          >
            <span class="quote-author">{{ quoted ? room.member(quoted.author).display_name : '更早的消息' }}</span>
            <span class="quote-summary">{{ quoted ? summary(quoted.body) : '原消息尚未加载' }}</span>
          </button>
          <div class="message-body md" @click="onBodyClick" v-html="html" />
        </div>
        <div v-if="row.id !== null" class="actions">
          <time :datetime="row.created_at" :title="fullTime">{{ time }}</time>
          <button
            v-if="choices.length"
            ref="pickButton"
            class="action"
            :aria-expanded="picking"
            aria-label="添加表情回应"
            title="回应"
            @click="picking = !picking"
          >
            <svg width="17" height="17" viewBox="0 0 24 24" fill="none" aria-hidden="true"><circle cx="12" cy="12" r="8.5" stroke="currentColor" stroke-width="1.7" /><path d="M8.5 14c.8 1.2 2 1.8 3.5 1.8s2.7-.6 3.5-1.8" stroke="currentColor" stroke-width="1.7" stroke-linecap="round" /><circle cx="9.3" cy="10" r="1.1" fill="currentColor" /><circle cx="14.7" cy="10" r="1.1" fill="currentColor" /></svg>
          </button>
          <button class="action" :aria-label="`回复 ${author.display_name}`" title="回复" @click="reply">
            <svg width="16" height="16" viewBox="0 0 24 24" fill="none" aria-hidden="true"><path d="M10 7 5 12l5 5" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round" /><path d="M5.5 12H14a5 5 0 0 1 5 5v1" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" /></svg>
          </button>
        </div>
        <Transition name="picker">
          <div v-if="picking" class="reaction-picker" role="group" aria-label="选择表情">
            <button v-for="emoji in choices" :key="emoji" class="pick" :aria-label="`回应 ${emoji}`" @click="react(emoji)">{{ emoji }}</button>
          </div>
        </Transition>
      </div>
      <div v-if="thought" class="message-thought">
        <button
          v-if="room.state.authEnabled"
          type="button"
          class="text-button"
          :aria-expanded="traceOpen"
          @click="traceOpen = !traceOpen"
        >想了 {{ thought.seconds }} 秒</button>
        <span v-else>想了 {{ thought.seconds }} 秒</span>
        <TraceView v-if="traceOpen && room.state.authEnabled" :run-id="thought.runId" />
      </div>
      <TransitionGroup v-if="reactions.length" name="chip" tag="div" class="reactions">
        <button
          v-for="[emoji, ids] in reactions"
          :key="emoji"
          class="chip"
          :class="{ mine: ids.includes(room.state.me) }"
          :aria-pressed="ids.includes(room.state.me)"
          :aria-label="reactionLabel(emoji, ids)"
          :title="reactionLabel(emoji, ids)"
          :disabled="!choices.includes(emoji)"
          @click="react(emoji)"
        >
          <span class="chip-emoji">{{ emoji }}</span><span class="chip-count">{{ ids.length }}</span>
        </button>
      </TransitionGroup>
      <div v-if="row.delivery === 'queued' || row.delivery === 'sending'" class="delivery">
        {{ row.delivery === 'queued' ? '等连上就发' : '送出中…' }}
      </div>
      <div v-if="row.delivery === 'failed'" class="delivery-error" role="status">
        <span>{{ row.error }}</span>
        <button class="text-button" @click="room.retry(row)">重试</button>
      </div>
    </div>
  </article>
</template>

<style src="../styles/messages.css"></style>
