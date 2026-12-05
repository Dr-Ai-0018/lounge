<script setup lang="ts">
import { watch } from 'vue'
import type { Member } from '../lib/protocol'
import { initials, memberColor } from '../lib/presentation'

const props = defineProps<{
  members: Member[]
  selected: number
}>()
const emit = defineEmits<{
  choose: [member: Member]
  select: [index: number]
}>()
watch(() => props.selected, () => {
  document.getElementById(`mention-option-${props.selected}`)?.scrollIntoView({ block: 'nearest' })
}, { flush: 'post' })
</script>

<template>
  <div class="mention-popup">
    <div class="mention-heading">提及成员 <span>↑↓ 选择 · Enter 确认</span></div>
    <ul id="mention-list" role="listbox" aria-label="选择要提及的成员">
      <li
        v-for="(member, index) in members"
        :id="`mention-option-${index}`"
        :key="member.id"
        role="option"
        :aria-selected="index === selected"
        :class="{ selected: index === selected }"
        :style="{ '--member-color': memberColor(member) }"
        @mousedown.prevent
        @mousemove="emit('select', index)"
        @click="emit('choose', member)"
      >
        <span class="avatar" aria-hidden="true">{{ initials(member.display_name) }}</span>
        <span class="mention-member"><strong>{{ member.display_name }}</strong><small>@{{ member.id }}</small></span>
        <span v-if="member.kind === 'agent'" class="kind-tag">智能体</span>
      </li>
    </ul>
  </div>
</template>

<style scoped>
.mention-popup {
  position: absolute;
  z-index: 2;
  bottom: calc(100% + 6px);
  left: 0;
  width: min(360px, 100%);
  overflow: hidden;
  background: var(--surface);
  border: 1px solid var(--line);
  border-radius: var(--radius);
  box-shadow: var(--shadow);
}

.mention-heading {
  display: flex;
  justify-content: space-between;
  padding: 10px var(--space-3);
  color: var(--muted);
  border-bottom: 1px solid var(--line);
  font-size: 11px;
}

ul {
  max-height: min(264px, 35dvh);
  margin: 0;
  padding: var(--space-1);
  overflow-y: auto;
  list-style: none;
}

li {
  display: flex;
  align-items: center;
  gap: var(--space-3);
  padding: var(--space-2);
  border-radius: var(--radius-sm);
  cursor: pointer;
}

li.selected {
  background: var(--accent-soft);
}

.mention-member {
  display: flex;
  flex: 1;
  flex-direction: column;
  min-width: 0;
}

strong {
  overflow: hidden;
  font-size: 13px;
  font-weight: 500;
  text-overflow: ellipsis;
  white-space: nowrap;
}

small {
  color: var(--muted);
  font-size: 11px;
}
</style>
