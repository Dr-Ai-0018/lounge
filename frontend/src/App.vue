<script setup lang="ts">
import { nextTick, onBeforeUnmount, onMounted, ref } from 'vue'
import Header from './components/Header.vue'
import MessageList from './components/MessageList.vue'
import Composer from './components/Composer.vue'
import { createRoomStore } from './stores/room'
import type { ChatRow } from './stores/room'

const room = createRoomStore()
const list = ref<InstanceType<typeof MessageList>>()

function reply(row: ChatRow) {
  if (row.id !== null) room.state.replyTo = room.message(row.id) ?? null
}

async function onSent() {
  await nextTick()
  list.value?.goBottom()
}

onMounted(room.start)
onBeforeUnmount(room.stop)
</script>

<template>
  <main class="lounge">
    <Header :room="room" />
    <div v-if="room.state.connection !== 'connected'" class="connection-strip" :class="{ offline: room.state.connection === 'disconnected' }" role="status">
      {{ room.state.connection === 'connecting' ? '连接中…' : '已断开 · 正在自动重连' }}
    </div>
    <div v-if="room.state.error" class="room-error" role="alert">
      <span>{{ room.state.error }}</span>
      <button aria-label="关闭错误提示" @click="room.state.error = ''">关闭</button>
    </div>
    <MessageList ref="list" :room="room" @reply="reply" />
    <Composer :room="room" @sent="onSent" />
  </main>
</template>
