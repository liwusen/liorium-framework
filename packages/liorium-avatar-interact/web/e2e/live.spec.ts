/**
 * 默认 live 页面的浏览器 E2E（无模型、无真实后端）。
 *
 * 假 WebSocket + 路由拦截让页面走真实的 Vue 装配、协议与 chat-ui 组件：
 * 单气泡渲染、快捷栏走 `/api/quick`、附件上传后随 `user_message` 投递、
 * `/` 补全 → `command` 帧、样式数值与 Faust 对齐、位置持久化。
 *
 * Live2D 渲染不在这里验证：模型与 Cubism Core 不随包分发，渲染/拖动由
 * `liorium-avatar-render` 的 vitest 覆盖。
 */
import { mkdirSync } from 'node:fs'
import { expect, test, type Page } from '@playwright/test'

const MOCK_SOCKET = `
(() => {
  const instances = [];
  class MockSocket {
    constructor(url) {
      this.url = String(url);
      this.readyState = 0;
      this.onopen = null;
      this.onmessage = null;
      this.onclose = null;
      this.onerror = null;
      this.sent = [];
      instances.push(this);
      window.__sockets = instances;
      setTimeout(() => {
        this.readyState = 1;
        if (this.onopen) this.onopen({});
      }, 5);
    }
    send(data) {
      let frame;
      try { frame = JSON.parse(String(data)); } catch { frame = String(data); }
      this.sent.push(frame);
      window.__sent = this.sent;
    }
    close() {
      this.readyState = 3;
      if (this.onclose) this.onclose({});
    }
    __emit(frame) {
      if (this.onmessage) this.onmessage({ data: JSON.stringify(frame) });
    }
    __drop() {
      this.readyState = 3;
      if (this.onclose) this.onclose({});
    }
  }
  window.WebSocket = MockSocket;
  window.__emitToAll = (frame) => instances.forEach((socket) => socket.__emit(frame));
  window.__dropLatest = () => instances[instances.length - 1].__drop();
  window.__sentFrames = () => instances[instances.length - 1].sent;
})();
`

function buildSilentWav(): Buffer {
  const samples = 8
  const dataSize = samples * 2
  const buffer = Buffer.alloc(44 + dataSize)
  buffer.write('RIFF', 0)
  buffer.writeUInt32LE(36 + dataSize, 4)
  buffer.write('WAVE', 8)
  buffer.write('fmt ', 12)
  buffer.writeUInt32LE(16, 16)
  buffer.writeUInt16LE(1, 20)
  buffer.writeUInt16LE(1, 22)
  buffer.writeUInt32LE(16000, 24)
  buffer.writeUInt32LE(32000, 28)
  buffer.writeUInt16LE(2, 32)
  buffer.writeUInt16LE(16, 34)
  buffer.write('data', 36)
  buffer.writeUInt32LE(dataSize, 40)
  return buffer
}

const COMMANDS = [
  {
    name: '/skill:demo',
    usage: '/skill:demo',
    detail: '技能',
    insert_text: '/skill:demo ',
    kind: 'skill',
  },
  { name: '/help', usage: '/help', detail: '显示全部命令', insert_text: '/help ', kind: 'command' },
]

async function prepare(page: Page, models: string[] = []): Promise<{ quick: string[] }> {
  const quick: string[] = []
  await page.route('**/api/models', (route) =>
    route.fulfill({
      status: 200,
      contentType: 'application/json',
      body: JSON.stringify({ models, default: models[0] ?? '' }),
    }),
  )
  await page.route('**/api/usage', (route) =>
    route.fulfill({
      status: 200,
      contentType: 'application/json',
      body: JSON.stringify({
        model: 'fake',
        context_tokens: 12300,
        context_window: 128000,
        compact_threshold: 100000,
        context_ratio: 0.096,
        context_stale: false,
        context_reported: true,
        totals: {},
      }),
    }),
  )
  await page.route('**/api/commands**', (route) =>
    route.fulfill({
      status: 200,
      contentType: 'application/json',
      body: JSON.stringify({ items: COMMANDS }),
    }),
  )
  await page.route('**/api/quick/**', (route) => {
    quick.push(new URL(route.request().url()).pathname)
    return route.fulfill({
      status: 200,
      contentType: 'application/json',
      body: JSON.stringify({ ok: true }),
    })
  })
  await page.route('**/api/attachments', (route) =>
    route.fulfill({
      status: 200,
      contentType: 'application/json',
      body: JSON.stringify({
        items: [{ id: 'att-1', name: 'cat.png', kind: 'image', mime: 'image/png', size: 3 }],
      }),
    }),
  )
  await page.route('**/tts', (route) =>
    route.fulfill({
      status: 200,
      contentType: 'audio/wav',
      body: buildSilentWav(),
    }),
  )
  await page.route('**/asr', (route) =>
    route.fulfill({
      status: 200,
      contentType: 'application/json',
      body: JSON.stringify({ status: 'ok', text: '' }),
    }),
  )
  await page.addInitScript(MOCK_SOCKET)
  return { quick }
}

