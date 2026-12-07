import { nextTick, onBeforeUnmount, watch } from 'vue'
import type { Ref } from 'vue'

/**
 * Focus handling for a drawer or panel: focus it when it opens, close it on Escape and hand
 * focus back to whatever had it before (usually the button that opened it).
 */
export function useOverlay(open: () => boolean, el: Ref<HTMLElement | undefined>, close: () => void) {
  let returnTo: HTMLElement | null = null

  function onKey(event: KeyboardEvent) {
    if (event.key !== 'Escape' || event.defaultPrevented) return
    event.preventDefault()
    close()
  }

  watch(open, async (value) => {
    if (value) {
      returnTo = document.activeElement as HTMLElement | null
      document.addEventListener('keydown', onKey)
      await nextTick()
      el.value?.focus()
      return
    }
    document.removeEventListener('keydown', onKey)
    if (returnTo?.isConnected && el.value?.contains(document.activeElement)) returnTo.focus()
    else if (returnTo?.isConnected && document.activeElement === document.body) returnTo.focus()
    returnTo = null
  })

  onBeforeUnmount(() => document.removeEventListener('keydown', onKey))
}
