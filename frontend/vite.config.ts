import vue from '@vitejs/plugin-vue'
import { defineConfig } from 'vite'

export default defineConfig({
  plugins: [vue()],
  server: {
    proxy: {
      '/ws': {
        target: 'http://127.0.0.1:8790',
        ws: true,
        // Keep the browser Host so the backend's Origin/Host check stays meaningful.
        changeOrigin: false,
      },
      '/api': {
        target: 'http://127.0.0.1:8790',
      },
    },
  },
})