async function waitForSocket(page: Page): Promise<void> {
  await page.waitForFunction(() => window.__sockets?.[0]?.readyState === 1, undefined, {
    timeout: 10_000,
  })
}

async function emit(page: Page, frame: unknown): Promise<void> {
  await page.evaluate((payload) => {
    const emitAll = window.__emitToAll
    if (!emitAll) throw new Error('mock socket 未注入')
    emitAll(payload)
  }, frame)
}

async function sendState(page: Page, extra: Record<string, unknown> = {}): Promise<void> {
  await emit(page, {
    type: 'state',
    models: [],
    avatar: {
      conversation: 'alice',
      asr: false,
      vad: false,
      cubism_core_url: '',
      ptt_mode: false,
      ...extra,
    },
  })
}

declare global {
  interface Window {
    __sockets?: Array<{
      readyState: number
      sent: unknown[]
      __emit: (frame: unknown) => void
      __drop: () => void
    }>
    __emitToAll?: (frame: unknown) => void
    __dropLatest?: () => void
    __sentFrames?: () => unknown[]
    __xss?: unknown
  }
}

test('文字回合进入单结果气泡', async ({ page }) => {
  await prepare(page)
  await page.goto('/?token=e2e')
  await waitForSocket(page)
  await sendState(page)
  await expect(page.getByTestId('status-dock')).toContainText('已连接')

  await page.getByTestId('chat-input').fill('你好')
  await expect(page.getByTestId('send')).toBeEnabled()
  await page.getByTestId('send').click()
  await expect(page.getByTestId('result-bubble')).toHaveAttribute('data-source', 'user')
  await expect(page.getByTestId('bubble-body')).toContainText('用户：你好')

  await emit(page, { type: 'turn', event: { type: 'start', turn_id: 't1' } })
  await expect(page.getByTestId('status-dock')).toContainText('生成中')
  await emit(page, { type: 'turn', event: { type: 'delta', content: '在的，' } })
  await emit(page, { type: 'turn', event: { type: 'delta', content: '有什么可以帮你？' } })
  await emit(page, { type: 'turn', event: { type: 'done', turn_id: 't1' } })

  await expect(page.getByTestId('status-dock')).toContainText('就绪')
  await expect(page.getByTestId('result-bubble')).toHaveAttribute('data-source', 'ai')
  await expect(page.getByTestId('bubble-body')).toContainText('在的，有什么可以帮你？')
  await expect(page.getByTestId('bubble-body')).not.toContainText('用户：你好')

  const sent = await page.evaluate(() => window.__sentFrames?.() ?? [])
  expect(sent).toContainEqual(expect.objectContaining({ type: 'hello', version: 1 }))
  expect(sent).toContainEqual(expect.objectContaining({ type: 'user_message', text: '你好' }))
})

