<script setup lang="ts">
import { computed, nextTick, onBeforeUnmount, ref, watch } from 'vue'
import type { Member } from '../lib/protocol'
import type { RoomStore } from '../stores/room'
import { summary } from '../lib/presentation'
import MentionPicker from './MentionPicker.vue'
import TypingBar from './TypingBar.vue'

const props = defineProps<{ room: RoomStore }>()
const emit = defineEmits<{ sent: [] }>()
const input = ref<HTMLTextAreaElement>()
const text = ref('')
const caret = ref(0)
const focused = ref(false)
const dismissed = ref(false)
const selected = ref(0)
const composing = ref(false)
let lastTyping = -Infinity
let typingActive = false
let idleTimer: ReturnType<typeof setTimeout> | undefined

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
  clearTimeout(idleTimer)
  if (typingActive) props.room.setTyping(false)
  typingActive = false
}

function updateTyping() {
  clearTimeout(idleTimer)
  if (!text.value.trim()) {
    stopTyping()
    return
  }
  const now = Date.now()
  if (now - lastTyping >= 3000 && props.room.state.connection === 'connected') {
    props.room.setTyping(true)
    lastTyping = now
    typingActive = true
  }
  idleTimer = setTimeout(stopTyping, 4500)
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
}

function onBlur() {
  focused.value = false
  stopTyping()
}

function onCompositionEnd() {
  composing.value = false
  onInput()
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
  props.room.setTyping(false)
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
    <TypingBar :room="room" />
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
        placeholder="说点什么，@ 提及伙伴…"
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
        @compositionend="onCompositionEnd"
      />
      <button class="send-button" :disabled="!room.state.loaded || !text.trim() || composing" aria-label="发送消息" title="发送消息" @click="send">
        <svg width="20" height="20" viewBox="0 0 24 24" fill="none" aria-hidden="true"><path d="m4 4 17 8-17 8 3-8-3-8Z" stroke="currentColor" stroke-width="1.7" stroke-linejoin="round" /><path d="M7 12h14" stroke="currentColor" stroke-width="1.7" /></svg>
      </button>
    </div>
    <div id="composer-hint" class="composer-hint">
      <span>{{ room.state.connection === 'connected' ? 'Enter 发送 · Shift + Enter 换行' : '连接恢复后，将自动发送排队中的消息' }}</span>
      <span class="plain-text-note">纯文本，安心聊</span>
    </div>
  </footer>
</template>

<style src="../styles/composer.css"></style>
