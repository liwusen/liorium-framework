<script setup lang="ts">
/**
 * 默认 live 页面：Faust 同款三件套 + 状态栏 + 单结果气泡。
 *
 * - 舞台：`liorium-avatar-render`（Live2D、口型、交互分级、模型拖动/缩放）；
 * - 语音：`liorium-speech-web`（麦克风 / VAD / ASR / 分块 TTS / 打断 / PTT）；
 * - 消息：`liorium-msg-render` 的条目内核 + `liorium-chat-ui` 的外壳。
 *
 * 网络只有一条 WS（协议 v1）与四个 REST（quick / commands / usage / attachments）。
 * 所有 `avatar.command` 都由本页面执行并回执（舞台不再自己订阅 transport），
 * 这样快捷栏按键、斜杠命令与外部 REST 三条路径共用同一份执行逻辑。
 */
import {
  computed,
  onBeforeUnmount,
  onMounted,
  ref,
  shallowRef,
  watch,
} from 'vue'
import {
  clampToViewport,
  createSessionStore,
  type AttachmentChip,
  type AutocompleteItem,
  type ChatSource,
  type Point,
  type QuickItem,
  type UsageInfo,
} from 'liorium-chat-ui'
import { Composer, QuickBar, ResultBubble, StatusDock } from 'liorium-chat-ui'
import type { MermaidRenderer, MessageEntry } from 'liorium-msg-render'
import {
  createAvatarStage,
  WebSocketTransport,
  type AvatarCapabilities,
  type AvatarStageController,
} from 'liorium-avatar-render'
import {
  createSpeechController,
  type SpeechController,
  type SpeechState,
} from 'liorium-speech-web'
import { addSystemEntry, addUserEntry, applyTurnEvent, type TurnCursor } from './entries'
import { asServerFrame, newMessageId } from './protocol'
import { resolveRuntime } from './runtime'

type ConnectionState = 'connecting' | 'online' | 'reconnecting' | 'offline'
type AsrStatus = 'off' | 'listening' | 'recording' | 'recognizing' | 'ignored'

const MAX_PTT_MS = 120_000
const QUERY_DEBOUNCE_MS = 200
const STAGE_FALLBACK_MS = 3000

const runtime = resolveRuntime(location.href)

function conversationFromLocation(): string {
  const segments = location.pathname.split('/').filter(Boolean)
  const index = segments.lastIndexOf('avatar')
  if (index >= 0 && segments[index + 1]) return segments[index + 1] as string
  return segments[segments.length - 1] ?? 'default'
}

const conversation = ref(conversationFromLocation())
let store = createSessionStore(conversation.value)

const stageEl = ref<HTMLElement | null>(null)
const entries = shallowRef<MessageEntry[]>([])
const status = ref<ConnectionState>('connecting')
const speechState = ref<SpeechState>('idle')
const asrStatus = ref<AsrStatus>('off')
const models = ref<string[]>([])
const selectedModel = ref<string>('')
const modelsLoaded = ref(false)
const usage = ref<UsageInfo | null>(null)
const commands = ref<AutocompleteItem[]>([])
const attachments = ref<AttachmentChip[]>([])
const sending = ref(false)
const chatOutcome = ref<'ready' | 'error' | 'interrupted' | null>(null)
const tone = ref<'normal' | 'busy' | 'error'>('normal')
const hint = ref('Enter 发送 · Shift+Enter 换行')
const bubbleSource = ref<ChatSource>('ai')
const bubbleVisible = ref(false)
const bubblePosition = ref<Point>({ x: 0, y: 0 })
const quickPosition = ref<Point>({ x: -9999, y: -9999 })
const composerPosition = ref<Point | null>(null)
const layoutScale = ref(1)
const bubbleOffset = ref<Point>({ x: 0, y: 0 })
const quickOffset = ref<Point>({ x: 0, y: 0 })
const quickVisible = ref(true)
const modelHover = ref(false)
const quickHover = ref(false)
const pttMode = ref(false)
const pttHeld = ref(false)
const background = ref('')
const vadLevel = ref<number | null>(null)
const vadState = ref<'connecting' | 'ready' | 'unavailable' | 'off'>('off')
const capabilities = ref<AvatarCapabilities | null>(null)
const maxFiles = ref(10)
const maxBytes = ref(25 * 1024 * 1024)
const fileInput = ref<HTMLInputElement | null>(null)
const composerRef = ref<InstanceType<typeof Composer> | null>(null)

const cursor: TurnCursor = { turnId: null }
let transport: WebSocketTransport | null = null
let stage: AvatarStageController | null = null
let speech: SpeechController | null = null
let stageFallbackTimer: ReturnType<typeof setTimeout> | null = null
let queryTimer: ReturnType<typeof setTimeout> | null = null
let clearHintTimer: ReturnType<typeof setTimeout> | null = null
let pttFailsafe: ReturnType<typeof setTimeout> | null = null
let pttIgnoreTimer: ReturnType<typeof setTimeout> | null = null
let wheelAttached = false
let asrStarted = false
let composerObserver: ResizeObserver | null = null

const asrEnabled = ref(true)
const pttIgnored = ref(false)

const chatStatus = computed(() => {
  if (status.value !== 'online') return status.value
  if (sending.value) return 'streaming'
  return chatOutcome.value ?? 'online'
})