test('思考/工具/正文按事件顺序交叉显示', async ({ page }) => {
  await prepare(page)
  await page.goto('/?token=e2e')
  await waitForSocket(page)
  await sendState(page)

  await emit(page, { type: 'turn', event: { type: 'start', turn_id: 'o1' } })
  await emit(page, { type: 'turn', event: { type: 'reasoning_delta', content: '先看参数' } })
  await emit(page, {
    type: 'turn',
    event: { type: 'tool_start', call_id: 'c1', tool_name: 'read', args: { uri: 'a.md' } },
  })
  await emit(page, { type: 'turn', event: { type: 'tool_result', call_id: 'c1', output: '内容' } })
  await emit(page, { type: 'turn', event: { type: 'delta', content: '第一段答复' } })
  await emit(page, { type: 'turn', event: { type: 'reasoning_delta', content: '再检查' } })
  await emit(page, { type: 'turn', event: { type: 'delta', content: '第二段答复' } })
  await emit(page, { type: 'turn', event: { type: 'done', turn_id: 'o1' } })

  await expect(page.getByTestId('result-bubble')).toHaveClass(/is-visible/)
  const order = await page.evaluate(() =>
    Array.from(document.querySelectorAll('#asrText > div')).map((node) => {
      if (node.querySelector('[data-call-id]')) return 'tool'
      if (node.querySelector('.thinking-details')) return 'reasoning'
      return 'text'
    }),
  )
  expect(order).toEqual(['reasoning', 'tool', 'text', 'reasoning', 'text'])
  await expect(page.getByTestId('bubble-body')).toContainText('第一段答复')
  await expect(page.getByTestId('bubble-body')).toContainText('第二段答复')
})

test('气泡流式输出平滑骑近，用户上滚后不再抢滚动', async ({ page }) => {
  await prepare(page)
  await page.goto('/?token=e2e')
  await waitForSocket(page)
  await sendState(page)
  await emit(page, { type: 'turn', event: { type: 'start', turn_id: 's1' } })
  await emit(page, { type: 'turn', event: { type: 'delta', content: '开始。' } })
  await expect(page.getByTestId('result-bubble')).toHaveClass(/is-visible/)
  await page.waitForTimeout(300)

  await page.evaluate(() => {
    const target = window as unknown as { __scrollSamples?: Array<{ top: number; max: number }> }
    target.__scrollSamples = []
    const el = document.querySelector('#asrText') as HTMLElement | null
    if (!el) return
    const end = performance.now() + 1200
    const tick = (): void => {
      target.__scrollSamples?.push({
        top: el.scrollTop,
        max: Math.max(0, el.scrollHeight - el.clientHeight),
      })
      if (performance.now() < end) requestAnimationFrame(tick)
    }
    requestAnimationFrame(tick)
  })

  const longText = Array.from({ length: 80 }, (_, i) => `第 ${i + 1} 行：流式输出需要平滑跟随。`).join(
    '\n\n',
  )
  await emit(page, { type: 'turn', event: { type: 'delta', content: longText } })
  await page.waitForTimeout(1300)

  const samples = await page.evaluate(
    () =>
      (window as unknown as { __scrollSamples?: Array<{ top: number; max: number }> })
        .__scrollSamples ?? [],
  )
  const scrolled = samples.filter((sample) => sample.max > 0)
  expect(scrolled.length).toBeGreaterThan(10)
  // 必须有中间帧（不是瞬间跳到底），最后才贴底。
  expect(scrolled.some((sample) => sample.top > 0 && sample.top < sample.max - 1)).toBe(true)
  const last = scrolled[scrolled.length - 1]
  if (!last) throw new Error('没有滚动采样')
  expect(last.top).toBeGreaterThanOrEqual(last.max - 1)

  // 用户上滚：其后到达的增量不能把视口抢回底部。
  await page.waitForTimeout(200)
  await page.evaluate(() => {
    const el = document.querySelector('#asrText') as HTMLElement | null
    if (!el) return
    el.scrollTop = 0
    el.dispatchEvent(new Event('scroll'))
  })
  await page.waitForTimeout(200)
  await emit(page, { type: 'turn', event: { type: 'delta', content: '\n\n用户上滚后的新内容。' } })
  await page.waitForTimeout(500)
  expect(
    await page.evaluate(
      () => (document.querySelector('#asrText') as HTMLElement | null)?.scrollTop ?? -1,
    ),
  ).toBe(0)
})

