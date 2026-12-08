<script setup lang="ts">
import MemberAvatar from './MemberAvatar.vue'
import { computed } from 'vue'
import type { RoomStore } from '../stores/room'
import { joinNames, memberColor } from '../lib/presentation'

const props = defineProps<{ room: RoomStore }>()
const MAX_AVATARS = 3

// Me first, so my own avatar sits at the front while I type.
const busy = computed(() => [...props.room.state.typing]
  .sort((a, b) => Number(b === props.room.state.me) - Number(a === props.room.state.me))
  .map((id) => ({
    member: props.room.member(id),
    name: id === props.room.state.me ? '我' : props.room.member(id).display_name,
    thinking: props.room.state.activity[id] === 'thinking',
  })))

const text = computed(() => {
  const list = busy.value
  if (list.length > MAX_AVATARS) return `${list.length} 人正在忙…`
  const names = (thinking: boolean) => joinNames(list.filter((item) => item.thinking === thinking).map((item) => item.name))
  const typing = names(false)
  const thinking = names(true)
  return [typing && `${typing}正在输入`, thinking && `${thinking}在想`].filter(Boolean).join('，')
})
const onlyThinking = computed(() => busy.value.every((item) => item.thinking))
</script>

<template>
  <Transition name="typing-bar">
    <div v-if="busy.length" class="typing-bar" :class="{ thinking: onlyThinking }" aria-live="polite">
      <span class="typing-faces" aria-hidden="true">
        <TransitionGroup name="face">
          <MemberAvatar
            v-for="{ member } in busy.slice(0, MAX_AVATARS)"
            :key="member.id"
            class="typing-face"
            :style="{ '--member-color': memberColor(member) }"
            :member="member"
          />
        </TransitionGroup>
        <span v-if="busy.length > MAX_AVATARS" class="avatar typing-face more">+{{ busy.length - MAX_AVATARS }}</span>
      </span>
      <span class="typing-text">{{ text }}</span>
      <span class="typing-dots" aria-hidden="true"><i /><i /><i /></span>
    </div>
  </Transition>
</template>

<style scoped>
.typing-bar {
  position: absolute;
  bottom: 100%;
  left: 50%;
  z-index: 3;
  display: flex;
  align-items: center;
  gap: 8px;
  width: min(920px, 100%);
  padding: 6px calc(var(--space-5) + 8px) 4px;
  background: linear-gradient(to top, var(--chat) 55%, color-mix(in srgb, var(--chat) 0%, transparent));
  color: var(--muted);
  font-size: 12.5px;
  transform: translateX(-50%);
  pointer-events: none;
}

.typing-faces {
  display: flex;
  align-items: center;
}

.typing-face {
  width: 22px;
  height: 22px;
  font-size: 10.5px;
  box-shadow: 0 0 0 2px var(--chat);
}

.typing-face + .typing-face {
  margin-left: -7px;
}

.typing-face.more {
  --member-color: var(--muted);
}

.typing-text {
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
}

.typing-dots {
  display: inline-flex;
  gap: 3px;
  margin-left: -3px;
}

.typing-dots i {
  width: 4px;
  height: 4px;
  border-radius: 50%;
  background: currentColor;
  animation: typing-bar-dot 1.2s ease-in-out infinite;
}

.typing-dots i:nth-child(2) { animation-delay: 0.15s; }
.typing-dots i:nth-child(3) { animation-delay: 0.3s; }

.thinking .typing-dots i {
  animation-duration: 2s;
}

.thinking .typing-dots i:nth-child(2) { animation-delay: 0.3s; }
.thinking .typing-dots i:nth-child(3) { animation-delay: 0.6s; }

@keyframes typing-bar-dot {
  0%, 60%, 100% { opacity: 0.3; transform: translateY(0); }
  30% { opacity: 1; transform: translateY(-2px); }
}

.typing-bar-enter-active,
.typing-bar-leave-active {
  transition: opacity 0.2s ease, transform 0.2s ease;
}

.typing-bar-enter-from,
.typing-bar-leave-to {
  opacity: 0;
  transform: translate(-50%, 4px);
}

.face-enter-active,
.face-leave-active {
  transition: opacity 0.2s ease, transform 0.2s ease;
}

.face-enter-from,
.face-leave-to {
  opacity: 0;
  transform: scale(0.6);
}

.face-leave-active {
  position: absolute;
}

@media (max-width: 600px) {
  .typing-bar {
    padding-inline: calc(var(--space-3) + 8px);
  }
}
</style>
