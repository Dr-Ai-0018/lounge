<script setup lang="ts">
import { ref, watch } from 'vue'
import type { Member } from '../lib/protocol'

// Changing a picture goes over HTTP (guide/protocol.md, "Member avatars"); the room then
// broadcasts member.updated, so every open tab, this one included, updates from that event.
const props = defineProps<{ member: Member }>()
const open = ref(false)
const busy = ref(false)
const error = ref('')
const custom = ref('')
const file = ref<HTMLInputElement>()
const SUGGESTED = ['🌙', '🐬', '☕', '🌿', '🦊', '🐱', '🌻', '📚', '🍵', '🎧']
const MAX_BYTES = 1024 * 1024

watch(() => props.member.id, () => {
  open.value = false
  error.value = ''
  custom.value = ''
})

const REASONS: Record<number, string> = {
  401: '登录过期了，请重新登录',
  403: '要先登录才能换头像',
  413: '图片太大了，请选 1 MB 以内的',
  415: '只支持 PNG、JPEG、WebP 或 GIF',
  422: '请只放一个表情',
}

async function send(init: RequestInit) {
  busy.value = true
  error.value = ''
  try {
    const response = await fetch(`/api/members/${encodeURIComponent(props.member.id)}/avatar`, {
      credentials: 'same-origin',
      ...init,
    })
    if (!response.ok) {
      error.value = REASONS[response.status] ?? '没换成，稍后再试'
      return
    }
    open.value = false
    custom.value = ''
  } catch {
    error.value = '连不上客厅，稍后再试'
  } finally {
    busy.value = false
  }
}

function setEmoji(emoji: string) {
  const value = emoji.trim()
  if (!value) return
  void send({ method: 'PUT', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify({ emoji: value }) })
}

function upload(event: Event) {
  const input = event.target as HTMLInputElement
  const picked = input.files?.[0]
  input.value = ''
  if (!picked) return
  if (picked.size > MAX_BYTES) {
    error.value = REASONS[413]!
    return
  }
  void send({ method: 'PUT', body: picked })
}
</script>

<template>
  <div class="avatar-editor">
    <button class="text-button" :aria-expanded="open" @click="open = !open">{{ open ? '收起' : '换头像' }}</button>
    <div v-if="open" class="avatar-panel">
      <div class="avatar-choices" role="group" aria-label="选一个表情当头像">
        <button
          v-for="emoji in SUGGESTED"
          :key="emoji"
          class="avatar-choice"
          :class="{ current: member.avatar?.type === 'emoji' && member.avatar.emoji === emoji }"
          :disabled="busy"
          :aria-label="`用 ${emoji} 当头像`"
          @click="setEmoji(emoji)"
        >{{ emoji }}</button>
      </div>
      <form class="avatar-custom" @submit.prevent="setEmoji(custom)">
        <input v-model="custom" maxlength="16" placeholder="或者放一个别的表情" aria-label="自定义表情" :disabled="busy">
        <button class="pill-button" :disabled="busy || !custom.trim()">用这个</button>
      </form>
      <div class="avatar-actions">
        <button class="pill-button" :disabled="busy" @click="file?.click()">上传图片</button>
        <button v-if="member.avatar" class="text-button" :disabled="busy" @click="send({ method: 'DELETE' })">恢复默认</button>
        <input ref="file" type="file" accept="image/png,image/jpeg,image/webp,image/gif" hidden @change="upload">
      </div>
      <p v-if="error" class="avatar-error" role="alert">{{ error }}</p>
    </div>
  </div>
</template>