test('Markdown 里的 XSS 被清理', async ({ page }) => {
  await prepare(page)
  await page.goto('/?token=e2e')
  await waitForSocket(page)
  await sendState(page)

  await emit(page, { type: 'turn', event: { type: 'start', turn_id: 'x1' } })
  await emit(page, {
    type: 'turn',
    event: {
      type: 'delta',
      content: '<img src=x onerror="window.__xss=1"><script>window.__xss=2</script>ok',
    },
  })
  await emit(page, { type: 'turn', event: { type: 'done', turn_id: 'x1' } })

  await expect(page.getByTestId('bubble-body')).toContainText('ok')
  expect(await page.evaluate(() => window.__xss)).toBeUndefined()
  const body = page.getByTestId('bubble-body')
  expect(await body.locator('img[onerror]').count()).toBe(0)
  expect(await body.locator('script').count()).toBe(0)
})

test('快捷栏三键各触发一次 /api/quick', async ({ page }) => {
  const { quick } = await prepare(page)
  await page.goto('/?token=e2e')
  await waitForSocket(page)
  await sendState(page)

  await page.getByTestId('quick-bar').getByText('语音识别').click()
  await page.getByTestId('quick-bar').getByText('停止').click()
  await page.getByTestId('quick-bar').getByText('随机动作').click()

  await expect.poll(() => quick.length).toBe(3)
  expect(quick.map((path) => path.split('/').pop())).toEqual([
    'asr.toggle',
    'stop',
    'motion.random',
  ])
})

test('附件上传后随 user_message 投递', async ({ page }) => {
  await prepare(page)
  await page.goto('/?token=e2e')
  await waitForSocket(page)
  await sendState(page)

  await page.getByTestId('file-input').setInputFiles({
    name: 'cat.png',
    mimeType: 'image/png',
    buffer: Buffer.from('png'),
  })
  await expect(page.getByTestId('attachment-chip')).toHaveCount(1)
  await expect(page.getByTestId('attachment-chip')).toContainText('cat.png')

  await page.getByTestId('chat-input').fill('看这张')
  await page.getByTestId('send').click()
  const sent = await page.evaluate(() => window.__sentFrames?.() ?? [])
  expect(sent).toContainEqual(
    expect.objectContaining({
      type: 'user_message',
      text: '看这张',
      attachment_ids: ['att-1'],
    }),
  )
  await expect(page.getByTestId('attachment-chip')).toHaveCount(0)
})

test('/ 补全 → Tab 采纳 → Enter 发送 command 帧', async ({ page }) => {
  await prepare(page)
  await page.goto('/?token=e2e')
  await waitForSocket(page)
  await sendState(page)

  const input = page.getByTestId('chat-input')
  await input.click()
  await input.pressSequentially('/sk')
  await expect(page.locator('.autocomplete-dropdown')).toBeVisible()
  await input.press('Tab')
  await expect(input).toHaveValue('/skill:demo ')
  await input.press('Enter')

  const sent = await page.evaluate(() => window.__sentFrames?.() ?? [])
  expect(sent).toContainEqual(
    expect.objectContaining({ type: 'command', name: '/skill:demo' }),
  )
})

test('command_result 显示在气泡里', async ({ page }) => {
  await prepare(page)
  await page.goto('/?token=e2e')
  await waitForSocket(page)
  await sendState(page)

  await emit(page, { type: 'command_result', id: 'c1', ok: true, detail: '对话已清空' })
  await expect(page.getByTestId('result-bubble')).toHaveAttribute('data-source', 'ai')
  await expect(page.getByTestId('bubble-body')).toContainText('对话已清空')
})

test('× 隐藏气泡后仅在下一轮内容重现', async ({ page }) => {
  await prepare(page)
  await page.goto('/?token=e2e')
  await waitForSocket(page)
  await sendState(page)

  await emit(page, { type: 'turn', event: { type: 'start', turn_id: 'a1' } })
  await emit(page, { type: 'turn', event: { type: 'delta', content: '第一段' } })
  await expect(page.getByTestId('result-bubble')).toHaveClass(/is-visible/)
  await page.getByTestId('hide-bubble').click()
  await expect(page.getByTestId('result-bubble')).not.toHaveClass(/is-visible/)

  await emit(page, { type: 'turn', event: { type: 'done', turn_id: 'a1' } })
  await expect(page.getByTestId('result-bubble')).not.toHaveClass(/is-visible/)

  await emit(page, { type: 'turn', event: { type: 'start', turn_id: 'a2' } })
  await expect(page.getByTestId('result-bubble')).not.toHaveClass(/is-visible/)
  await emit(page, { type: 'turn', event: { type: 'delta', content: '第二轮' } })
  await expect(page.getByTestId('result-bubble')).toHaveClass(/is-visible/)
  await expect(page.getByTestId('bubble-body')).toContainText('第二轮')
})

