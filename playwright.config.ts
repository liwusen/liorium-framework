import { defineConfig } from '@playwright/test'

// 浏览器 E2E：只跑默认 live 页面，用注入的假 WebSocket + 路由拦截代替后端。
// 真实模型 / Cubism Core 不参与（它们不随包分发）；模型渲染由
// liorium-avatar-render 的 vitest 覆盖，这里验证页面装配、协议与降级。
export default defineConfig({
  testDir: './packages/liorium-avatar-interact/web/e2e',
  timeout: 30_000,
  expect: { timeout: 5_000 },
  fullyParallel: false,
  reporter: [['list']],
  use: {
    baseURL: 'http://127.0.0.1:4399',
    headless: true,
  },
  webServer: {
    command:
      'npm run preview -w liorium-avatar-web -- --port 4399 --strictPort --host 127.0.0.1',
    url: 'http://127.0.0.1:4399/',
    reuseExistingServer: true,
    timeout: 60_000,
  },
  projects: [
    {
      name: 'chromium',
      use: {
        browserName: 'chromium',
        // 本地网络拉不动 Playwright 的浏览器包时，用系统已装的 Chrome/Edge 跑：
        // `PW_CHANNEL=msedge npx playwright test`。CI 不设这个变量，走 chromium。
        ...(process.env.PW_CHANNEL ? { channel: process.env.PW_CHANNEL } : {}),
        launchOptions: {
          args: ['--autoplay-policy=no-user-gesture-required'],
        },
      },
    },
  ],
})
