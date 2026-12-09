<script setup lang="ts">
import MemberAvatar from './MemberAvatar.vue'
import { computed, ref } from 'vue'
import type { RoomStore } from '../stores/room'
import type { Member } from '../lib/protocol'
import type { Attention } from '../lib/attention'
import { lifeLine, memberColor, money, presence, wakeHint } from '../lib/presentation'
import { useOverlay } from '../lib/overlay'
import SkyWindow from './SkyWindow.vue'

const props = defineProps<{ room: RoomStore, attention: Attention, open: boolean, selected: string | null }>()
const emit = defineEmits<{ select: [id: string], close: [] }>()
const el = ref<HTMLElement>()

const agents = computed(() => props.room.state.members.filter((member) => member.kind === 'agent'))
const humans = computed(() => props.room.state.members.filter((member) => member.kind === 'human' && member.id !== props.room.state.me))
const me = computed(() => props.room.state.members.find((member) => member.id === props.room.state.me))
const busy = computed(() => agents.value.some((member) => props.room.state.activity[member.id]))

function status(member: Member) {
  return presence(props.room.state, member)
}

const quiet = computed(() => props.room.state.room?.quiet === true)
const budget = computed(() => {
  const limits = props.room.state.limits
  if (!limits) return null
  const left = Math.max(0, limits.turns_per_day - limits.turns_used_today)
  const ratio = limits.turns_per_day ? Math.min(1, limits.turns_used_today / limits.turns_per_day) : 1
  return { ...limits, left, ratio }
})

function detail(member: Member): string {
  return status(member).tone === 'idle' ? lifeLine(props.room.state, member) : status(member).label
}

function today(member: Member): string | undefined {
  const stats = props.room.state.agents[member.id]
  if (!stats) return undefined
  const parts = [`今天被叫醒 ${stats.runs_today} 次`]
  if (stats.cost_today_usd) parts.push(money(stats.cost_today_usd))
  return parts.join(' · ')
}

function running(member: Member): boolean {
  return Boolean(props.room.state.activity[member.id])
}

const notifyHint = computed(() => {
  if (props.attention.denied.value) return '浏览器拦住了通知，要在网站设置里允许'
  return props.attention.enabled.value ? '桌面通知已开：页面在后台时有新消息会提醒。点一下关闭' : '桌面通知：页面在后台时有新消息提醒你'
})

useOverlay(() => props.open, el, () => emit('close'))
</script>

