<script setup lang="ts">
import { computed } from 'vue'
import type { RoomStore } from '../stores/room'

const props = defineProps<{ room: RoomStore }>()
const description = computed(() => {
  const ids = props.room.state.typing.filter((id) => id !== props.room.state.me)
  if (!ids.length) return ''
  const names = ids.slice(0, 3).map((id) => props.room.member(id).display_name).join('、')
  return `${names}${ids.length > 3 ? `等 ${ids.length} 人` : ''} 正在输入…`
})
</script>

<template>
  <div class="typing-bar" role="status" aria-live="polite">{{ description }}</div>
</template>

<style scoped>
.typing-bar {
  min-height: 23px;
  padding-inline: var(--space-2);
  overflow: hidden;
  color: var(--accent);
  font-size: 12px;
  text-overflow: ellipsis;
  white-space: nowrap;
}
</style>
