import { ref } from 'vue'

// One shared, live answer to "does the user want less motion?" — components read it instead
// of each sampling matchMedia once at creation, so flipping the system setting applies at once.
const query = window.matchMedia('(prefers-reduced-motion: reduce)')
export const reducedMotion = ref(query.matches)
query.addEventListener('change', (event) => { reducedMotion.value = event.matches })