const asrLabel = computed<AsrStatus>(() => {
  if (pttHeld.value) return 'recording'
  if (pttIgnored.value) return 'ignored'
  if (!asrEnabled.value) return 'off'
  if (asrStatus.value === 'recognizing') return 'recognizing'
  if (asrStatus.value === 'recording') return 'recording'
  if (
    asrStatus.value === 'listening' ||
    speechState.value === 'listening' ||
    speechState.value === 'thinking'
  ) {
    return 'listening'
  }
  return 'off'
})

const ttsLabel = computed(() => {
  if (speechState.value === 'speaking') return 'speaking'
  if (speechState.value === 'thinking') return 'synthesizing'
  if (tone.value === 'error' && hint.value.includes('TTS')) return 'error'
  return 'idle'
})

const asrRunning = computed(
  () =>
    asrEnabled.value &&
    (asrStatus.value === 'listening' ||
      asrStatus.value === 'recording' ||
      speechState.value === 'listening'),
)

const quickItems = computed<QuickItem[]>(() => {
  const items: QuickItem[] = [
    {
      name: 'asr.toggle',
      label: asrRunning.value ? '停止识别' : '语音识别',
      icon: 'mic',
      active: asrRunning.value,
      title: asrRunning.value ? '停止语音识别' : '启动语音识别',
    },
    { name: 'stop', label: '停止', icon: 'stop', title: '停止播放并打断当前回合' },
    { name: 'motion.random', label: '随机动作', icon: 'spark', title: '随机播放动作' },
    { name: 'model.set', label: '模型', icon: 'model', title: '切换 Live2D 模型' },
  ]
  if (pttMode.value) {
    items.push({
      name: 'ptt.down',
      label: '按住说话',
      icon: 'ptt',
      holdable: true,
      title: '按住说话，松开提交',
    })
  }
  return items
})

const uploading = computed(() =>
  attachments.value.some((chip) => chip.status === 'uploading'),
)

// ── 提示 / 错误 ──────────────────────────────────────────���─────────

function setError(message: string, hintText = '网络错误'): void {
  tone.value = 'error'
  hint.value = hintText
  if (clearHintTimer !== null) clearTimeout(clearHintTimer)
  clearHintTimer = setTimeout(() => {
    clearHintTimer = null
    clearHint()
  }, 4000)
  console.warn('[avatar]', message)
}

function clearHint(): void {
  tone.value = 'normal'
  hint.value = 'Enter 发送 · Shift+Enter 换行'
  if (clearHintTimer !== null) {
    clearTimeout(clearHintTimer)
    clearHintTimer = null
  }
}

// ── 状态帧 ──────────────────────────────────────────────

function applyBackground(): void {
  document.body.style.background = background.value || ''
  document.body.classList.toggle('liorium-live', true)
}

// ── 舞台 ────────────────────────────────────────────────

async function ensureStage(cubismCoreUrl: string): Promise<void> {
  if (stage || !stageEl.value) return
  const created = createAvatarStage({
    ...(cubismCoreUrl ? { cubismCoreUrl } : {}),
    logger: console,
  })
  stage = created
  created.on('error', (error) => setError(error.message))
  created.on('capabilities', (caps) => {
    capabilities.value = caps
    transport?.send({ type: 'avatar.capabilities', capabilities: caps })
  })
  created.on('interaction', (interaction) => {
    transport?.send({ type: 'avatar.interaction', interaction })
  })
  await created.mount(stageEl.value)
  const restoredScale = store.readNumber('stage.scale')
  if (restoredScale !== null) created.setModelScale(restoredScale)
  created.enableModelDrag({
    persistKey: store.key('stage.pos'),
    onDragStart: () => {
      modelDragging = true
      updateQuickVisibility()
    },
    onDragMove: () => layoutFloating(),
    onDragEnd: () => {
      modelDragging = false
      layoutFloating()
    },
  })
  attachWheel()
  await loadModels()
  loadFloatingOffsets()
  await switchModel(selectedModel.value)
  layoutFloating()
}

function attachWheel(): void {
  const el = stageEl.value
  if (!el || wheelAttached) return
  wheelAttached = true
  el.addEventListener('wheel', onWheel, { passive: false })
}

function onWheel(event: WheelEvent): void {
  if (!event.ctrlKey || !stage) return
  event.preventDefault()
  const current = stage.getModelScale()
  const next = Math.min(2, Math.max(0.1, current + (event.deltaY < 0 ? 0.05 : -0.05)))
  stage.setModelScale(next)
  store.writeNumber('stage.scale', next)
  scheduleLayout()
}

function modelBounds(): { x: number; y: number; width: number; height: number } | null {
  return stage?.getModelBounds() ?? null
}

function viewport(): { width: number; height: number } {
  return { width: window.innerWidth, height: window.innerHeight }
}

function measureSize(
  id: string,
  fallback: { width: number; height: number },
): { width: number; height: number } {
  const el = document.getElementById(id)
  return {
    width: el?.offsetWidth || fallback.width,
    height: el?.offsetHeight || fallback.height,
  }
}

