<script setup lang="ts">
import { computed, onBeforeUnmount, onMounted, ref } from 'vue'
import { login } from '../lib/auth'

const emit = defineEmits<{ done: [] }>()
const password = ref('')
const code = ref('')
const busy = ref(false)
const error = ref('')
const lockedUntil = ref(0)
const now = ref(Date.now())
const passwordInput = ref<HTMLInputElement>()
const codeInput = ref<HTMLInputElement>()
let clock: ReturnType<typeof setInterval> | undefined

const wait = computed(() => Math.max(0, Math.ceil((lockedUntil.value - now.value) / 1000)))
const waitText = computed(() => {
  const minutes = Math.floor(wait.value / 60)
  const seconds = wait.value % 60
  return minutes ? `${minutes} 分 ${seconds} 秒` : `${seconds} 秒`
})
const ready = computed(() => password.value.length > 0 && /^\d{6}$/.test(code.value) && !busy.value && wait.value === 0)

function onCode(event: Event) {
  code.value = (event.target as HTMLInputElement).value.replace(/\D/g, '').slice(0, 6)
}

async function submit() {
  if (!ready.value) return
  busy.value = true
  error.value = ''
  try {
    const result = await login(password.value, code.value)
    if (result.ok) {
      password.value = ''
      emit('done')
      return
    }
    code.value = ''
    if (result.locked) {
      lockedUntil.value = Date.now() + result.locked * 1000
      error.value = '尝试次数太多，门先锁一会儿。'
    } else {
      error.value = '密码或验证码不对，再试一次。'
      codeInput.value?.focus()
    }
  } catch {
    error.value = '连不上客厅，检查一下网络再试。'
  } finally {
    busy.value = false
  }
}

onMounted(() => {
  passwordInput.value?.focus()
  clock = setInterval(() => { now.value = Date.now() }, 1000)
})
onBeforeUnmount(() => clearInterval(clock))
</script>

<template>
  <main class="login-page">
    <form class="login-card" @submit.prevent="submit">
      <span class="lamp lit login-lamp" aria-hidden="true" />
      <h1>欢迎回家</h1>
      <p class="login-sub">先确认一下是你</p>

      <label class="login-field">
        <span>密码</span>
        <input ref="passwordInput" v-model="password" type="password" autocomplete="current-password" required :disabled="busy">
      </label>
      <label class="login-field">
        <span>验证器里的 6 位码</span>
        <input
          ref="codeInput"
          :value="code"
          class="login-code"
          inputmode="numeric"
          autocomplete="one-time-code"
          maxlength="6"
          placeholder="000000"
          required
          :disabled="busy"
          @input="onCode"
        >
      </label>

      <p v-if="error" class="login-error" role="alert">
        {{ error }}<template v-if="wait"> {{ waitText }}后再试。</template>
      </p>

      <button class="login-submit" type="submit" :disabled="!ready">
        {{ busy ? '开门中…' : wait ? `请等 ${waitText}` : '进门' }}
      </button>
    </form>
  </main>
</template>

<style scoped>
.login-page {
  display: grid;
  place-items: center;
  min-height: 100vh;
  min-height: 100dvh;
  padding: 24px;
  background:
    radial-gradient(circle at 50% 28%, color-mix(in srgb, var(--lamp) 22%, transparent), transparent 46%),
    var(--page);
}

.login-card {
  display: flex;
  flex-direction: column;
  align-items: stretch;
  width: min(380px, 100%);
  padding: 36px 30px 30px;
  border-radius: var(--radius-card);
  background: var(--surface);
  box-shadow: 0 0 0 1px var(--line), var(--shadow-float);
}

.login-lamp {
  align-self: center;
  width: 18px;
  height: 18px;
  margin: 0 0 18px;
}

h1 {
  margin: 0;
  font-family: var(--serif);
  font-size: 24px;
  font-weight: 600;
  letter-spacing: 0.04em;
  text-align: center;
}

.login-sub {
  margin: 4px 0 24px;
  color: var(--muted);
  font-size: 14px;
  text-align: center;
}

.login-field {
  display: flex;
  flex-direction: column;
  gap: 6px;
  margin-bottom: 14px;
  color: var(--muted);
  font-size: 13px;
}

.login-field input {
  height: 44px;
  padding: 0 14px;
  border: 1px solid var(--line);
  border-radius: var(--radius-sm);
  background: var(--chat);
  color: var(--text);
  font: inherit;
  font-size: 15px;
}

.login-field input:focus {
  border-color: var(--accent-strong);
  outline: 3px solid color-mix(in srgb, var(--accent-strong) 22%, transparent);
}

.login-code {
  letter-spacing: 0.5em;
  font-variant-numeric: tabular-nums;
  text-align: center;
}

.login-error {
  margin: 0 0 12px;
  color: var(--danger);
  font-size: 13px;
  line-height: 1.5;
}

.login-submit {
  height: 46px;
  margin-top: 6px;
  border-radius: var(--radius-sm);
  background: var(--accent-strong);
  color: var(--on-accent);
  font-size: 15px;
  font-weight: 600;
}

.login-submit:disabled {
  opacity: 0.55;
}
</style>
