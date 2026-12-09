<script setup lang="ts">
import { computed, nextTick, onBeforeUnmount, onMounted, ref } from 'vue'
import Header from './components/Header.vue'
import Sidebar from './components/Sidebar.vue'
import SidePanel from './components/SidePanel.vue'
import MemberProfile from './components/MemberProfile.vue'
import RoomInfo from './components/RoomInfo.vue'
import MessageList from './components/MessageList.vue'
import Composer from './components/Composer.vue'
import Login from './components/Login.vue'
import TypingBar from './components/TypingBar.vue'
import { createRoomStore } from './stores/room'
import { useAttention } from './lib/attention'
import type { ChatRow } from './stores/room'

type Panel = { kind: 'room' } | { kind: 'member', id: string }

const room = createRoomStore()
const attention = useAttention(room)
const list = ref<InstanceType<typeof MessageList>>()
const drawer = ref(false)
const panel = ref<Panel | null>(null)

const selected = computed(() => panel.value?.kind === 'member' ? panel.value.id : null)
const panelTitle = computed(() => {
  if (!panel.value) return ''
  return panel.value.kind === 'room' ? '房间信息' : room.member(panel.value.id).display_name
})

function reply(row: ChatRow) {
  if (row.id !== null) room.state.replyTo = room.message(row.id) ?? null
}

function selectMember(id: string) {
  panel.value = selected.value === id ? null : { kind: 'member', id }
  drawer.value = false
}

function toggleInfo() {
  panel.value = panel.value?.kind === 'room' ? null : { kind: 'room' }
}

async function signOut(everywhere: boolean) {
  if (everywhere && !window.confirm('所有设备（包括这台）都会退出登录，确定吗？')) return
  panel.value = null
  await room.signOut(everywhere)
}

async function onSent() {
  await nextTick()
  list.value?.goBottom()
}

onMounted(room.start)
onBeforeUnmount(room.stop)
</script>

<template>
  <Login v-if="room.state.auth === 'login'" @done="room.start" />
  <div v-else-if="room.state.auth === 'checking'" class="login-wait" aria-busy="true" />
  <div v-else class="lounge" :class="{ 'has-panel': panel }">
    <Sidebar :room="room" :attention="attention" :open="drawer" :selected="selected" @select="selectMember" @close="drawer = false" />
    <main class="chat-pane">
      <Header :room="room" :info-open="panel?.kind === 'room'" @menu="drawer = true" @info="toggleInfo" />
      <div v-if="room.state.connection !== 'connected'" class="connection-strip" :class="{ offline: room.state.connection === 'disconnected' }" role="status">
        {{ room.state.connection === 'connecting' ? '连接中…' : '已断开 · 正在自动重连' }}
      </div>
      <div v-if="room.state.error" class="room-error" role="alert">
        <span>{{ room.state.error }}</span>
        <button aria-label="关闭错误提示" @click="room.state.error = ''">关闭</button>
      </div>
      <MessageList ref="list" :room="room" @reply="reply" />
      <Transition name="notice">
        <div v-if="room.state.notice" class="notice-toast" role="status">{{ room.state.notice }}</div>
      </Transition>
      <div class="composer-dock">
        <TypingBar :room="room" />
        <div v-if="room.state.room?.quiet" class="quiet-strip">
          <span>客厅静音中：消息照常保存，但不会叫醒 AI</span>
          <button class="text-button" @click="room.setQuiet(false)">解除</button>
        </div>
        <Composer :room="room" @sent="onSent" />
      </div>
    </main>
    <SidePanel :title="panelTitle" :open="panel !== null" @close="panel = null">
      <RoomInfo v-if="panel?.kind === 'room'" :room="room" />
      <MemberProfile v-else-if="panel?.kind === 'member'" :key="panel.id" :room="room" :id="panel.id">
        <div v-if="panel.id === room.state.me && room.state.authEnabled" class="profile-actions">
          <button class="pill-button" @click="signOut(false)">退出登录</button>
          <button class="text-button sign-out-all" @click="signOut(true)">让所有设备下线</button>
          <p class="muted-note">手机丢了或在别人电脑上登过，就点"让所有设备下线"，之后每台设备都要重新输密码和验证码。</p>
        </div>
      </MemberProfile>
    </SidePanel>
  </div>
</template>
