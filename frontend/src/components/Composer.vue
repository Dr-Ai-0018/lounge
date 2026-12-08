<script setup lang="ts">
import { computed, nextTick, onBeforeUnmount, ref, watch } from 'vue'
import type { Member } from '../lib/protocol'
import type { RoomStore } from '../stores/room'
import { summary } from '../lib/presentation'
import MentionPicker from './MentionPicker.vue'

const props = defineProps<{ room: RoomStore }>()
const emit = defineEmits<{ sent: [] }>()
const input = ref<HTMLTextAreaElement>()
const text = ref('')
const caret = ref(0)
const focused = ref(false)
const dismissed = ref(false)
const selected = ref(0)
const composing = ref(false)
// Others see "正在输入" once you have sat in the box for a moment or touched the text, and it
// goes away after a stretch with no edits (typing, deleting, IME composition all count).
const FOCUS_DELAY = 2000
const IDLE_AFTER = 10_000
const HEARTBEAT = 3000 // the server forgets a typing state after 6 s
let lastActivity = 0
let typingActive = false
let heartbeat: ReturnType<typeof setInterval> | undefined
let focusTimer: ReturnType<typeof setTimeout> | undefined

const mention = computed(() => {
  if (!focused.value || dismissed.value || composing.value) return null
  const before = text.value.slice(0, caret.value)
  const match = before.match(/(?:^|[\s(（])@([^@\n]{0,64})$/u)
  if (!match) return null
  return {
    start: caret.value - match[1]!.length - 1,
    query: match[1]!.toLocaleLowerCase(),
  }
})
const candidates = computed(() => {
  if (!mention.value) return []
  const query = mention.value.query
  return props.room.state.members.filter((member) =>
    member.display_name.toLocaleLowerCase().includes(query) || member.id.toLocaleLowerCase().includes(query))
})
const pickerOpen = computed(() => candidates.value.length > 0)

watch(() => mention.value?.query, () => { selected.value = 0 })

function resize() {
  const element = input.value
  if (!element) return
  element.style.height = 'auto'
  const max = 6 * 24
  element.style.height = `${Math.min(element.scrollHeight, max)}px`
  element.style.overflowY = element.scrollHeight > max ? 'auto' : 'hidden'
}

function stopTyping() {
  clearInterval(heartbeat)
  clearTimeout(focusTimer)
  if (typingActive) props.room.setTyping(false)
  typingActive = false
}

function updateTyping() {
  lastActivity = Date.now()
  if (typingActive) return
  typingActive = props.room.setTyping(true)
  if (!typingActive) return
  heartbeat = setInterval(() => {
    if (Date.now() - lastActivity >= IDLE_AFTER || !props.room.setTyping(true)) stopTyping()
  }, HEARTBEAT)
}

function onInput() {
  caret.value = input.value?.selectionStart ?? text.value.length
  dismissed.value = false
  resize()
  updateTyping()
}

function updateCaret() {
  caret.value = input.value?.selectionStart ?? 0
}

function onFocus() {
  focused.value = true
  updateCaret()
  clearTimeout(focusTimer)
  focusTimer = setTimeout(() => { if (focused.value) updateTyping() }, FOCUS_DELAY)
}

function onBlur() {
  focused.value = false
  stopTyping()
}

function onCompositionEnd() {
  composing.value = false
  onInput()
}

async function startMention() {
  const element = input.value
  if (!element) return
  const at = element.selectionStart ?? text.value.length
  const end = element.selectionEnd ?? at
  const before = text.value.slice(0, at)
  const inserted = before && !/[\s(（]$/u.test(before) ? ' @' : '@'
  text.value = before + inserted + text.value.slice(end)
  dismissed.value = false
  await nextTick()
  element.focus()
  element.setSelectionRange(at + inserted.length, at + inserted.length)
  caret.value = at + inserted.length
  resize()
}

async function choose(member: Member) {
  if (!mention.value) return
  const inserted = `@${member.display_name} `
  const position = mention.value.start + inserted.length
  text.value = text.value.slice(0, mention.value.start) + inserted + text.value.slice(caret.value)
  dismissed.value = true
  await nextTick()
  input.value?.focus()
  input.value?.setSelectionRange(position, position)
  caret.value = position
  resize()
  updateTyping()
}

async function send() {
  if (composing.value || !props.room.send(text.value)) return
  text.value = ''
  dismissed.value = true
  stopTyping()
  await nextTick()
  resize()
  input.value?.focus()
  emit('sent')
}

function onKeydown(event: KeyboardEvent) {
  if (event.isComposing || composing.value || event.keyCode === 229) return
  if (pickerOpen.value) {
    if (event.key === 'ArrowDown' || event.key === 'ArrowUp') {
      event.preventDefault()
      const direction = event.key === 'ArrowDown' ? 1 : -1
      selected.value = (selected.value + direction + candidates.value.length) % candidates.value.length
      return
    }
    if (event.key === 'Tab' || (event.key === 'Enter' && !event.shiftKey)) {
      event.preventDefault()
      const member = candidates.value[selected.value]
      if (member) void choose(member)
      return
    }
    if (event.key === 'Escape') {
      event.preventDefault()
      dismissed.value = true
      return
    }
  }
  if (event.key === 'Enter' && !event.shiftKey) {
    event.preventDefault()
    void send()
  }
}

watch(() => props.room.state.replyTo, async (message) => {
  if (!message) return
  await nextTick()
  input.value?.focus()
})
watch(() => props.room.state.connection, (connection) => {
  if (connection !== 'connected') stopTyping()
})
onBeforeUnmount(stopTyping)
</script>

<template>
  <footer class="composer">
    <div v-if="room.state.replyTo" class="reply-preview">
      <div>
        <strong>回复 {{ room.member(room.state.replyTo.author).display_name }}</strong>
        <p>{{ summary(room.state.replyTo.body) }}</p>
      </div>
      <button class="cancel-reply" aria-label="取消回复" @click="room.state.replyTo = null">×</button>
    </div>
    <div class="input-wrap">
      <MentionPicker v-if="pickerOpen" :members="candidates" :selected="selected" @choose="choose" @select="selected = $event" />
      <label for="message-input" class="sr-only">消息内容</label>
      <textarea
        id="message-input"
        ref="input"
        v-model="text"
        rows="1"
        placeholder="在客厅里说点什么…"
        :disabled="!room.state.loaded"
        :aria-expanded="pickerOpen"
        :aria-controls="pickerOpen ? 'mention-list' : undefined"
        :aria-activedescendant="pickerOpen ? `mention-option-${selected}` : undefined"
        aria-autocomplete="list"
        aria-describedby="composer-hint"
        @input="onInput"
        @keydown="onKeydown"
        @keyup="updateCaret"
        @click="updateCaret"
        @focus="onFocus"
        @blur="onBlur"
        @compositionstart="composing = true"
        @compositionupdate="updateTyping"
        @compositionend="onCompositionEnd"
      />
      <div class="composer-tools">
        <button class="tool-button" type="button" :disabled="!room.state.loaded" aria-label="提到某人" title="提到某人（@）" @mousedown.prevent @click="startMention">
          <svg width="18" height="18" viewBox="0 0 24 24" fill="none" aria-hidden="true"><circle cx="12" cy="12" r="3.6" stroke="currentColor" stroke-width="1.7" /><path d="M15.6 8.4v4.8a2.6 2.6 0 0 0 5.2 0V12a8.8 8.8 0 1 0-3.4 6.9" stroke="currentColor" stroke-width="1.7" stroke-linecap="round" /></svg>
        </button>
        <span id="composer-hint" class="composer-hint">
          {{ room.state.connection === 'connected' ? 'Enter 发送 · Shift + Enter 换行 · 支持 Markdown' : '连上之后，排队的消息会自动送出' }}
        </span>
        <button class="send-button" :disabled="!room.state.loaded || !text.trim() || composing" aria-label="发送消息" title="发送消息" @click="send">
          <svg width="18" height="18" viewBox="0 0 24 24" fill="none" aria-hidden="true"><path d="M12 19V5m0 0-6 6m6-6 6 6" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round" /></svg>
        </button>
      </div>
    </div>
  </footer>
</template>

<style src="../styles/composer.css"></style>
