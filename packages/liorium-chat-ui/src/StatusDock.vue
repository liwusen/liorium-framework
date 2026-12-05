<script setup lang="ts">
/** 状态栏（Faust `#statusDock`）：聊天 / 语音识别 / TTS / VAD。 */
import { computed } from 'vue'
import { ICONS } from './icons'

const props = withDefaults(
  defineProps<{
    chat?: 'offline' | 'online' | 'streaming' | (string & {})
    asr?: 'off' | 'listening' | 'recording' | 'ignored' | (string & {})
    tts?: 'idle' | 'speaking' | 'error' | (string & {})
    vadRatio?: number | null
    vadState?: 'connecting' | 'ready' | 'unavailable' | 'off'
  }>(),
  {
    chat: 'offline',
    asr: 'off',
    tts: 'idle',
    vadRatio: null,
    vadState: 'ready',
  },
)

const CHAT_LABELS: Record<string, string> = {
  offline: '聊天未连接',
  online: '已连接',
  ready: '就绪',
  streaming: '生成中',
  error: '错误',
  interrupted: '已中断',
  reconnecting: '重连中...',
  connecting: '连接中',
}
const ASR_LABELS: Record<string, string> = {
  off: '未启动',
  listening: '监听中',
  recording: '录音中',
  recognizing: '识别中',
  ignored: '(已忽略)',
  speech: '说话中',
}
const TTS_LABELS: Record<string, string> = {
  idle: '未合成',
  speaking: '播放中',
  error: '失败',
  synthesizing: '合成中',
}

const chatLabel = computed(() => CHAT_LABELS[props.chat] ?? props.chat)
const asrLabel = computed(() => ASR_LABELS[props.asr] ?? props.asr)
const ttsLabel = computed(() => TTS_LABELS[props.tts] ?? props.tts)
const vadPercent = computed(() =>
  props.vadRatio === null || props.vadRatio === undefined
    ? 0
    : Math.round(Math.max(0, Math.min(1, props.vadRatio)) * 100),
)
const vadLabel = computed(() => {
  if (props.vadState === 'off') return '关闭'
  if (props.vadState === 'unavailable') return '不可用'
  return ''
})
</script>

<template>
  <div id="statusDock" aria-hidden="true" data-testid="status-dock">
    <span class="status-item">
      <span class="status-icon" v-html="ICONS.mic" />
      <span class="status-text">{{ asrLabel }}</span>
    </span>
    <span class="status-item">
      <span class="status-icon" v-html="ICONS.chat" />
      <span class="status-text">{{ chatLabel }}</span>
    </span>
    <span class="status-item">
      <span class="status-icon" v-html="ICONS.speaker" />
      <span class="status-text">{{ ttsLabel }}</span>
    </span>
    <span class="status-item status-vad">
      <span class="status-icon" v-html="ICONS.wave" />
      <template v-if="vadLabel">
        <span class="status-vad-label">{{ vadLabel }}</span>
      </template>
      <template v-else>
        <progress :value="vadPercent" max="100" aria-label="VAD" />
        <span class="status-vad-label">{{ vadPercent }}%</span>
      </template>
    </span>
  </div>
</template>