/** 中心点版本的视口夹取（Composer 用 translate(-50%,-50%)）。 */
function clampCenter(point: Point, size: { width: number; height: number }): Point {
  const margin = 12
  const halfW = size.width / 2
  const halfH = size.height / 2
  return {
    x: Math.min(
      Math.max(point.x, halfW + margin),
      Math.max(halfW + margin, window.innerWidth - halfW - margin),
    ),
    y: Math.min(
      Math.max(point.y, halfH + margin),
      Math.max(halfH + margin, window.innerHeight - halfH - margin),
    ),
  }
}

function modelScaleFactor(): number {
  return Math.min(1.2, Math.max(0.72, stage?.getModelScale() ?? 1))
}

/**
 * 模型锚点（Faust 的 widget coord）：
 * - 快捷栏：左 40% / 高 45%，再左移 12px；
 * - 输入栏：宽 50% / 高 53%（腰部中心）；
 * - 气泡：宽 50% / 顶部，向上 108px。
 */
function modelAnchors(bounds: { x: number; y: number; width: number; height: number }): {
  quick: Point
  composer: Point
  bubble: Point
} {
  return {
    quick: { x: bounds.x + bounds.width * 0.4 - 12, y: bounds.y + bounds.height * 0.45 },
    composer: { x: bounds.x + bounds.width * 0.5, y: bounds.y + bounds.height * 0.53 },
    // 气泡的 coord 是模型顶部中心，实际 left/top 再按测量宽度左移一半。
    bubble: { x: bounds.x + bounds.width * 0.5, y: bounds.y - 108 },
  }
}

function bubbleMetrics(): { width: number; height: number } {
  const el = document.getElementById('asrBubble')
  return {
    width: el?.offsetWidth || 350,
    height: el?.offsetHeight || 240,
  }
}

function loadFloatingOffsets(): void {
  bubbleOffset.value = store.readPoint('bubble.offset') ?? { x: 0, y: 0 }
  quickOffset.value = store.readPoint('quickbar.offset') ?? { x: 0, y: 0 }
}

/** 重排所有跟随模型的控件（拖动模型、缩放、resize、换模型后都调用）。 */
function layoutFloating(): void {
  const bounds = modelBounds()
  const scale = modelScaleFactor()
  layoutScale.value = scale
  const bubbleSize = bubbleMetrics()
  const quickBase = measureSize('modelQuickController', { width: 104, height: 340 })
  const quickSize = { width: quickBase.width * scale, height: quickBase.height * scale }
  // Faust 的输入栏不随模型缩放（widget.scale 固定 1）。
  const composerSize = measureSize('textChatBar', { width: 420, height: 100 })
  if (!bounds) {
    composerPosition.value = null
    quickVisible.value = true
    bubblePosition.value = clampToViewport(
      { x: window.innerWidth - 390, y: 96 },
      bubbleSize,
      viewport(),
    )
    quickPosition.value = clampCenter(
      { x: window.innerWidth - 150, y: window.innerHeight / 2 },
      quickSize,
    )
    return
  }
  const anchors = modelAnchors(bounds)
  // 以默认高度的底边为锚：输入栏长高时只向上生长（Faust updateTextChatBarPosition）。
  const composer = clampCenter(
    {
      x: anchors.composer.x,
      y: anchors.composer.y + 50 - composerSize.height / 2,
    },
    composerSize,
  )
  let quickX = anchors.quick.x + quickOffset.value.x
  let quickY = anchors.quick.y + quickOffset.value.y
  // 模型腰部的快捷栏与输入栏会重叠：Faust 里快捷栏只在 hover 时出现；
  // 这里再做一次几何避让，保证输入栏永远可点。
  const quickLeft = quickX - quickSize.width / 2
  const quickRight = quickX + quickSize.width / 2
  const composerLeft = composer.x - composerSize.width / 2 - 12
  const composerRight = composer.x + composerSize.width / 2 + 12
  if (
    quickRight > composerLeft &&
    quickLeft < composerRight &&
    quickY + quickSize.height / 2 > composer.y - composerSize.height / 2 &&
    quickY - quickSize.height / 2 < composer.y + composerSize.height / 2
  ) {
    quickX = composerLeft - 12 - quickSize.width / 2
  }
  quickPosition.value = clampCenter({ x: quickX, y: quickY }, quickSize)
  bubblePosition.value = clampToViewport(
    {
      x: anchors.bubble.x - bubbleSize.width / 2 + bubbleOffset.value.x,
      y: anchors.bubble.y + bubbleOffset.value.y,
    },
    bubbleSize,
    viewport(),
  )
  composerPosition.value = composer
  updateQuickVisibility()
}

let relayoutFrame: number | null = null
let modelDragging = false

function updateQuickVisibility(): void {
  const hasModel = modelBounds() !== null
  quickVisible.value = hasModel
    ? modelHover.value || quickHover.value || modelDragging || pttHeld.value
    : true
}

function onGlobalPointerMove(event: PointerEvent): void {
  const target = event.target as HTMLElement | null
  quickHover.value = !!target?.closest('#modelQuickController')
  const el = stageEl.value
  if (!el || !stage) {
    modelHover.value = false
    updateQuickVisibility()
    return
  }
  const rect = el.getBoundingClientRect()
  const x = event.clientX - rect.left
  const y = event.clientY - rect.top
  modelHover.value =
    x >= 0 &&
    y >= 0 &&
    x <= rect.width &&
    y <= rect.height &&
    stage.isPointOnModel(x, y)
  updateQuickVisibility()
}

