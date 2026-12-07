<script setup lang="ts">
import { ref } from 'vue'
import { useOverlay } from '../lib/overlay'

const props = defineProps<{ title: string, open: boolean }>()
const emit = defineEmits<{ close: [] }>()
const el = ref<HTMLElement>()

useOverlay(() => props.open, el, () => emit('close'))
</script>

<template>
  <div class="panel-scrim" :class="{ open }" aria-hidden="true" @click="emit('close')" />
  <Transition name="panel">
    <aside v-if="open" ref="el" class="side-panel" :aria-label="title" tabindex="-1">
      <header class="side-panel-head">
        <h2>{{ title }}</h2>
        <button class="icon-button" aria-label="关闭面板" @click="emit('close')">✕</button>
      </header>
      <div class="side-panel-body">
        <slot />
      </div>
    </aside>
  </Transition>
</template>