test('样式与 Faust 数值一致', async ({ page }) => {
  await prepare(page)
  await page.goto('/?token=e2e')
  await waitForSocket(page)
  await sendState(page)
  await emit(page, { type: 'turn', event: { type: 'start', turn_id: 's1' } })
  await emit(page, { type: 'turn', event: { type: 'delta', content: '样式检查' } })

  const styles = await page.evaluate(() => {
    const pick = (selector: string, props: string[]) => {
      const el = document.querySelector(selector)
      if (!el) return null
      const computed = getComputedStyle(el)
      const out: Record<string, string> = {}
      for (const prop of props) out[prop] = computed.getPropertyValue(prop)
      return out
    }
    return {
      bar: pick('#textChatBar', ['border-radius', 'max-width', 'background-color']),
      meter: pick('#contextMeter', ['height', 'font-size', 'border-radius']),
      bubble: pick('#asrBubble', ['width', 'border-radius', 'background-image']),
      key: pick('#modelQuickController button', ['min-height', 'font-size']),
      label: pick('#modelQuickController .qc-label', ['font-size']),
      body: getComputedStyle(document.body).backgroundImage,
      sendIcon: (() => {
        const svg = document.querySelector('#textChatSendBtn svg')
        return {
          viewBox: svg?.getAttribute('viewBox'),
          path: svg?.querySelector('path')?.getAttribute('d'),
          cls: svg?.getAttribute('class'),
        }
      })(),
      sendTitle: document.querySelector('#textChatSendBtn')?.getAttribute('title'),
      statusIcons: document.querySelectorAll('#statusDock .status-icon').length,
      statusVad: document.querySelector('#statusDock .status-vad-label')?.textContent,
      quickTransform: document.querySelector('#modelQuickController')?.getAttribute('style'),
    }
  })

  expect(styles.bar?.['border-radius']).toBe('20px')
  expect(styles.bar?.['max-width']).toBe('620px')
  expect(styles.bar?.['background-color']).toBe('rgba(255, 255, 255, 0.94)')
  expect(styles.meter?.height).toBe('26px')
  expect(styles.meter?.['font-size']).toBe('11px')
  expect(styles.bubble?.width).toBe('350px')
  expect(styles.bubble?.['border-radius']).toBe('16px')
  expect(styles.bubble?.['background-image']).toContain('rgba(255, 255, 255, 0.96)')
  expect(Number.parseFloat(styles.key?.['min-height'] ?? '0')).toBeGreaterThanOrEqual(42)
  expect(styles.key?.['font-size']).toBe('11px')
  expect(styles.label?.['font-size']).toBe('11px')
  expect(styles.body).not.toBe('none')
  expect(styles.sendIcon).toEqual({
    viewBox: '0 0 20 20',
    path: 'M10 15.6V4.4M4.8 9.6 10 4.4l5.2 5.2',
    cls: 'composer-icon',
  })
  expect(styles.sendTitle).toBe('发送')
  expect(styles.statusIcons).toBe(4)
  expect(styles.statusVad).toBe('关闭')
  expect(styles.quickTransform).toContain('translate(calc(-50% + 0px), -50%)')
})