function onPointerLeaveWindow(): void {
  modelHover.value = false
  quickHover.value = false
  updateQuickVisibility()
}

function scheduleLayout(): void {
  if (relayoutFrame !== null) return
  relayoutFrame = requestAnimationFrame(() => {
    relayoutFrame = null
    layoutFloating()
    // 适配器 ResizeObserver 可能在下一帧才重算包围盒。
    relayoutFrame = requestAnimationFrame(() => {
      relayoutFrame = null
      layoutFloating()
    })
  })
}

// 气泡 display:none 时量不到宽度；出现的下一帧按真实宽度重新居中。
watch(bubbleVisible, (visible) => {
  if (visible) scheduleLayout()
})

// ── 模型 ────────────────────────────────────────────────

async function fetchJson<T>(path: string, init?: RequestInit): Promise<T> {
  const response = await fetch(runtime.api(path), {
    credentials: 'same-origin',
    ...init,
  })
  if (!response.ok) {
    const text = await response.text().catch(() => '')
    throw new Error(text || `${response.status} ${response.statusText}`)
  }
  return (await response.json()) as T
}

async function loadModels(): Promise<void> {
  try {
    const payload = await fetchJson<{ models?: string[]; default?: string }>('api/models')
    if (Array.isArray(payload.models)) models.value = payload.models.map(String)
    modelsLoaded.value = true
    const stored = store.read('model')
    const preferred = stored ?? payload.default ?? ''
    if (preferred && models.value.includes(preferred)) selectedModel.value = preferred
  } catch (error) {
    setError(`模型列表加载失败：${String(error)}`, '模型列表加载失败')
  }
}

async function switchModel(name: string): Promise<void> {
  if (!stage || !name) return
  selectedModel.value = name
  store.write('model', name)
  const ok = await stage.loadModel(runtime.api(`models/${name}`))
  if (!ok) {
    setError(`模型加载失败：${name}`, '模型加载失败')
    return
  }
  layoutFloating()
}

// ── 语音 ────────────────────────────────────────────────

function ensureSpeech(): SpeechController {
  if (speech) return speech
  speech = createSpeechController({
    endpoints: {
      tts: runtime.api('tts'),
      asr: runtime.api('asr'),
      vad: runtime.ws('vad'),
    },
    lang: 'zh',
    chunkIdealTokens: 30,
    vad: { threshold: 0.5, silenceMs: 700, minSpeechMs: 250, prerollMs: 250 },
    mic: true,
    tts: true,
    onUserText: (text) => {
      pttIgnored.value = false
      submitUserMessage(text, [])
    },
    onChunkStart: (info) => cueMotions(info.motions),
    onAnalyser: (analyser) => stage?.attachAudio(analyser),
    onState: (next) => {
      speechState.value = next
      stage?.setSpeaking(next === 'speaking')
    },
    onMicState: (next) => {
      if (next === 'speech') asrStatus.value = 'recording'
      else if (next === 'recognizing') asrStatus.value = 'recognizing'
      else if (next === 'listening') asrStatus.value = 'listening'
    },
    onError: (error) => setError(error.message, '语音服务不可用'),
    onVadProbability: (probability) => {
      vadLevel.value = probability
    },
    onVadState: (next) => {
      vadState.value = next
      if (next !== 'ready') vadLevel.value = null
    },
  })
  return speech
}

function cueMotions(motions: string[]): void {
  if (!stage) return
  for (const token of motions) {
    const expression = /^<\{EXPRESSION:\s*(.+?)\s*\}>$/.exec(token)
    if (expression?.[1]) {
      stage.triggerExpression(expression[1])
      continue
    }
    const motion = /^<\{\s*(.+?)\s*\}>$/.exec(token)
    if (motion?.[1]) stage.playMotionByName(motion[1])
  }
}

async function startSpeech(): Promise<void> {
  if (asrStarted) return
  const controller = ensureSpeech()
  try {
    await controller.start()
    asrStarted = true
    asrStatus.value = 'listening'
  } catch (error) {
    vadState.value = 'unavailable'
    setError(String(error), '麦克风不可用')
  }
}

function setAsrEnabled(next: boolean): void {
  if (asrEnabled.value === next) return
  asrEnabled.value = next
  if (next) {
    void startSpeech()
  } else {
    speech?.stop()
    asrStarted = false
    asrStatus.value = 'off'
    vadLevel.value = null
    vadState.value = 'off'
  }
}

function ptt(active: boolean): void {
  const controller = ensureSpeech()
  if (active) {
    if (pttHeld.value) return
    pttHeld.value = true
    pttIgnored.value = false
    controller.pushToTalk(true)
    if (pttFailsafe !== null) clearTimeout(pttFailsafe)
    pttFailsafe = setTimeout(() => {
      pttFailsafe = null
      if (pttHeld.value) ptt(false)
    }, MAX_PTT_MS)
    return
  }
  if (!pttHeld.value) return
  pttHeld.value = false
  if (pttFailsafe !== null) {
    clearTimeout(pttFailsafe)
    pttFailsafe = null
  }
  controller.pushToTalk(false)
  // 松开后 1.5s 内没有转写 → 静音被丢弃（Faust 的 10% 命中率判定在 speech-web 里）。
  if (pttIgnoreTimer !== null) clearTimeout(pttIgnoreTimer)
  pttIgnoreTimer = setTimeout(() => {
    pttIgnoreTimer = null
    if (!sending.value) {
      pttIgnored.value = true
      setTimeout(() => {
        pttIgnored.value = false
      }, 2000)
    }
  }, 1500)
}

