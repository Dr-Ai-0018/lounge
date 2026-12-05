<script setup lang="ts">
import type { RoomStore } from '../stores/room'
import { initials, memberColor } from '../lib/presentation'

defineProps<{ room: RoomStore }>()
</script>

<template>
  <header class="room-header">
    <div class="room-heading">
      <div class="room-symbol" aria-hidden="true">L</div>
      <div>
        <h1>Lounge</h1>
        <p>{{ room.state.loaded ? `${room.state.members.length} 位成员` : '大家的客厅' }}</p>
      </div>
    </div>
    <ul class="member-list" aria-label="房间成员">
      <li
        v-for="member in room.state.members"
        :key="member.id"
        class="member"
        :style="{ '--member-color': memberColor(member) }"
        :title="`${member.display_name} · ${member.kind === 'agent' ? '智能体' : room.state.online.includes(member.id) ? '在线' : '离线'}`"
      >
        <span class="avatar" aria-hidden="true">{{ initials(member.display_name) }}</span>
        <span class="member-name">{{ member.display_name }}</span>
        <span v-if="member.kind === 'agent'" class="kind-tag">智能体</span>
        <span v-else class="presence" :class="{ online: room.state.online.includes(member.id) }">
          <span class="sr-only">{{ room.state.online.includes(member.id) ? '在线' : '离线' }}</span>
        </span>
      </li>
    </ul>
  </header>
</template>

<style scoped>
.room-header {
  display: flex;
  align-items: center;
  justify-content: space-between;
  flex: none;
  gap: var(--space-5);
  padding: var(--space-4) var(--space-5);
  border-bottom: 1px solid var(--line);
}

.room-heading {
  display: flex;
  align-items: center;
  gap: var(--space-3);
  flex: none;
}

.room-symbol {
  display: grid;
  place-items: center;
  width: 42px;
  height: 42px;
  border-radius: var(--radius);
  background: var(--accent-soft);
  color: var(--accent);
  font-size: 24px;
  font-weight: 600;
}

h1 {
  font-size: 18px;
  line-height: 1.3;
  letter-spacing: 0.2px;
}

.room-heading p {
  color: var(--muted);
  font-size: 12px;
}

.member-list {
  display: flex;
  align-items: center;
  gap: var(--space-4);
  min-width: 0;
  margin: 0;
  padding: var(--space-1) 0;
  list-style: none;
  overflow-x: auto;
}

.member {
  display: flex;
  align-items: center;
  gap: var(--space-2);
  flex: none;
  font-size: 12px;
}

.member-name {
  max-width: 120px;
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
}

.presence {
  position: relative;
  width: 7px;
  height: 7px;
  border-radius: 50%;
  background: var(--muted);
  opacity: 0.4;
}

.presence.online {
  background: var(--online);
  opacity: 1;
}

@media (max-width: 760px) {
  .room-header {
    align-items: stretch;
    flex-direction: column;
    gap: var(--space-2);
    padding: var(--space-3) var(--space-4);
  }

  .room-symbol {
    width: 36px;
    height: 36px;
    font-size: 22px;
  }

  .member .avatar {
    display: none;
  }

  .member-list {
    gap: var(--space-4);
  }
}
</style>
