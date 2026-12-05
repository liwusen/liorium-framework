import vue from '@vitejs/plugin-vue'
import type { Plugin } from 'vite'
import { defineConfig } from 'vitest/config'

/**
 * pixi-live2d-display 0.5.0-beta 的 `Cubism4InternalModel.updateWebGLContext` 无条件访问
 * `renderer._clippingManager._currentFrameNo`，而 Cubism Core 只在模型使用剪裁遮罩时创建
 * `_clippingManager`。不使用遮罩的模型在首次渲染 / resize / 上下文重建时会抛
 * `Cannot set properties of undefined (setting '_currentFrameNo')`。
 *
 * 与 faust `frontend/scripts/build-live2d.js` 同策略：构建期精确字符串替换，只把"遮罩状态重置"
 * 包进空值保护；模式不匹配（库升级）直接构建失败，绝不静默失去补丁。
 */
const CUBISM4_CLIPPING_OLD = [
  '    this.renderer._clippingManager._currentFrameNo = glContextID;',
  '    this.renderer._clippingManager._maskTexture = void 0;',
].join('\n')
const CUBISM4_CLIPPING_NEW = [
  '    if (this.renderer._clippingManager) {',
  '      this.renderer._clippingManager._currentFrameNo = glContextID;',
  '      this.renderer._clippingManager._maskTexture = void 0;',
  '    }',
].join('\n')

const CUBISM4_MODULE = 'pixi-live2d-display/cubism4'
const CUBISM4_ID = /[\\/]pixi-live2d-display[\\/]dist[\\/]cubism4\.es\.js$/

/**
 * cubism4 在模块求值期要求 `window.Live2DCubismCore` 已存在，否则直接 throw。
 * 自包含构建把 cubism4 内联进 dist/index.js（单文件），求值发生在宿主 import 包的瞬间，
 * 此时 Cubism Core 脚本通常还没注入；Node（无 window）也会在 smoke import 时直接失败。
 * 运行时真正的前置保证是 `loadCubismCore()`：适配器在实例化模型前 await 它，
 * 失败会抛出带 URL 的可读错误。因此把这段求值期检查去掉（不是放松校验：校验点仍在）。
 */
const CUBISM4_CORE_CHECK_OLD = [
  'if (!window.Live2DCubismCore) {',
  '  throw new Error(',
  '    "Could not find Cubism 4 runtime. This plugin requires live2dcubismcore.js to be loaded."',
  '  );',
  '}',
].join('\n')
const CUBISM4_CORE_CHECK_NEW = [
  '// [liorium-avatar-render] Cubism Core 的存在性由 loadCubismCore() 在模型实例化前保证；',
  '// 单文件构建下不能在模块求值期抛错（浏览器 core 尚未注入 / Node smoke import 都会误抛）。',
].join('\n')

function matchesExternal(external: unknown, id: string): boolean {
  if (!external) return false
  const list = Array.isArray(external) ? external : [external]
  return list.some((entry) => {
    if (typeof entry === 'string') return entry === id || id.startsWith(entry.endsWith('/') ? entry : `${entry}/`)
    if (entry instanceof RegExp) {
      entry.lastIndex = 0
      return entry.test(id)
    }
    return false
  })
}

function cubism4Patches(): Plugin {
  let patched = 0
  let externalized = false
  return {
    name: 'liorium-cubism4-patches',
    enforce: 'pre',
    configResolved(config) {
      // peer 构建把 cubism4 留给宿主，自然没有补丁点
      externalized = matchesExternal(config.build.rollupOptions.external, CUBISM4_MODULE)
    },
    transform(code, id) {
      if (!CUBISM4_ID.test(id)) return null
      if (!code.includes(CUBISM4_CLIPPING_OLD)) {
        throw new Error(
          '[avatar-render] cubism4 updateWebGLContext 模式不匹配，遮罩保护注入失败（pixi-live2d-display 可能已升级，请检查 vite.config.ts）',
        )
      }
      if (!code.includes(CUBISM4_CORE_CHECK_OLD)) {
        throw new Error(
          '[avatar-render] cubism4 Cubism Core 求值期检查模式不匹配，单文件构建补丁注入失败（pixi-live2d-display 可能已升级，请检查 vite.config.ts）',
        )
      }
      patched += 1
      const output = code
        .split(CUBISM4_CLIPPING_OLD)
        .join(CUBISM4_CLIPPING_NEW)
        .split(CUBISM4_CORE_CHECK_OLD)
        .join(CUBISM4_CORE_CHECK_NEW)
      return { code: output, map: null }
    },
    buildEnd(error) {
      if (error || externalized) return
      if (patched === 0) {
        throw new Error(
          '[avatar-render] 构建未经过 pixi-live2d-display/cubism4 补丁点：检查适配器是否仍动态导入 cubism4，或该库是否被意外 external',
        )
      }
    },
  }
}

export default defineConfig({
  plugins: [vue(), cubism4Patches()],
  build: {
    lib: {
      entry: 'src/index.ts',
      formats: ['es'],
      // 入口固定 index.js；Vite 5 lib 模式把抽取的 CSS 固定输出为 dist/style.css
      fileName: () => 'index.js',
    },
    sourcemap: true,
    emptyOutDir: true,
    rollupOptions: {
      // vue 是 peer；其余全部打进自包含包
      external: ['vue'],
      output: {
        // 单文件自包含发布：动态 import 内联，避免额外 chunk 请求（cubism4 的求值期检查已补丁）
        inlineDynamicImports: true,
      },
    },
  },
  test: {
    environment: 'jsdom',
    include: ['tests/**/*.test.ts'],
  },
})