// ── 消息 / 气泡 ─────────────────────────────────────────

function showBubble(source: ChatSource, next: MessageEntry[]): void {
  bubbleSource.value = source
  entries.value = next
  bubbleVisible.value = true
}

function submitUserMessage(text: string, attachmentIds: string[]): void {
  // 用户插话后，上一轮迟到的事件不再属于当前气泡（新 start 会重新建立回合）。
  cursor.turnId = null
  chatOutcome.value = null
  const id = newMessageId('user')
  transport?.send({
    type: 'user_message',
    id,
    text,
    ...(attachmentIds.length ? { attachment_ids: attachmentIds } : {}),
  })
  const label = text || attachments.value.map((chip) => chip.name).join('、')
  showBubble('user', addUserEntry([], label || '（附件）', id))
  sending.value = true
}

function onSubmit(payload: { text: string; attachments: AttachmentChip[] }): void {
  const ready = payload.attachments.filter((chip) => chip.status === 'ready')
  const text = payload.text.trim()
  if (!text && !ready.length) return
  if (uploading.value) return
  if (text.startsWith('/')) {
    sending.value = true
    cursor.turnId = null
    transport?.send({
      type: 'command',
      id: newMessageId('cmd'),
      name: text.split(/\s+/, 1)[0] ?? text,
      args: text.slice((text.split(/\s+/, 1)[0] ?? '').length).trim(),
    })
    attachments.value = []
    return
  }
  if (sending.value) transport?.send({ type: 'interrupt' })
  const ids = ready.map((chip) => chip.id)
  submitUserMessage(text, ids)
  attachments.value = []
}

function onTurnEvent(event: Record<string, unknown>): void {
  const type = String(event.type ?? '')
  // 增量/工具帧不带 turn_id：没有活动回合时直接丢弃（例如用户刚发出新消息，
  // 上一轮迟到的事件不能混进蓝色用户气泡）。
  const turnScoped =
    type === 'delta' ||
    type === 'reasoning_delta' ||
    type === 'tool_start' ||
    type === 'tool_result'
  if (turnScoped && !cursor.turnId) return
  if (
    (type === 'done' || type === 'interrupted' || type === 'round_aborted' || type === 'error') &&
    !cursor.turnId
  ) {
    return
  }

  const visible = type === 'delta' ? speech?.feed(String(event.content ?? '')) : undefined
  const previous = entries.value
  // 单气泡只显示当前回合：`start` 丢掉上一轮的条目（用户消息 / 旧回复 / 工具卡片）。
  const base = type === 'start' ? [] : previous
  const next = applyTurnEvent(base, event, cursor, visible)
  if (type === 'start') {
    bubbleSource.value = 'ai'
    bubbleVisible.value = false
    sending.value = true
    chatOutcome.value = null
    entries.value = next
    return
  }
  const assistantEvent =
    type === 'delta' ||
    type === 'reasoning_delta' ||
    type === 'tool_start' ||
    type === 'tool_result' ||
    type === 'compact_start' ||
    type === 'compact_delta' ||
    type === 'compact_done'
  if (assistantEvent) bubbleSource.value = 'ai'
  if (
    type === 'delta' ||
    type === 'reasoning_delta' ||
    type === 'tool_start' ||
    type === 'tool_result' ||
    type === 'compact_start' ||
    type === 'compact_delta' ||
    type === 'compact_done' ||
    type === 'interrupted' ||
    type === 'round_aborted' ||
    type === 'error'
  ) {
    bubbleVisible.value = true
  }
  if (type === 'error') {
    bubbleSource.value = 'error'
    sending.value = false
    chatOutcome.value = 'error'
    speech?.abort()
  }
  entries.value = next
  if (type === 'done') {
    sending.value = false
    chatOutcome.value = 'ready'
    void speech?.endTurn()
    void refreshUsage()
  } else if (type === 'interrupted' || type === 'round_aborted') {
    sending.value = false
    chatOutcome.value = 'interrupted'
    speech?.abort()
    void speech?.endTurn()
    void refreshUsage()
  } else if (type === 'compact_done') {
    void refreshUsage()
  }
}

