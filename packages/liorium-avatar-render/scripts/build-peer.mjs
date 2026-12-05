#!/usr/bin/env node
// 第二次构建：校验/发布用的 peer 子路径（dist/peer.js）。
// 与主入口同构（同一个 src/index.ts），但 pixi / pixi-live2d-display / soullink 全部 external，
// 供宿主复用已有实例；不重新打包这些依赖。
// 注意 emptyOutDir:false —— 主构建产物（index.js / 声明 / style.css）不能被清掉。
import { statSync, writeFileSync } from 'node:fs'
import path from 'node:path'
import { fileURLToPath } from 'node:url'
import { build } from 'vite'

const packageRoot = path.resolve(path.dirname(fileURLToPath(import.meta.url)), '..')
/** peer 只应包含本包代码（~56 KB）；超过则说明 pixi / soullink 被打进来了 */
const PEER_MAX_BYTES = 200 * 1024

await build({
  root: packageRoot,
  configFile: path.join(packageRoot, 'vite.config.ts'),
  build: {
    emptyOutDir: false,
    lib: {
      entry: 'src/index.ts',
      formats: ['es'],
      fileName: () => 'peer.js',
    },
    rollupOptions: {
      external: [/^vue$/, /^pixi/, /^@soullink-emotion\//, /^pixi-live2d-display/],
    },
  },
})

const peerPath = path.join(packageRoot, 'dist', 'peer.js')
const peerSize = statSync(peerPath).size
if (peerSize > PEER_MAX_BYTES) {
  throw new Error(
    `[avatar-render] peer 体积异常（${peerSize} bytes > ${PEER_MAX_BYTES}）：pixi / soullink 疑似被打进 peer，检查 rollupOptions.external`,
  )
}

writeFileSync(
  path.join(packageRoot, 'dist', 'peer.d.ts'),
  "// peer 子路径与主入口同构，类型直接复用主声明。\nexport * from './index.js'\n",
  'utf8',
)

console.log(
  `[avatar-render] peer 构建完成：dist/peer.js（${(peerSize / 1024).toFixed(1)} KB）+ dist/peer.d.ts`,
)
