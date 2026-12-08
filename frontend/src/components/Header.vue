<script setup lang="ts">
import { computed, watch } from 'vue'
import type { RoomStore } from '../stores/room'
import { joinNames } from '../lib/presentation'

const props = defineProps<{ room: RoomStore, infoOpen: boolean }>()
const emit = defineEmits<{ menu: [], info: [] }>()

function names(ids: string[]): string {
  return joinNames(ids.map((id) => props.room.member(id).display_name))
}

const awake = computed(() => props.room.state.typing.filter((id) => id !== props.room.state.me))
const status = computed(() => {
  const state = props.room.state
  if (!state.loaded) return state.connection === 'disconnected' ? '门暂时关着，正在重新连接' : '正在开门…'
  if (awake.value.length) {
    const thinking = awake.value.filter((id) => state.activity[id] === 'thinking')
    const typing = awake.value.filter((id) => state.activity[id] !== 'thinking')
    const say = (ids: string[], verb: string) => `${names(ids.slice(0, 3))}${ids.length > 3 ? '等人' : ''}${verb}`
    return [typing.length && say(typing, '正在输入…'), thinking.length && say(thinking, '在想…')]
      .filter(Boolean).join(' · ')
  }
  const agents = state.members.filter((member) => member.kind === 'agent').map((member) => member.id)
  const humans = state.members
    .filter((member) => member.kind === 'human' && member.id !== state.me && state.online.includes(member.id))
    .map((member) => member.id)
  const parts = []
  if (agents.length) parts.push(`${names(agents)}在家`)
  if (humans.length) parts.push(`${names(humans)}在线`)
  return parts.join(' · ') || '只有你在'
})

watch(() => props.room.roomName.value, (name) => { document.title = name }, { immediate: true })
</script>

<template>
  <header class="room-header">
    <button class="icon-button menu-button" aria-label="打开成员栏" @click="emit('menu')">
      <svg viewBox="0 0 20 20" width="20" height="20" aria-hidden="true"><path d="M3 5h14M3 10h14M3 15h14" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" /></svg>
    </button>
    <span class="lamp" :class="{ lit: room.state.loaded, glowing: awake.length > 0 }" aria-hidden="true" />
    <div class="room-text">
      <h1>{{ room.roomName.value }}</h1>
      <div aria-live="polite">
        <Transition name="status" mode="out-in">
          <p :key="status" :class="{ busy: awake.length > 0 }"><span v-if="room.state.room?.quiet" class="quiet-badge">静音中</span>{{ status }}</p>
        </Transition>
      </div>
    </div>
    <div class="header-tools">
      <button class="icon-button" :aria-pressed="infoOpen" aria-label="房间信息" title="房间信息" @click="emit('info')">
        <svg viewBox="0 0 20 20" width="20" height="20" aria-hidden="true"><circle cx="10" cy="10" r="7.2" fill="none" stroke="currentColor" stroke-width="1.6" /><path d="M10 9v4.5" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" /><circle cx="10" cy="6.4" r="1.1" fill="currentColor" /></svg>
      </button>
    </div>
  </header>
</template>

<style scoped>
.room-header {
  position: relative;
  z-index: 2;
  display: flex;
  align-items: center;
  flex: none;
  gap: var(--space-3);
  box-sizing: border-box;
  height: 56px;
  padding: 8px var(--space-5);
  background: color-mix(in srgb, var(--chat) 90%, transparent);
  border-bottom: 1px solid var(--line);
  backdrop-filter: blur(10px);
}

.room-header .lamp,
.menu-button {
  display: none;
}

.room-text {
  display: flex;
  flex: 1;
  align-items: baseline;
  gap: 12px;
  min-width: 0;
}

/* On wide screens the sidebar already names the room; the bar only says who is home. */
h1 {
  position: absolute;
  width: 1px;
  height: 1px;
  overflow: hidden;
  clip-path: inset(50%);
  font-family: var(--serif);
  font-size: 18px;
  font-weight: 600;
  line-height: 1.3;
  letter-spacing: 0.02em;
  white-space: nowrap;
}

.room-text > div {
  min-width: 0;
}

.room-text p {
  overflow: hidden;
  color: var(--muted);
  font-size: 13.5px;
  line-height: 1.4;
  text-overflow: ellipsis;
  white-space: nowrap;
}

.quiet-badge {
  margin-right: 6px;
  padding: 1px 7px;
  border-radius: 999px;
  background: var(--accent-soft);
  color: var(--accent);
  font-size: 11.5px;
  font-weight: 600;
}

.room-text p.busy {
  color: var(--accent);
}

.header-tools {
  display: flex;
  flex: none;
  gap: 2px;
}

.header-tools .icon-button[aria-pressed='true'] {
  background: var(--accent-soft);
  color: var(--accent);
}

.status-enter-active,
.status-leave-active {
  transition: opacity 0.15s ease, transform 0.15s ease;
}

.status-enter-from {
  opacity: 0;
  transform: translateY(4px);
}

.status-leave-to {
  opacity: 0;
  transform: translateY(-4px);
}

@media (max-width: 899px) {
  .room-header {
    padding: 8px var(--space-3);
  }

  .menu-button,
  .room-header .lamp {
    display: grid;
  }

  .room-header .lamp {
    display: block;
  }

  h1 {
    position: static;
    width: auto;
    height: auto;
    overflow: visible;
    clip-path: none;
  }
}
</style>