function onFrame(raw: unknown): void {
  const frame = asServerFrame(raw)
  if (!frame) return
  switch (frame.type) {
    case 'turn':
      onTurnEvent(frame.event)
      return
    case 'state': {
      const avatar = frame.avatar
      if (avatar?.conversation && avatar.conversation !== conversation.value) {
        conversation.value = avatar.conversation
        store = createSessionStore(conversation.value)
        loadFloatingOffsets()
        scheduleLayout()
      }
      pttMode.value = avatar?.ptt_mode === true
      background.value = typeof avatar?.background === 'string' ? avatar.background : ''
      applyBackground()
      if (typeof avatar?.attachments_max_files === 'number') {
        maxFiles.value = avatar.attachments_max_files
      }
      if (typeof avatar?.attachments_max_bytes === 'number') {
        maxBytes.value = avatar.attachments_max_bytes
      }
      if (avatar?.vad === false) {
        vadLevel.value = null
        vadState.value = 'off'
      }
      if (avatar?.asr === false) {
        setAsrEnabled(false)
      } else if (asrEnabled.value) {
        void startSpeech()
      }
      if (Array.isArray(frame.models) && frame.models.length) {
        models.value = frame.models
        modelsLoaded.value = true
      }
      if (stageFallbackTimer !== null) {
        clearTimeout(stageFallbackTimer)
        stageFallbackTimer = null
      }
      const core = typeof avatar?.cubism_core_url === 'string' ? avatar.cubism_core_url : ''
      void ensureStage(core)
      void refreshUsage()
      return
    }
    case 'notice':
      showBubble('ai', addSystemEntry(entries.value, frame.text, newMessageId('notice')))
      return
    case 'command_result': {
      sending.value = false
      const ok = frame.ok
      bubbleVisible.value = true
      bubbleSource.value = ok ? 'ai' : 'error'
      entries.value = addSystemEntry([], frame.detail || (ok ? '完成' : '失败'), newMessageId('cmd-result'))
      return
    }
    case 'avatar.command':
      void handleAvatarCommand(frame.command, frame.payload ?? {}, frame)
      return
    case 'avatar.request_capabilities': {
      const caps = stage?.getCapabilities()
      if (caps) transport?.send({ type: 'avatar.capabilities', capabilities: caps })
      return
    }
    case 'avatar.state':
      return
    default:
      return
  }
}

// ── 命令执行（按键 / 斜杠命令 / REST 广播共用）──────────

interface ActionOutcome {
  ok: boolean
  detail?: string
}

function applyStageCommand(command: string, payload: Record<string, unknown>): ActionOutcome {
  if (!stage) return { ok: false, detail: '舞台未就绪' }
  const result = stage.applyCommand(command, payload)
  return { ok: result.ok, detail: result.detail }
}

function executeAction(action: string, payload: Record<string, unknown>): ActionOutcome {
  switch (action) {
    case 'asr.toggle': {
      const mode = String(payload.mode ?? 'toggle')
      const next = mode === 'on' ? true : mode === 'off' ? false : !asrEnabled.value
      setAsrEnabled(next)
      return { ok: true }
    }
    case 'asr.on':
      setAsrEnabled(true)
      return { ok: true }
    case 'asr.off':
      setAsrEnabled(false)
      return { ok: true }
    case 'stop':
      speech?.abort()
      transport?.send({ type: 'interrupt' })
      return { ok: true }
    case 'motion.random': {
      const motions = capabilities.value?.motions ?? []
      if (!stage || !motions.length) return { ok: false, detail: '当前模型没有可用动作' }
      const name = motions[Math.floor(Math.random() * motions.length)] as string
      return applyStageCommand('AVATAR_MOTION', { name })
    }
    case 'ptt.down':
      if (!pttMode.value) return { ok: false, detail: 'ptt_disabled' }
      ptt(true)
      return { ok: true }
    case 'ptt.up':
      if (!pttMode.value) return { ok: false, detail: 'ptt_disabled' }
      ptt(false)
      return { ok: true }
    case 'model.set': {
      const name = String(payload.name ?? '')
      if (!name) return { ok: false, detail: '缺少模型名' }
      void switchModel(name)
      return { ok: true }
    }
    case 'emotion.set':
      return applyStageCommand('AVATAR_EMOTION', {
        emotion: payload.name,
        ...(payload.intensity === undefined ? {} : { intensity: payload.intensity }),
      })
    case 'expression.set':
      return applyStageCommand('AVATAR_EXPRESSION', {
        name: payload.name,
        ...(payload.hold_seconds === undefined
          ? {}
          : { hold_ms: Number(payload.hold_seconds) * 1000 }),
      })
    case 'motion.play':
      return applyStageCommand('AVATAR_MOTION', {
        name: payload.name,
        ...(payload.hold_seconds === undefined
          ? {}
          : { hold_ms: Number(payload.hold_seconds) * 1000 }),
      })
    case 'facs.set':
      return applyStageCommand('AVATAR_FACS', {
        facs: payload.facs,
        ...(payload.hold_seconds === undefined
          ? {}
          : { hold_ms: Number(payload.hold_seconds) * 1000 }),
      })
    case 'say': {
      const text = String(payload.text ?? '').trim()
      if (!text) return { ok: false, detail: 'text 不能为空' }
      showBubble('ai', [{ id: newMessageId('say'), role: 'assistant', type: 'text', text }])
      speech?.feed(text)
      void speech?.endTurn()
      return { ok: true }
    }
    case 'md': {
      const content = String(payload.content ?? '')
      if (!content.trim()) return { ok: false, detail: 'content 不能为空' }
      entries.value = [
        ...entries.value,
        { id: newMessageId('md'), role: 'assistant', type: 'md', text: content },
      ]
      bubbleVisible.value = true
      return { ok: true }
    }
    default:
      if (action.startsWith('AVATAR_')) return applyStageCommand(action, payload)
      return { ok: false, detail: `未知动作: ${action}` }
  }
}

async function handleAvatarCommand(
  command: string,
  payload: Record<string, unknown>,
  frame: { id?: string },
): Promise<void> {
  const outcome = executeAction(command, payload)
  transport?.send({
    type: 'avatar.command_result',
    id: frame.id ?? '',
    ok: outcome.ok,
    ...(outcome.detail ? { detail: outcome.detail } : {}),
  })
}

