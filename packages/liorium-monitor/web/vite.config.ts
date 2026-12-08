import { defineConfig } from 'vite'
import vue from '@vitejs/plugin-vue'

export default defineConfig({
  base: './',
  plugins: [vue()],
  build: {
    outDir: 'dist',
    emptyOutDir: true,
    target: 'es2022',
    sourcemap: false,
  },
  server: {
    port: 5200,
    proxy: {
      '/f': {
        target: 'http://127.0.0.1:8080',
        ws: true,
      },
    },
  },
})
