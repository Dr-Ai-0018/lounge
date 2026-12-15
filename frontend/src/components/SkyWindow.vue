<script setup lang="ts">
import { computed, onBeforeUnmount, ref } from 'vue'
import { clockText, wallClock } from '../lib/clock'

// The one piece of decoration in the room: a small window whose sky follows the real clock.
defineProps<{ busy: boolean }>()

const now = ref(new Date())
const timer = window.setInterval(() => { now.value = new Date() }, 30_000)
onBeforeUnmount(() => window.clearInterval(timer))

const phase = computed(() => {
  const w = wallClock(now.value)
  const h = w.hour + w.minute / 60
  if (h >= 5 && h < 7) return { key: 'dawn', label: '清晨' }
  if (h >= 7 && h < 17) return { key: 'day', label: '白天' }
  if (h >= 17 && h < 19.5) return { key: 'dusk', label: '傍晚' }
  return { key: 'night', label: '夜里' }
})
const clock = computed(() => clockText(now.value))
</script>

<template>
  <div class="sky-window" :class="[phase.key, { busy }]" aria-hidden="true">
    <span class="sky-orb" />
    <span class="sky-frame" />
    <span class="sky-label">{{ phase.label }} {{ clock }}</span>
  </div>
</template>

<style scoped>
.sky-window {
  position: relative;
  height: 64px;
  margin: 14px 14px 4px;
  overflow: hidden;
  border: 1px solid var(--line);
  border-radius: var(--radius-card);
  transition: box-shadow 0.6s var(--ease);
}

.dawn { background: linear-gradient(#56648f, #c99479 72%, #ecc39a); }
.day { background: linear-gradient(#86aed6, #c9dcec); }
.dusk { background: linear-gradient(#383d6a, #a8636a 66%, #e19d66); }
.night { background: linear-gradient(#0e1326, #222c52 78%, #352f48); }

.sky-orb {
  position: absolute;
  top: 12px;
  right: 22px;
  width: 14px;
  height: 14px;
  border-radius: 50%;
  background: #f4e7c6;
  box-shadow: 0 0 16px 2px #f4e7c699;
}

.day .sky-orb { top: 10px; right: 46px; background: #fff6dc; box-shadow: 0 0 22px 6px #fff6dcaa; }
.dawn .sky-orb, .dusk .sky-orb { top: 38px; background: #ffd9a0; box-shadow: 0 0 22px 6px #ffd9a088; }

/* Window bars in the wall colour, so the sky reads as "outside". */
.sky-frame {
  position: absolute;
  inset: 0;
  background:
    linear-gradient(90deg, transparent calc(50% - 1px), var(--surface) 0 calc(50% + 1px), transparent 0),
    linear-gradient(transparent calc(50% - 1px), var(--surface) 0 calc(50% + 1px), transparent 0);
  opacity: 0.85;
}

.sky-label {
  position: absolute;
  left: 10px;
  bottom: 5px;
  color: #f5f1ea;
  font: 12px/1 var(--serif);
  letter-spacing: 0.04em;
  text-shadow: 0 1px 2px #0006;
}

/* Someone is thinking or talking: the lamp inside lights the glass a little. */
.busy {
  box-shadow: inset 0 -18px 26px -16px var(--lamp);
}
</style>
