import { defineConfig } from 'vite'
import vue from '@vitejs/plugin-vue'

// 构建产物由 CI 复制到 `liorium/avatar_interact/web/`，由 AvatarFrontend 直接托管。
// `base: './'` 让 index.html 里的资源引用是相对路径：页面可能挂在
// `/f/avatar/<conversation>/` 下，绝对路径会指到 gateway 根上。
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
    port: 5199,
    proxy: {
      '/f': {
        target: 'http://127.0.0.1:8080',
        ws: true,
      },
    },
  },
})
