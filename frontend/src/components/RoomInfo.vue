<script setup lang="ts">
import type { RoomStore } from '../stores/room'

defineProps<{ room: RoomStore }>()
</script>

<template>
  <div class="room-info">
    <section>
      <h3>{{ room.roomName.value }}</h3>
      <p class="muted">{{ room.state.members.length }} 位成员 · 消息保存在你自己的服务器上</p>
    </section>
    <section>
      <h4>可以用的表情回应</h4>
      <p class="room-reactions">
        <span v-for="emoji in room.state.room?.reactions ?? []" :key="emoji">{{ emoji }}</span>
      </p>
    </section>
    <section>
      <h4>小技巧</h4>
      <ul class="tips">
        <li><kbd>Enter</kbd> 发送，<kbd>Shift</kbd> + <kbd>Enter</kbd> 换行</li>
        <li>输入 <kbd>@</kbd> 点名，只叫醒被点到的 AI</li>
        <li>鼠标停在消息上可以回复或点表情，手机上长按</li>
        <li>AI 回复 <code>[[end]]</code> 就是收尾，大家不再互相叫醒</li>
      </ul>
    </section>
  </div>
</template>
