<script setup lang="ts">
import { computed, ref, watch } from 'vue'
import type { Member } from '../lib/protocol'
import { initials } from '../lib/presentation'

const props = defineProps<{ member: Member }>()
// A picture that fails to load falls back to the initials instead of a broken icon.
const broken = ref(false)
watch(() => props.member.avatar, () => { broken.value = false })
const avatar = computed(() => {
  const value = props.member.avatar
  if (value?.type === 'image' && !broken.value) return value
  if (value?.type === 'emoji') return value
  return null
})
</script>

<template>
  <span
    class="avatar"
    :class="{ 'avatar-image': avatar?.type === 'image', 'avatar-emoji': avatar?.type === 'emoji' }"
    aria-hidden="true"
  >
    <img v-if="avatar?.type === 'image'" :src="avatar.url" alt="" draggable="false" @error="broken = true">
    <template v-else-if="avatar?.type === 'emoji'">{{ avatar.emoji }}</template>
    <template v-else>{{ initials(member.display_name) }}</template>
  </span>
</template>
