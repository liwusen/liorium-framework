// Vue 3 组件：只是 createAvatarStage 的最小封装。
// SSR 安全：setup/render 期间不创建 PIXI 与舞台，全部推迟到 onMounted；
// 不读取全局 window（浏览器能力检测在适配器内部完成）。
import { defineComponent, h, onBeforeUnmount, onMounted, ref, watch, type PropType } from 'vue'
import { createAvatarStage, type AvatarStage as AvatarStageController, type AvatarStageEventMap } from './core'
import type { AvatarCommandResult, AvatarStageError, AvatarTransport, AvatarViewTransform } from './types'
import './style.css'

export interface AvatarStageProps {
  /** 宿主传输层（WebSocketTransport / createCustomTransport 的产物） */
  transport?: AvatarTransport | null
  /** 挂载后自动加载的模型 URL；变化时重新加载 */
  modelUrl?: string
  /** Cubism Core 脚本地址（默认官方 CDN） */
  cubismCoreUrl?: string
  /** 显式 profile 地址（默认模型同目录约定名） */
  profileUrl?: string
  /** 模型视图变换（缩放 + 偏移） */
  viewTransform?: Partial<AvatarViewTransform> | null
}

/**
 * `<AvatarStage transport model-url cubism-core-url profile-url view-transform
 *   @ready @capabilities @interaction @error @model-changed />`
 *
 * 容器自适应父元素尺寸；卸载时自动 dispose 舞台与适配器。
 */
export const AvatarStage = defineComponent({
  name: 'AvatarStage',
  props: {
    transport: {
      type: Object as PropType<AvatarTransport | null>,
      default: null,
    },
    modelUrl: {
      type: String,
      default: '',
    },
    cubismCoreUrl: {
      type: String,
      default: '',
    },
    profileUrl: {
      type: String,
      default: '',
    },
    viewTransform: {
      type: Object as PropType<Partial<AvatarViewTransform> | null>,
      default: null,
    },
  },
  emits: {
    ready: (_payload: AvatarStageEventMap['ready']) => true,
    capabilities: (_payload: AvatarStageEventMap['capabilities']) => true,
    interaction: (_payload: AvatarStageEventMap['interaction']) => true,
    error: (_payload: AvatarStageError) => true,
    'model-changed': (_payload: AvatarStageEventMap['model-changed']) => true,
  },
  setup(props, { emit, expose }) {
    const container = ref<HTMLElement | null>(null)
    const stage = ref<AvatarStageController | null>(null)
    let unsubscribers: Array<() => void> = []

    const emitError = (error: unknown): void => {
      const message = error instanceof Error ? error.message : String(error)
      emit('error', { message, cause: error })
    }

    const buildStage = (): AvatarStageController =>
      createAvatarStage({
        ...(props.transport ? { transport: props.transport } : {}),
        ...(props.modelUrl ? { modelUrl: props.modelUrl } : {}),
        ...(props.cubismCoreUrl ? { cubismCoreUrl: props.cubismCoreUrl } : {}),
        ...(props.profileUrl ? { profileUrl: props.profileUrl } : {}),
        ...(props.viewTransform ? { viewTransform: props.viewTransform } : {}),
      })

    const subscribe = (instance: AvatarStageController): void => {
      unsubscribers = [
        instance.on('ready', (payload) => emit('ready', payload)),
        instance.on('capabilities', (payload) => emit('capabilities', payload)),
        instance.on('interaction', (payload) => emit('interaction', payload)),
        instance.on('error', (payload) => emit('error', payload)),
        instance.on('model-changed', (payload) => emit('model-changed', payload)),
      ]
    }

    onMounted(() => {
      const target = container.value
      if (!target) return
      const instance = buildStage()
      stage.value = instance
      subscribe(instance)
      // mount 内部会按 modelUrl 选项自动加载模型；加载失败通过 error 事件上报
      void instance.mount(target).catch((error: unknown) => emitError(error))
    })

    onBeforeUnmount(() => {
      for (const off of unsubscribers) off()
      unsubscribers = []
      stage.value?.dispose()
      stage.value = null
    })

    watch(
      () => props.transport,
      (next) => {
        stage.value?.setTransport(next ?? null)
      },
    )

    watch(
      () => props.viewTransform,
      (next) => {
        if (next) stage.value?.setViewTransform(next)
      },
      { deep: true },
    )

    watch(
      () => props.modelUrl,
      (next) => {
        const instance = stage.value
        if (!instance || !next) return
        const options = props.profileUrl ? { profileUrl: props.profileUrl } : undefined
        void instance.loadModel(next, options).catch((error: unknown) => emitError(error))
      },
    )

    watch(
      () => props.profileUrl,
      (next) => {
        const instance = stage.value
        if (!instance || !next || !props.modelUrl) return
        void instance.loadModel(props.modelUrl, { profileUrl: next }).catch((error: unknown) => emitError(error))
      },
    )

    expose({
      /** 底层框架无关控制器（未挂载时为 null） */
      getStage: (): AvatarStageController | null => stage.value,
      loadModel: (url: string, options?: { profileUrl?: string }): Promise<boolean> =>
        stage.value ? stage.value.loadModel(url, options) : Promise.resolve(false),
      applyCommand: (command: string, payload?: Record<string, unknown>): AvatarCommandResult =>
        stage.value?.applyCommand(command, payload) ?? { ok: false, detail: '舞台尚未挂载' },
      getCapabilities: () => stage.value?.getCapabilities() ?? null,
    })

    return () =>
      h('div', {
        ref: container,
        class: 'liorium-avatar-stage',
        'data-liorium-avatar-stage': '',
      })
  },
})