async function runQuick(action: string, payload: Record<string, unknown> = {}): Promise<void> {
  try {
    await fetchJson(`api/quick/${action}`, {
      method: 'POST',
      headers: { 'content-type': 'application/json' },
      body: JSON.stringify(payload),
    })
  } catch (error) {
    setError(`快捷动作失败：${String(error)}`, '快捷动作失败')
  }
}

function onQuickActivate(name: string): void {
  if (name === 'model.set') return
  void runQuick(name)
}

function onQuickSelectModel(name: string): void {
  void runQuick('model.set', { name })
}

function onQuickHoldStart(name: string): void {
  // 按住说话必须即时（HTTP 往返会让麦克风晚开），REST 仍可由外部脚本驱动。
  executeAction(name, {})
}

function onQuickHoldEnd(name: string): void {
  executeAction(name === 'ptt.down' ? 'ptt.up' : name, {})
}

function onBubbleDragEnd(point: Point): void {
  const bounds = modelBounds()
  if (!bounds) {
    bubblePosition.value = clampToViewport(point, bubbleMetrics(), viewport())
    store.writePoint('bubble', bubblePosition.value)
    return
  }
  const size = bubbleMetrics()
  const base = { x: modelAnchors(bounds).bubble.x - size.width / 2, y: modelAnchors(bounds).bubble.y }
  bubbleOffset.value = { x: point.x - base.x, y: point.y - base.y }
  store.writePoint('bubble.offset', bubbleOffset.value)
  layoutFloating()
}

function onQuickDragEnd(point: Point): void {
  const bounds = modelBounds()
  if (!bounds) {
    const size = measureSize('modelQuickController', { width: 104, height: 340 })
    quickPosition.value = clampCenter(point, size)
    store.writePoint('quickbar', quickPosition.value)
    return
  }
  const base = modelAnchors(bounds).quick
  quickOffset.value = { x: point.x - base.x, y: point.y - base.y }
  store.writePoint('quickbar.offset', quickOffset.value)
  layoutFloating()
}

function resetQuickBar(): void {
  quickOffset.value = { x: 0, y: 0 }
  store.clear('quickbar.offset')
  store.clear('quickbar')
  layoutFloating()
}

function resetBubble(): void {
  bubbleOffset.value = { x: 0, y: 0 }
  store.clear('bubble.offset')
  store.clear('bubble')
  layoutFloating()
}

// ── 斜杠补全 / 用量 ─────────────────────────────────────

function queryCommands(query: string): void {
  if (queryTimer !== null) clearTimeout(queryTimer)
  if (!query) {
    commands.value = []
    return
  }
  queryTimer = setTimeout(async () => {
    queryTimer = null
    try {
      const payload = await fetchJson<{ items?: AutocompleteItem[] }>(
        `api/commands?q=${encodeURIComponent(query)}`,
      )
      commands.value = Array.isArray(payload.items) ? payload.items : []
    } catch {
      commands.value = []
    }
  }, QUERY_DEBOUNCE_MS)
}

async function refreshUsage(): Promise<void> {
  try {
    const payload = await fetchJson<{
      context_tokens?: number
      context_window?: number
      context_stale?: boolean
      context_reported?: boolean
    }>('api/usage')
    usage.value = {
      used: payload.context_reported === false ? null : (payload.context_tokens ?? null),
      window: payload.context_window ?? null,
      stale: payload.context_stale === true,
    }
  } catch {
    usage.value = null
  }
}

// ── 附件 ────────────────────────────────────────────────

function pickFiles(): void {
  fileInput.value?.click()
}

function guessKind(file: File): string {
  if (file.type.startsWith('image/')) return 'image'
  if (file.type.startsWith('audio/')) return 'audio'
  if (file.type.startsWith('video/')) return 'video'
  return 'file'
}

async function uploadFiles(files: File[]): Promise<void> {
  if (!files.length) return
  const used = attachments.value.filter((chip) => chip.status !== 'failed').length
  const room = Math.max(0, maxFiles.value - used)
  if (room <= 0) {
    setError(`附件最多 ${maxFiles.value} 个`, `附件最多 ${maxFiles.value} 个`)
    return
  }
  const batch = files.slice(0, room)
  if (files.length > room) setError(`附件最多 ${maxFiles.value} 个`, `附件最多 ${maxFiles.value} 个`)
  const tooBig = batch.find((file) => file.size > maxBytes.value)
  if (tooBig) {
    setError(`${tooBig.name} 超过单文件上限`, '附件过大')
    return
  }
  const stamp = Date.now()
  const placeholders: AttachmentChip[] = batch.map((file, index) => ({
    id: `upload-${stamp}-${index}`,
    name: file.name,
    kind: guessKind(file),
    mime: file.type,
    size: file.size,
    status: 'uploading',
  }))
  attachments.value = [...attachments.value, ...placeholders]
  const form = new FormData()
  for (const file of batch) form.append('file', file)
  try {
    const response = await fetch(runtime.api('api/attachments'), {
      method: 'POST',
      credentials: 'same-origin',
      body: form,
    })
    if (!response.ok) {
      const text = await response.text().catch(() => '')
      throw new Error(text || String(response.status))
    }
    const payload = (await response.json()) as {
      items?: Array<AttachmentChip & { id: string; name: string; kind: string; mime?: string; size?: number }>
    }
    const uploaded = payload.items ?? []
    const byPlaceholder = new Map<string, AttachmentChip>()
    placeholders.forEach((chip, index) => {
      const item = uploaded[index]
      byPlaceholder.set(
        chip.id,
        item ? { ...item, status: 'ready' } : { ...chip, status: 'failed' },
      )
    })
    attachments.value = attachments.value.map(
      (chip) => byPlaceholder.get(chip.id) ?? chip,
    )
  } catch (error) {
    attachments.value = attachments.value.map((chip) =>
      placeholders.some((item) => item.id === chip.id)
        ? { ...chip, status: 'failed' }
        : chip,
    )
    setError(`附件上传失败：${String(error)}`, '附件上传失败')
  }
}

