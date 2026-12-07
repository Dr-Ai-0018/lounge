<script setup lang="ts">
import { computed, ref } from 'vue'
import type { RoomStore } from '../stores/room'
import type { Member } from '../lib/protocol'
import { initials, memberColor, presence } from '../lib/presentation'
import { useOverlay } from '../lib/overlay'

const props = defineProps<{ room: RoomStore, open: boolean, selected: string | null }>()
const emit = defineEmits<{ select: [id: string], close: [] }>()
const el = ref<HTMLElement>()

const agents = computed(() => props.room.state.members.filter((member) => member.kind === 'agent'))
const humans = computed(() => props.room.state.members.filter((member) => member.kind === 'human' && member.id !== props.room.state.me))
const me = computed(() => props.room.state.members.find((member) => member.id === props.room.state.me))
const busy = computed(() => agents.value.some((member) => props.room.state.activity[member.id]))

function status(member: Member) {
  return presence(props.room.state, member)
}

useOverlay(() => props.open, el, () => emit('close'))
</script>

<template>
  <div class="sidebar-scrim" :class="{ open }" aria-hidden="true" @click="emit('close')" />
  <nav ref="el" class="sidebar" :class="{ open }" aria-label="客厅成员" tabindex="-1">
    <div class="side-brand">
      <span class="lamp" :class="{ lit: room.state.loaded, glowing: busy }" aria-hidden="true" />
      <div class="side-brand-text">
        <strong>{{ room.roomName.value }}</strong>
        <small>{{ room.state.members.length }} 位成员</small>
      </div>
      <button class="icon-button side-close" aria-label="收起成员栏" @click="emit('close')">✕</button>
    </div>

    <div class="side-scroll">
      <template v-for="group in [{ title: 'AI 伙伴', list: agents }, { title: '家人', list: humans }]" :key="group.title">
        <section v-if="group.list.length" class="side-section">
          <h2>{{ group.title }}</h2>
          <ul>
            <li v-for="member in group.list" :key="member.id">
              <button
                class="member-row"
                :class="{ active: selected === member.id, [status(member).tone]: true }"
                :aria-current="selected === member.id ? 'true' : undefined"
                :style="{ '--member-color': memberColor(member) }"
                @click="emit('select', member.id)"
              >
                <span class="avatar-wrap">
                  <span class="avatar" aria-hidden="true">{{ initials(member.display_name) }}</span>
                  <span class="status-dot" aria-hidden="true" />
                </span>
                <span class="member-row-text">
                  <strong>{{ member.display_name }}</strong>
                  <small>{{ status(member).label }}</small>
                </span>
              </button>
            </li>
          </ul>
        </section>
      </template>
    </div>

    <button v-if="me" class="side-footer" :class="{ active: selected === me.id }" :style="{ '--member-color': memberColor(me) }" @click="emit('select', me.id)">
      <span class="avatar" aria-hidden="true">{{ initials(me.display_name) }}</span>
      <span class="member-row-text">
        <strong>{{ me.display_name }}</strong>
        <small>{{ room.state.connection === 'connected' ? '在客厅里' : '正在回来…' }}</small>
      </span>
    </button>
  </nav>
</template>
