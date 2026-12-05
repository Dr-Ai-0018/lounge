<script setup lang="ts">
import { computed, nextTick, onBeforeUnmount, ref, watch } from 'vue'
import type { RoomStore } from '../stores/room'
import { initials, memberColor } from '../lib/presentation'

const props = defineProps<{ room: RoomStore }>()
const open = ref(false)
const panel = ref<HTMLElement>()
const trigger = ref<HTMLButtonElement>()

function names(ids: string[]): string {
  const list = ids.map((id) => props.room.member(id).display_name)
  if (list.length <= 1) return list.join('')
  return `${list.slice(0, -1).join('、')}和${list.at(-1)}`
}

const others = computed(() => props.room.state.members.filter((member) => member.id !== props.room.state.me))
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

function presence(id: string, kind: string): string {
  if (props.room.state.activity[id] === 'thinking') return '在想…'
  if (props.room.state.typing.includes(id)) return '正在输入…'
  if (kind === 'agent') return 'AI 伙伴'
  return props.room.state.online.includes(id) ? '在线' : '不在'
}

function onDocument(event: Event) {
  const target = event.target as Node
  if (!panel.value?.contains(target) && !trigger.value?.contains(target)) open.value = false
}

function onKey(event: KeyboardEvent) {
  if (event.key === 'Escape' && open.value) {
    open.value = false
    trigger.value?.focus()
  }
}

function unlisten() {
  document.removeEventListener('pointerdown', onDocument)
  document.removeEventListener('keydown', onKey)
}

watch(open, async (value) => {
  if (!value) return unlisten()
  document.addEventListener('pointerdown', onDocument)
  document.addEventListener('keydown', onKey)
  await nextTick()
  panel.value?.focus()
})
watch(() => props.room.roomName.value, (name) => { document.title = name }, { immediate: true })
onBeforeUnmount(unlisten)
</script>

<template>
  <header class="room-header">
    <div class="room-heading">
      <span class="lamp" :class="{ lit: room.state.loaded, glowing: awake.length > 0 }" aria-hidden="true" />
      <div class="room-text">
        <h1>{{ room.roomName.value }}</h1>
        <div aria-live="polite">
          <Transition name="status" mode="out-in">
            <p :key="status" :class="{ busy: awake.length > 0 }">{{ status }}</p>
          </Transition>
        </div>
      </div>
    </div>
    <div class="members">
      <button
        ref="trigger"
        class="member-stack"
        :aria-expanded="open"
        aria-controls="member-panel"
        :aria-label="`查看成员，共 ${room.state.members.length} 位`"
        @click="open = !open"
      >
        <span
          v-for="member in others.slice(0, 4)"
          :key="member.id"
          class="avatar"
          :style="{ '--member-color': memberColor(member) }"
          aria-hidden="true"
        >{{ initials(member.display_name) }}</span>
      </button>
      <div v-if="open" id="member-panel" ref="panel" class="member-panel" role="dialog" aria-label="成员" tabindex="-1">
        <p class="panel-title">{{ room.roomName.value }}里的人</p>
        <ul>
          <li v-for="member in room.state.members" :key="member.id" :style="{ '--member-color': memberColor(member) }">
            <span class="avatar" aria-hidden="true">{{ initials(member.display_name) }}</span>
            <span class="member-text">
              <strong>{{ member.display_name }}<small v-if="member.id === room.state.me">（你）</small></strong>
              <small>@{{ member.id }} · {{ member.id === room.state.me ? '在线' : presence(member.id, member.kind) }}</small>
            </span>
            <span
              class="dot"
              :class="{ on: member.kind === 'agent' || room.state.online.includes(member.id) }"
              aria-hidden="true"
            />
          </li>
        </ul>
      </div>
    </div>
  </header>
</template>

<style scoped>
.room-header {
  position: relative;
  z-index: 2;
  display: flex;
  align-items: center;
  justify-content: space-between;
  flex: none;
  gap: var(--space-4);
  padding: 10px var(--space-5);
  background: color-mix(in srgb, var(--surface) 92%, transparent);
  border-bottom: 1px solid var(--line);
  backdrop-filter: blur(10px);
}

.room-heading {
  display: flex;
  align-items: center;
  gap: 14px;
  min-width: 0;
}

/* The little lamp: off while connecting, on when you are home, brighter when someone is busy. */
.lamp {
  position: relative;
  width: 12px;
  height: 12px;
  flex: none;
  margin-left: 4px;
  border-radius: 50%;
  background: var(--line);
  transition: background-color 0.6s ease, box-shadow 0.6s ease;
}

.lamp.lit {
  background: var(--lamp);
  box-shadow: 0 0 0 4px color-mix(in srgb, var(--lamp) 16%, transparent), 0 0 14px 3px color-mix(in srgb, var(--lamp) 28%, transparent);
}

.lamp.glowing {
  box-shadow: 0 0 0 5px color-mix(in srgb, var(--lamp) 24%, transparent), 0 0 22px 8px color-mix(in srgb, var(--lamp) 45%, transparent);
}

.room-text {
  min-width: 0;
}

h1 {
  font-size: 17px;
  font-weight: 600;
  line-height: 1.35;
}

.room-text p.busy {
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

.room-text p {
  overflow: hidden;
  color: var(--muted);
  font-size: 12.5px;
  line-height: 1.4;
  text-overflow: ellipsis;
  white-space: nowrap;
}

.members {
  position: relative;
  flex: none;
}

.member-stack {
  display: flex;
  align-items: center;
  padding: 4px 6px;
  border-radius: 999px;
}

.member-stack:hover {
  background: var(--accent-soft);
}

.member-stack .avatar {
  width: 32px;
  height: 32px;
  font-size: 13px;
  box-shadow: 0 0 0 2px var(--surface);
}

.member-stack .avatar + .avatar {
  margin-left: -8px;
}

.member-panel {
  outline: none;
  position: absolute;
  top: calc(100% + 8px);
  right: 0;
  width: 260px;
  padding: 10px 6px 6px;
  background: var(--bubble);
  border-radius: 14px;
  box-shadow: var(--shadow-float);
}

.panel-title {
  padding: 0 10px 6px;
  color: var(--muted);
  font-size: 12px;
}

.member-panel ul {
  margin: 0;
  padding: 0;
  list-style: none;
}

.member-panel li {
  display: flex;
  align-items: center;
  gap: 10px;
  padding: 7px 10px;
  border-radius: 10px;
}

.member-text {
  display: flex;
  flex: 1;
  flex-direction: column;
  min-width: 0;
  line-height: 1.35;
}

.member-text strong {
  font-size: 14px;
  font-weight: 600;
}

.member-text small {
  overflow: hidden;
  color: var(--muted);
  font-size: 12px;
  font-weight: 400;
  text-overflow: ellipsis;
  white-space: nowrap;
}

.dot {
  width: 8px;
  height: 8px;
  flex: none;
  border-radius: 50%;
  background: var(--line);
}

.dot.on {
  background: var(--online);
}

@media (max-width: 600px) {
  .room-header {
    padding: 8px var(--space-3);
  }
}
</style>
