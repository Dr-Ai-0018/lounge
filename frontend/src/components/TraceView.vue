<script setup lang="ts">
import { onMounted, ref } from 'vue'
import { money } from '../lib/presentation'

// One wake, step by step: what the agent was shown, what its CLI did, how long and how much.
const props = defineProps<{ runId: number }>()

interface TraceStep {
  name: string
  duration_ms: number | null
  status: string
  error: string | null
  prompt?: string
  prompt_bytes?: number
  prompt_truncated?: boolean
  cost_usd: number | null
  usage: Record<string, number> | null
  events: { offset_ms: number, data: Record<string, unknown> }[]
  events_omitted: number
}
interface Trace { duration_ms: number | null, truncated: boolean, steps: TraceStep[] }

const trace = ref<Trace | null>(null)
const problem = ref('')

const STEP_NAME: Record<string, string> = {
  generate: '想',
  recheck: '发前再看一眼',
  look: '翻看历史',
  deliver: '发出',
}
const STEP_STATUS: Record<string, string> = { running: '进行中', ok: '完成', timeout: '超时', error: '出错', interrupted: '被打断' }
const USAGE: [string, string][] = [
  ['input_tokens', '输入'], ['cache_read_input_tokens', '缓存读'], ['cache_write_input_tokens', '缓存写'], ['output_tokens', '输出'],
]

function seconds(ms: number | null): string {
  return ms == null ? '' : ms < 1000 ? `${ms} 毫秒` : `${(ms / 1000).toFixed(1)} 秒`
}

function usage(step: TraceStep): string {
  if (!step.usage) return ''
  return USAGE.filter(([key]) => step.usage![key] != null).map(([key, label]) => `${label} ${step.usage![key]!.toLocaleString()}`).join(' · ')
}

function eventLine(data: Record<string, unknown>): string {
  const type = String(data.type ?? data.event ?? 'event')
  const rest = JSON.stringify(data)
  return `${type}  ${rest.length > 240 ? `${rest.slice(0, 240)}…` : rest}`
}

onMounted(async () => {
  const response = await fetch(`/api/runs/${props.runId}/trace`, { credentials: 'same-origin' }).catch(() => null)
  if (!response) problem.value = '连不上服务器'
  else if (response.status === 404) problem.value = '这次运行没有留下记录（太早或已过保留期）'
  else if (response.status === 401) problem.value = '登录过期了，刷新一下再看'
  else if (response.status === 403) problem.value = '没开登录时不提供运行记录'
  else if (!response.ok) problem.value = `读取失败（${response.status}）`
  else trace.value = await response.json()
})
</script>

<template>
  <div class="trace">
    <p v-if="problem" class="muted-note">{{ problem }}</p>
    <p v-else-if="!trace" class="muted-note">翻记录中…</p>
    <template v-else>
      <p class="trace-total">
        共 {{ seconds(trace.duration_ms) || '进行中' }}<template v-if="trace.truncated"> · 记录太长，已截断</template>
      </p>
      <ol class="trace-steps">
        <li v-for="(step, index) in trace.steps" :key="index" :class="`step-${step.status}`">
          <div class="trace-head">
            <strong>{{ STEP_NAME[step.name] ?? step.name }}</strong>
            <span>{{ seconds(step.duration_ms) }}</span>
            <span v-if="step.status !== 'ok'" class="trace-status">{{ STEP_STATUS[step.status] ?? step.status }}</span>
            <span v-if="step.cost_usd" class="trace-cost">{{ money(step.cost_usd) }}</span>
          </div>
          <p v-if="usage(step)" class="trace-usage">{{ usage(step) }}</p>
          <p v-if="step.error" class="trace-error">{{ step.error }}</p>
          <details v-if="step.prompt != null">
            <summary>看到的提示词<template v-if="step.prompt_truncated">（已截断）</template></summary>
            <pre>{{ step.prompt }}</pre>
          </details>
          <details v-if="step.events.length || step.events_omitted">
            <summary>过程 {{ step.events.length }} 条<template v-if="step.events_omitted">，另有 {{ step.events_omitted }} 条没记下</template></summary>
            <pre>{{ step.events.map((event) => `+${event.offset_ms}ms  ${eventLine(event.data)}`).join('\n') }}</pre>
          </details>
        </li>
      </ol>
    </template>
  </div>
</template>

<style scoped>
.trace {
  margin-top: 8px;
  padding-top: 8px;
  border-top: 1px solid var(--line);
  font-size: 12.5px;
}

.trace-total {
  color: var(--muted);
}

.trace-steps {
  display: grid;
  gap: 10px;
  margin: 8px 0 0;
  padding: 0;
  list-style: none;
}

.trace-steps li {
  position: relative;
  padding-left: 14px;
}

/* A small status dot, not a coloured rail. */
.trace-steps li::before {
  content: "";
  position: absolute;
  top: 0.55em;
  left: 0;
  width: 6px;
  height: 6px;
  border-radius: 50%;
  background: var(--line);
}

.trace-steps li.step-error::before,
.trace-steps li.step-timeout::before {
  background: var(--danger);
}

.trace-steps li.step-running::before {
  background: var(--lamp);
}

.trace-head {
  display: flex;
  flex-wrap: wrap;
  gap: 8px;
  align-items: baseline;
  color: var(--muted);
}

.trace-head strong {
  color: var(--text);
  font-weight: 500;
}

.trace-status,
.trace-error {
  color: var(--danger);
}

.trace-cost {
  margin-left: auto;
}

.trace-usage {
  color: var(--muted);
  font-variant-numeric: tabular-nums;
}

.trace-error {
  overflow-wrap: anywhere;
}

details {
  margin-top: 4px;
}

summary {
  width: fit-content;
  color: var(--accent);
  cursor: pointer;
}

pre {
  max-height: 280px;
  margin: 6px 0 0;
  padding: 8px 10px;
  overflow: auto;
  border-radius: var(--radius-sm);
  background: var(--code);
  color: var(--text);
  font: 11.5px/1.55 ui-monospace, SFMono-Regular, Menlo, monospace;
  white-space: pre-wrap;
  overflow-wrap: anywhere;
}
</style>
