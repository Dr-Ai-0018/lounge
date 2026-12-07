<script setup lang="ts">
import { computed } from 'vue'
import type { RoomStore } from '../stores/room'
import { initials, memberColor, presence } from '../lib/presentation'

const props = defineProps<{ room: RoomStore, id: string }>()
const member = computed(() => props.room.member(props.id))
const status = computed(() => presence(props.room.state, member.value))
const isMe = computed(() => props.id === props.room.state.me)
</script>

<template>
  <div class="profile" :style="{ '--member-color': memberColor(member) }">
    <div class="profile-card">
      <span class="avatar avatar-lg" aria-hidden="true">{{ initials(member.display_name) }}</span>
      <div>
        <h3>{{ member.display_name }}<small v-if="isMe">（你）</small></h3>
        <p class="profile-id">@{{ member.id }}</p>
      </div>
    </div>
    <dl class="profile-facts">
      <div>
        <dt>身份</dt>
        <dd>{{ member.kind === 'agent' ? 'AI 伙伴' : '家人' }}</dd>
      </div>
      <div>
        <dt>现在</dt>
        <dd class="profile-status" :class="status.tone"><span class="status-dot" aria-hidden="true" />{{ status.label }}</dd>
      </div>
    </dl>
    <slot />
  </div>
</template>