<template>
  <div class="sidebar-scrim" :class="{ open }" aria-hidden="true" @click="emit('close')" />
  <nav ref="el" class="sidebar" :class="{ open }" aria-label="客厅成员" tabindex="-1">
    <div class="side-brand">
      <div class="side-brand-text">
        <strong>{{ room.roomName.value }}</strong>
        <small>{{ room.state.members.length }} 位成员</small>
      </div>
      <button class="icon-button side-close" aria-label="收起成员栏" @click="emit('close')">
        <svg viewBox="0 0 20 20" width="18" height="18" aria-hidden="true"><path d="M5 5l10 10M15 5L5 15" stroke="currentColor" stroke-width="1.6" stroke-linecap="round" /></svg>
      </button>
    </div>

    <SkyWindow :busy="busy" />

    <div class="side-scroll">
      <section class="side-section">
        <h2>家里的人</h2>
        <ul>
          <li v-for="member in [...agents, ...humans]" :key="member.id" class="member-item">
            <button
              class="member-row"
              :class="{ active: selected === member.id, [status(member).tone]: true }"
              :aria-current="selected === member.id ? 'true' : undefined"
              :style="{ '--member-color': memberColor(member) }"
              :title="member.kind === 'agent' ? today(member) : undefined"
              @click="emit('select', member.id)"
            >
              <span class="avatar-wrap">
                <MemberAvatar :member="member" />
                <span v-if="member.kind === 'human'" class="status-dot" aria-hidden="true" />
              </span>
              <span class="member-row-text">
                <strong>{{ member.display_name }}</strong>
                <small>{{ member.kind === 'agent' ? detail(member) : status(member).label }}</small>
              </span>
            </button>
            <template v-if="member.kind === 'agent' && room.state.loaded">
              <button v-if="running(member)" class="row-action stop" :aria-label="`让${member.display_name}停下`" :title="`让${member.display_name}停下`" @click="room.stopAgent(member.id)">
                <svg viewBox="0 0 20 20" width="16" height="16" aria-hidden="true"><rect x="5.5" y="5.5" width="9" height="9" rx="2" fill="currentColor" /></svg>
              </button>
              <button v-else class="row-action" :aria-label="wakeHint(room.state, member)" :title="wakeHint(room.state, member)" @click="room.wakeAgent(member.id)">
                <svg viewBox="0 0 20 20" width="16" height="16" aria-hidden="true"><path d="M10 3.5a4.5 4.5 0 0 0-4.5 4.5v2.6L4 13.2h12l-1.5-2.6V8A4.5 4.5 0 0 0 10 3.5Z" fill="none" stroke="currentColor" stroke-width="1.6" stroke-linejoin="round" /><path d="M8.2 15.6a1.9 1.9 0 0 0 3.6 0" fill="none" stroke="currentColor" stroke-width="1.6" stroke-linecap="round" /></svg>
              </button>
            </template>
          </li>
        </ul>
      </section>
    </div>

    <div v-if="budget" class="budget" :class="{ low: budget.left <= Math.max(1, budget.turns_per_day * 0.15) }"
      :title="'AI 之间互相叫醒的次数，每天重置；你说话和手动叫醒不算'">
      <div class="budget-text">
        <span>今天 AI 互相接话</span>
        <span>还剩 <strong>{{ budget.left }}</strong> / {{ budget.turns_per_day }}</span>
      </div>
      <div class="budget-bar" role="progressbar" aria-label="今日已用轮次" :aria-valuenow="budget.turns_used_today" aria-valuemin="0" :aria-valuemax="budget.turns_per_day">
        <span :style="{ width: `${budget.ratio * 100}%` }" />
      </div>
    </div>

    <div class="side-foot">
      <button v-if="me" class="side-footer" :class="{ active: selected === me.id }" :style="{ '--member-color': memberColor(me) }" @click="emit('select', me.id)">
        <MemberAvatar :member="me" />
        <span class="member-row-text">
          <strong>{{ me.display_name }}</strong>
          <small>{{ room.state.connection === 'connected' ? '在客厅里' : '正在回来…' }}</small>
        </span>
      </button>
      <button v-if="attention.supported" class="icon-button notify-toggle" :class="{ on: attention.enabled.value }" role="switch" :aria-checked="attention.enabled.value"
        aria-label="桌面通知" :title="notifyHint" @click="attention.toggle()">
        <svg viewBox="0 0 20 20" width="18" height="18" aria-hidden="true"><path d="M4 5.5A1.5 1.5 0 0 1 5.5 4h9A1.5 1.5 0 0 1 16 5.5v6a1.5 1.5 0 0 1-1.5 1.5H9l-3.5 3v-3h0A1.5 1.5 0 0 1 4 11.5Z" fill="none" stroke="currentColor" stroke-width="1.6" stroke-linejoin="round" /><circle v-if="attention.enabled.value" cx="15.5" cy="4.5" r="2.5" fill="currentColor" /></svg>
      </button>
      <button v-if="room.state.room && room.state.loaded" class="icon-button quiet-toggle" :class="{ on: quiet }" role="switch" :aria-checked="quiet"
        aria-label="全屋静音" :title="quiet ? '全屋静音中：消息照存，不叫醒 AI。点一下恢复' : '全屋静音：开启后 AI 不会被叫醒'" @click="room.setQuiet(!quiet)">
        <svg viewBox="0 0 20 20" width="18" height="18" aria-hidden="true"><path d="M16 12.2A6.5 6.5 0 1 1 7.8 4a5.2 5.2 0 0 0 8.2 8.2Z" fill="none" stroke="currentColor" stroke-width="1.6" stroke-linejoin="round" /></svg>
      </button>
    </div>
  </nav>
</template>