test('气泡与快捷栏可拖动并写入会话存储', async ({ page }) => {
  await prepare(page)
  await page.goto('/?token=e2e')
  await waitForSocket(page)
  await sendState(page)
  await emit(page, { type: 'turn', event: { type: 'start', turn_id: 'd1' } })
  await emit(page, { type: 'turn', event: { type: 'delta', content: '拖我' } })

  const quick = page.getByTestId('quick-bar')
  const box = await quick.boundingBox()
  if (!box) throw new Error('快捷栏不可见')
  await page.mouse.move(box.x + 6, box.y + 6)
  await page.mouse.down()
  await page.mouse.move(box.x + 66, box.y + 46, { steps: 4 })
  await page.mouse.up()
  const quickSaved = await page.evaluate(() =>
    localStorage.getItem('liorium.avatar.alice.quickbar'),
  )
  expect(quickSaved).toBeTruthy()

  const bubble = page.getByTestId('result-bubble')
  const bubbleBox = await bubble.boundingBox()
  if (!bubbleBox) throw new Error('气泡不可见')
  await page.mouse.move(bubbleBox.x + 8, bubbleBox.y + 8)
  await page.mouse.down()
  await page.mouse.move(bubbleBox.x + 60, bubbleBox.y + 48, { steps: 4 })
  await page.mouse.up()
  const bubbleSaved = await page.evaluate(() =>
    localStorage.getItem('liorium.avatar.alice.bubble'),
  )
  expect(bubbleSaved).toBeTruthy()
})

test('Ctrl+滚轮缩放写入 stage.scale', async ({ page }) => {
  await prepare(page)
  await page.goto('/?token=e2e')
  await waitForSocket(page)
  await sendState(page)

  const stage = page.getByTestId('stage')
  const box = await stage.boundingBox()
  if (!box) throw new Error('舞台不可见')
  await page.mouse.move(box.x + box.width / 2, box.y + box.height / 2)
  await page.keyboard.down('Control')
  await page.mouse.wheel(0, -120)
  await page.keyboard.up('Control')
  await expect
    .poll(async () =>
      page.evaluate(() => localStorage.getItem('liorium.avatar.alice.stage.scale')),
    )
    .toBeTruthy()
})

test('PTT 模式显示按住说话键', async ({ page }) => {
  await prepare(page)
  await page.goto('/?token=e2e')
  await waitForSocket(page)
  await sendState(page, { ptt_mode: true })
  await expect(page.getByTestId('quick-bar').getByText('按住说话')).toBeVisible()
})

test('WS 断开后自动重连并回到已连接', async ({ page }) => {
  await prepare(page)
  await page.goto('/?token=e2e')
  await waitForSocket(page)
  await expect(page.getByTestId('status-dock')).toContainText('已连接')

  await page.evaluate(() => window.__dropLatest?.())
  await expect(page.getByTestId('status-dock')).toContainText('重连中...')

  await page.waitForFunction(() => (window.__sockets?.length ?? 0) >= 2, undefined, {
    timeout: 10_000,
  })
  await page.waitForFunction(
    () => window.__sockets?.[window.__sockets.length - 1]?.readyState === 1,
    undefined,
    { timeout: 10_000 },
  )
  await expect(page.getByTestId('status-dock')).toContainText('已连接')
})

test('截图归档（气泡三态 / composer）', async ({ page }) => {
  await prepare(page, ['2D/yumi.model3.json'])
  await page.goto('/?token=e2e')
  await waitForSocket(page)
  await sendState(page)
  mkdirSync('test-results/parity', { recursive: true })

  await emit(page, { type: 'turn', event: { type: 'start', turn_id: 'p1' } })
  await emit(page, { type: 'turn', event: { type: 'delta', content: '**你好**，这是 AI 气泡。' } })
  await emit(page, { type: 'turn', event: { type: 'reasoning_delta', content: '先想一下' } })
  await emit(page, {
    type: 'turn',
    event: { type: 'tool_start', call_id: 'c1', tool_name: 'read', args: { uri: 'a.md' } },
  })
  await page.waitForTimeout(150)
  await page.screenshot({ path: 'test-results/parity/bubble-ai.png' })

  await emit(page, { type: 'turn', event: { type: 'error', error: '模型超时' } })
  await expect(page.getByTestId('status-dock')).toContainText('错误')
  await page.waitForTimeout(100)
  await page.screenshot({ path: 'test-results/parity/bubble-error.png' })

  await page.getByTestId('chat-input').fill('用户气泡')
  await page.getByTestId('send').click()
  await page.waitForTimeout(100)
  await page.screenshot({ path: 'test-results/parity/bubble-user.png' })
  await page.screenshot({ path: 'test-results/parity/composer.png', fullPage: false })
})
