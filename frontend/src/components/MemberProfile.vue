<script setup lang="ts">
import MemberAvatar from './MemberAvatar.vue'
import { computed, ref, watch } from 'vue'
import type { RoomStore } from '../stores/room'
import TraceView from './TraceView.vue'
import AvatarEditor from './AvatarEditor.vue'
import { RUN_STATUS, ago, duration, memberColor, money, presence, wakeHint, lifeLine } from '../lib/presentation'

const props = defineProps<{ room: RoomStore, id: string }>()
const member = computed(() => props.room.member(props.id))
const status = computed(() => presence(props.room.state, member.value))
const isMe = computed(() => props.id === props.room.state.me)
const isAgent = computed(() => member.value.kind === 'agent')
const stats = computed(() => props.room.state.agents[props.id])
const runs = computed(() => props.room.state.runs[props.id])
const running = computed(() => Boolean(props.room.state.activity[props.id]))
const resting = computed(() => status.value.tone === 'resting')
const opened = ref<number | null>(null)
watch(() => props.id, () => { opened.value = null })

// Fetch the run list when the panel opens and again whenever this agent finishes a run.
watch(() => [isAgent.value, props.room.state.loaded, stats.value] as const, ([agent, loaded]) => {
  if (agent && loaded) props.room.listRuns(props.id)
}, { immediate: true })
</script>

<template>
  <div class="profile" :style="{ '--member-color': memberColor(member) }">
    <div class="profile-card">
      <MemberAvatar class="avatar-lg" :member="member" />
      <div>
        <h3>{{ member.display_name }}<small v-if="isMe">（你）</small></h3>
        <p class="profile-id">@{{ member.id }}</p>
      </div>
    </div>
    <AvatarEditor v-if="room.state.authEnabled" :member="member" />
    <dl class="profile-facts">
      <div>
        <dt>身份</dt>
        <dd>{{ member.kind === 'agent' ? 'AI 伙伴' : '家人' }}</dd>
      </div>
      <div>
        <dt>现在</dt>
        <dd class="profile-status" :class="status.tone"><span class="status-dot" aria-hidden="true" />{{ isAgent && status.tone === 'idle' ? lifeLine(room.state, member) : status.label }}</dd>
      </div>
      <template v-if="isAgent && stats">
        <div>
          <dt>今天</dt>
          <dd>{{ stats.runs_today }} 次运行 · 计入轮次 {{ stats.turns_today }}</dd>
        </div>
        <div v-if="stats.cost_today_usd != null">
          <dt>今日花费</dt>
          <dd>{{ money(stats.cost_today_usd) }}</dd>
        </div>
        <div v-if="stats.last_run">
          <dt>上次</dt>
          <dd>{{ ago(stats.last_run.finished_at ?? stats.last_run.started_at) }} · {{ RUN_STATUS[stats.last_run.status] ?? stats.last_run.status }}</dd>
        </div>
      </template>
    </dl>

    <div v-if="isAgent && room.state.loaded" class="profile-actions">
      <button v-if="running" class="pill-button danger" @click="room.stopAgent(id)">让{{ member.display_name }}停下</button>
      <button v-else class="pill-button" @click="room.wakeAgent(id)">叫醒{{ member.display_name }}</button>
      <p class="muted-note">{{ running ? '正在说的话会作废，不算轮次' : resting ? wakeHint(room.state, member) + '；回完会接着睡' : '会看看最近的消息再决定说不说话，不算今日轮次' }}</p>
    </div>

    <section v-if="isAgent" class="runs">
      <h4>最近运行</h4>
      <p v-if="!runs" class="muted-note">加载中…</p>
      <p v-else-if="!runs.length" class="muted-note">还没有被叫醒过</p>
      <ol v-else>
        <li v-for="run in runs" :key="run.id" :class="`run-${run.status}`">
          <button class="run-toggle" :aria-expanded="opened === run.id" @click="opened = opened === run.id ? null : run.id">
            <span class="run-status">{{ RUN_STATUS[run.status] ?? run.status }}</span>
            <span class="run-meta">
              {{ ago(run.started_at) }} · {{ run.trigger === 'human' ? '有人叫' : run.trigger === 'self' ? '自己醒' : 'AI 叫' }}<template v-if="duration(run.started_at, run.finished_at)"> · {{ duration(run.started_at, run.finished_at) }}</template><template v-if="run.cost_usd"> · {{ money(run.cost_usd) }}</template>
            </span>
            <span v-if="run.error" class="run-reason" :title="run.error">{{ run.error }}</span>
          </button>
          <TraceView v-if="opened === run.id" :run-id="run.id" />
        </li>
      </ol>
    </section>
    <slot />
  </div>
</template>