function removeAttachment(id: string): void {
  attachments.value = attachments.value.filter((chip) => chip.id !== id)
}

function onFilePicked(event: Event): void {
  const input = event.target as HTMLInputElement
  const files = Array.from(input.files ?? [])
  input.value = ''
  void uploadFiles(files)
}

// ── mermaid（可选：页面未打包 mermaid，保留代码块）────────────────

const renderMermaid: MermaidRenderer | undefined = undefined

// ── 生命周期 ────────────────────────────────────────────

onMounted(async () => {
  transport = new WebSocketTransport(runtime.ws('ws'), {
    hello: { type: 'hello', version: 1, client: 'web' },
  })
  transport.onMessage(onFrame)
  transport.onOpen(() => {
    status.value = 'online'
    chatOutcome.value = null
    clearHint()
  })
  transport.onClose(() => {
    status.value = 'reconnecting'
    sending.value = false
    chatOutcome.value = null
  })

  await loadModels()

  stageFallbackTimer = setTimeout(() => {
    stageFallbackTimer = null
    void ensureStage('')
  }, STAGE_FALLBACK_MS)
  window.addEventListener('resize', scheduleLayout)
  window.addEventListener('pointermove', onGlobalPointerMove, { passive: true })
  window.addEventListener('blur', onPointerLeaveWindow)

  // Faust onHeightChange → updateTextChatBarPosition：输入栏长高时保持底边、向上生长。
  const bar = document.getElementById('textChatBar')
  if (bar && typeof ResizeObserver !== 'undefined') {
    composerObserver = new ResizeObserver(() => scheduleLayout())
    composerObserver.observe(bar)
  }
})

onBeforeUnmount(() => {
  if (stageFallbackTimer !== null) clearTimeout(stageFallbackTimer)
  if (queryTimer !== null) clearTimeout(queryTimer)
  if (clearHintTimer !== null) clearTimeout(clearHintTimer)
  if (pttFailsafe !== null) clearTimeout(pttFailsafe)
  if (pttIgnoreTimer !== null) clearTimeout(pttIgnoreTimer)
  if (relayoutFrame !== null) cancelAnimationFrame(relayoutFrame)
  composerObserver?.disconnect()
  composerObserver = null
  window.removeEventListener('resize', scheduleLayout)
  window.removeEventListener('pointermove', onGlobalPointerMove)
  window.removeEventListener('blur', onPointerLeaveWindow)
  if (wheelAttached) stageEl.value?.removeEventListener('wheel', onWheel)
  speech?.dispose()
  speech = null
  stage?.dispose()
  stage = null
  transport?.close()
  transport = null
})

defineExpose({ composerRef })
</script>

<template>
  <div class="live">
    <div ref="stageEl" class="stage" data-testid="stage" />
    <p v-if="modelsLoaded && !models.length" class="stage-hint">
      还没有可用模型。把 Live2D 模型目录放进 <code>models_dir</code> 后刷新页面；
      文字对话、快捷栏与气泡不受影响。
    </p>

    <StatusDock
      :chat="chatStatus"
      :asr="asrLabel"
      :tts="ttsLabel"
      :vad-ratio="vadLevel"
      :vad-state="vadState"
    />

    <QuickBar
      :items="quickItems"
      :models="models"
      :current-model="selectedModel"
      :position="quickPosition"
      :scale="layoutScale"
      :visible="quickVisible"
      @activate="onQuickActivate"
      @hold-start="onQuickHoldStart"
      @hold-end="onQuickHoldEnd"
      @select-model="onQuickSelectModel"
      @drag-end="onQuickDragEnd"
      @reset-position="resetQuickBar"
    />

    <ResultBubble
      :entries="entries"
      :source="bubbleSource"
      :visible="bubbleVisible"
      :position="bubblePosition"
      :render-mermaid="renderMermaid"
      @hide="bubbleVisible = false"
      @drag-end="onBubbleDragEnd"
      @reset-position="resetBubble"
    />

    <Composer
      ref="composerRef"
      :attachments="attachments"
      :autocomplete="commands"
      :usage="usage"
      :sending="sending"
      :blocked="uploading"
      :tone="tone"
      :hint="hint"
      :max-attachments="maxFiles"
      :position="composerPosition"
      @submit="onSubmit"
      @pick-files="pickFiles"
      @add-files="uploadFiles"
      @remove-attachment="removeAttachment"
      @query-commands="queryCommands"
      @clear-hint="clearHint"
    />

    <input
      ref="fileInput"
      class="file-input"
      type="file"
      multiple
      data-testid="file-input"
      @change="onFilePicked"
    />
  </div>
</template>
