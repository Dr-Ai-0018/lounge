<script setup lang="ts">
import { computed } from 'vue'
import { initials, memberColor, mentionParts, summary } from '../lib/presentation'
import type { ChatRow, RoomStore } from '../stores/room'

const props = defineProps<{
  row: ChatRow
  room: RoomStore
  grouped: boolean
  active: boolean
  animate: boolean
}>()
const emit = defineEmits<{
  reply: [row: ChatRow]
  jump: [id: number]
}>()
const author = computed(() => props.room.member(props.row.author))
const own = computed(() => props.row.author === props.room.state.me)
const parts = computed(() => mentionParts(props.row.body, props.room.state.members))
const quoted = computed(() => props.row.reply_to === null ? undefined : props.room.message(props.row.reply_to))
const time = computed(() => new Date(props.row.created_at).toLocaleTimeString('zh-CN', {
  hour: '2-digit',
  minute: '2-digit',
}))
const fullTime = computed(() => new Date(props.row.created_at).toLocaleString('zh-CN'))
</script>

<template>
  <article
    :id="row.id === null ? undefined : `message-${row.id}`"
    class="message-row"
    :class="{
      own,
      grouped,
      draft: row.draft,
      active,
      'can-animate': animate,
    }"
    :style="{ '--member-color': memberColor(author) }"
    :data-message-key="row.key"
    tabindex="-1"
    :aria-label="`${author.display_name}，${fullTime}${row.draft ? '，草稿' : ''}`"
  >
    <div class="avatar-slot">
      <span v-if="!grouped" class="avatar" aria-hidden="true">{{ initials(author.display_name) }}</span>
    </div>
    <div class="message-content">
      <div v-if="!grouped" class="author-line">
        <span class="author-name">{{ author.display_name }}</span>
        <span v-if="author.kind === 'agent'" class="kind-tag">智能体</span>
        <span v-if="own" class="self-label">你</span>
      </div>
      <div class="bubble">
        <button
          v-if="row.reply_to !== null"
          class="quote"
          :aria-label="quoted ? `查看 ${room.member(quoted.author).display_name} 的原消息` : '原消息不在当前列表：更早的消息'"
          @click="emit('jump', row.reply_to)"
        >
          <span class="quote-author">{{ quoted ? room.member(quoted.author).display_name : '更早的消息' }}</span>
          <span class="quote-summary">{{ quoted ? summary(quoted.body) : '原消息尚未加载' }}</span>
        </button>
        <p class="message-body"><template v-for="(part, index) in parts" :key="index"><span :class="{ mention: part.mention }">{{ part.text }}</span></template><span v-if="row.draft" class="stream-cursor" aria-hidden="true">▎</span></p>
        <div class="message-meta">
          <span v-if="row.draft">草稿</span>
          <span v-if="row.delivery === 'queued'">等待连接</span>
          <span v-if="row.delivery === 'sending'">发送中</span>
          <time :datetime="row.created_at" :title="fullTime">{{ time }}</time>
          <button v-if="row.id !== null" class="reply-action" @click="emit('reply', row)">回复</button>
        </div>
      </div>
      <div v-if="row.delivery === 'failed'" class="delivery-error" role="status">
        <span>{{ row.error }}</span>
        <button class="text-button" @click="room.retry(row)">重试</button>
      </div>
    </div>
  </article>
</template>

<style src="../styles/messages.css"></style>
