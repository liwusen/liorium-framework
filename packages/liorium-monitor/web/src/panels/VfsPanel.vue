<script setup lang="ts">
import { computed, onMounted, ref, watch } from 'vue'
import CodeEditor from '../components/ui/CodeEditor.vue'
import ConfirmDialog from '../components/ui/ConfirmDialog.vue'
import EmptyState from '../components/ui/EmptyState.vue'
import type { RpcCaller } from '../rpc'
import {
  downloadBase64,
  downloadText,
  editorLanguage,
  formatSize,
  joinPath,
  parentPath,
} from '../stores/vfs'
import type { NodeInfo, ReadResult } from '../types'

const props = defineProps<{ rpc: RpcCaller; refreshTick: number }>()

interface TreeRow {
  node: NodeInfo
  depth: number
}

const tree = ref<Record<string, NodeInfo[]>>({})
const expanded = ref<Set<string>>(new Set(['/']))
const currentPath = ref('/')
const currentNodes = ref<NodeInfo[]>([])
const selectedNode = ref<NodeInfo | null>(null)
const read = ref<ReadResult | null>(null)
const editorText = ref('')
const dirty = ref(false)
const loading = ref(false)
const error = ref('')

const createMode = ref<'file' | 'dir' | null>(null)
const createName = ref('')
const findOpen = ref(false)
const findPattern = ref('*.md')
const findRoot = ref('/')
const findResults = ref<string[]>([])

const removeTarget = ref<NodeInfo | null>(null)
const recursive = ref(false)
const discardOpen = ref(false)
const pendingAction = ref<(() => void) | null>(null)

const treeRows = computed<TreeRow[]>(() => {
  const rows: TreeRow[] = []
  const walk = (path: string, depth: number): void => {
    const nodes = tree.value[path] ?? []
    for (const node of nodes) {
      rows.push({ node, depth })
      if (node.is_directory && expanded.value.has(node.path)) walk(node.path, depth + 1)
    }
  }
  walk('/', 0)
  return rows
})

const breadcrumbs = computed(() => {
  const parts = currentPath.value.split('/').filter(Boolean)
  const out: { label: string; path: string }[] = [{ label: '/', path: '/' }]
  let path = ''
  for (const part of parts) {
    path += `/${part}`
    out.push({ label: part, path })
  }
  return out
})

const language = computed(() => editorLanguage(selectedNode.value))
const textRead = computed(() => (read.value?.kind === 'text' ? read.value : null))
const binaryRead = computed(() =>
  read.value && read.value.kind !== 'text' && 'base64' in read.value ? read.value : null,
)
const tooLarge = computed(() =>
  read.value && read.value.kind !== 'text' && 'too_large' in read.value ? read.value : null,
)
const canDownload = computed(
  () => binaryRead.value !== null || (textRead.value !== null && !textRead.value?.truncated),
)
const canDelete = computed(() => Boolean(selectedNode.value?.removable))
const editorReadonly = computed(
  () => !selectedNode.value || !selectedNode.value.writable || Boolean(textRead.value?.truncated),
)

onMounted(() => {
  void refresh()
})
watch(() => props.refreshTick, () => void refresh())

async function refresh(): Promise<void> {
  loading.value = true
  error.value = ''
  try {
    await loadDir(currentPath.value, true)
  } catch (exc) {
    error.value = exc instanceof Error ? exc.message : String(exc)
  } finally {
    loading.value = false
  }
}

async function loadDir(path: string, activate = false): Promise<NodeInfo[]> {
  const payload = await props.rpc<{ nodes?: NodeInfo[] }>('vfs.list', { path })
  const nodes = Array.isArray(payload.nodes) ? payload.nodes : []
  tree.value = { ...tree.value, [path]: nodes }
  expanded.value = new Set(expanded.value).add(path)
  if (activate) {
    currentPath.value = path
    currentNodes.value = nodes
  }
  return nodes
}

function guardDirty(afterDiscard: () => void): boolean {
  if (!dirty.value) return true
  pendingAction.value = afterDiscard
  discardOpen.value = true
  return false
}

function discardAndContinue(): void {
  dirty.value = false
  discardOpen.value = false
  const action = pendingAction.value
  pendingAction.value = null
  action?.()
}

function cancelDiscard(): void {
  discardOpen.value = false
  pendingAction.value = null
}

async function openDir(path: string): Promise<void> {
  if (path !== currentPath.value && !guardDirty(() => void openDir(path))) return
  error.value = ''
  selectedNode.value = null
  read.value = null
  try {
    await loadDir(path, true)
  } catch (exc) {
    error.value = exc instanceof Error ? exc.message : String(exc)
  }
}

async function toggleDir(node: NodeInfo): Promise<void> {
  if (!node.is_directory) return
  const next = new Set(expanded.value)
  if (next.has(node.path)) next.delete(node.path)
  else {
    next.add(node.path)
    if (!tree.value[node.path]) {
      try {
        await loadDir(node.path)
      } catch (exc) {
        error.value = exc instanceof Error ? exc.message : String(exc)
      }
    }
  }
  expanded.value = next
}

async function openNode(node: NodeInfo): Promise<void> {
  if (node.path !== selectedNode.value?.path && !guardDirty(() => void openNode(node))) return
  selectedNode.value = node
  if (node.is_directory) {
    await openDir(node.path)
    return
  }
  await readFile(node)
}

async function readFile(node: NodeInfo): Promise<void> {
  error.value = ''
  dirty.value = false
  try {
    read.value = null
    read.value = await props.rpc<ReadResult>('vfs.read', { path: node.path })
    if (read.value.kind === 'text') editorText.value = read.value.text
    else editorText.value = ''
  } catch (exc) {
    error.value = exc instanceof Error ? exc.message : String(exc)
  }
}

async function save(): Promise<void> {
  if (!selectedNode.value || editorReadonly.value) return
  try {
    await props.rpc('vfs.write', { path: selectedNode.value.path, text: editorText.value })
    dirty.value = false
    await loadDir(currentPath.value, true)
    await readFile(selectedNode.value)
  } catch (exc) {
    error.value = exc instanceof Error ? exc.message : String(exc)
  }
}

function startCreate(mode: 'file' | 'dir'): void {
  createMode.value = mode
  createName.value = ''
}

async function submitCreate(): Promise<void> {
  const name = createName.value.trim().replace(/^\/+/, '')
  const mode = createMode.value
  if (!name || !mode) return
  const path = joinPath(currentPath.value, name)
  try {
    if (mode === 'file') await props.rpc('vfs.write', { path, text: '' })
    else await props.rpc('vfs.mkdir', { path })
    createMode.value = null
    createName.value = ''
    await loadDir(currentPath.value, true)
    if (mode === 'file') {
      const node = currentNodes.value.find((item) => item.path === path)
      if (node) await openNode(node)
    }
  } catch (exc) {
    error.value = exc instanceof Error ? exc.message : String(exc)
  }
}

function askRemove(node: NodeInfo): void {
  removeTarget.value = node
  recursive.value = false
}

async function confirmRemove(): Promise<void> {
  const node = removeTarget.value
  if (!node) return
  try {
    const result = await props.rpc<{ ok: boolean; message: string }>('vfs.remove', {
      path: node.path,
      recursive: recursive.value,
    })
    if (!result.ok) {
      error.value = result.message || '删除失败'
    } else {
      removeTarget.value = null
      selectedNode.value = null
      read.value = null
      await loadDir(currentPath.value, true)
    }
  } catch (exc) {
    error.value = exc instanceof Error ? exc.message : String(exc)
  }
}

async function find(): Promise<void> {
  error.value = ''
  try {
    const payload = await props.rpc<{ paths?: string[] }>('vfs.find', {
      pattern: findPattern.value,
      root: findRoot.value || currentPath.value,
    })
    findResults.value = Array.isArray(payload.paths) ? payload.paths : []
    findOpen.value = true
  } catch (exc) {
    error.value = exc instanceof Error ? exc.message : String(exc)
  }
}

async function openPath(path: string): Promise<void> {
  if (!guardDirty(() => void openPath(path))) return
  try {
    const payload = await props.rpc<{ node: NodeInfo }>('vfs.stat', { path })
    await openDir(parentPath(path))
    selectedNode.value = payload.node
    if (payload.node.is_directory) await openDir(path)
    else await readFile(payload.node)
  } catch (exc) {
    error.value = exc instanceof Error ? exc.message : String(exc)
  }
}

function download(): void {
  if (!selectedNode.value) return
  const text = textRead.value
  if (text && !text.truncated) {
    downloadText(text.text, selectedNode.value.name)
    return
  }
  const payload = binaryRead.value
  if (!payload) return
  downloadBase64(payload.base64, payload.mime, selectedNode.value.name)
}

function icon(node: NodeInfo): string {
  if (node.is_mount_point) return '◈'
  if (node.is_symbolic) return '◇'
  if (node.is_directory) return '▸'
  if (node.content_kind === 'image') return '▧'
  if (node.content_kind === 'binary') return '▦'
  return '·'
}

function typeOf(node: NodeInfo): string {
  if (node.is_directory) return node.is_mount_point ? 'mount' : 'dir'
  return node.content_kind ?? 'file'
}
</script>

<template>
  <div v-if="error" class="banner error" style="margin-bottom: 8px">{{ error }}</div>
  <div class="vfs-layout">
    <aside class="vfs-tree">
      <EmptyState v-if="treeRows.length === 0" title="VFS 为空" :hint="loading ? '加载中…' : '刷新后再试。'" />
      <div
        v-for="row in treeRows"
        :key="row.node.path"
        class="tree-row"
        :class="{ active: selectedNode?.path === row.node.path || currentPath === row.node.path }"
        :style="{ paddingLeft: `${6 + row.depth * 14}px` }"
        :title="row.node.description || row.node.path"
        @click="openNode(row.node)"
      >
        <span class="twist" @click.stop="toggleDir(row.node)">{{ row.node.is_directory ? (expanded.has(row.node.path) ? '▾' : '▸') : '' }}</span>
        <span class="icon">{{ icon(row.node) }}</span>
        <span class="name">{{ row.node.name }}</span>
        <span v-if="row.node.readonly" class="ro">只读</span>
      </div>
    </aside>

    <section class="vfs-main">
      <div class="vfs-toolbar">
        <div class="breadcrumb">
          <template v-for="(crumb, index) in breadcrumbs" :key="crumb.path">
            <span v-if="index > 0">/</span>
            <button type="button" @click="openDir(crumb.path)">{{ crumb.label }}</button>
          </template>
        </div>
        <span class="spacer" />
        <button type="button" class="btn btn-ghost btn-sm" @click="startCreate('file')">新建文件</button>
        <button type="button" class="btn btn-ghost btn-sm" @click="startCreate('dir')">新建目录</button>
        <button type="button" class="btn btn-danger btn-sm" :disabled="!canDelete" @click="selectedNode && askRemove(selectedNode)">删除</button>
        <button type="button" class="btn btn-ghost btn-sm" :disabled="!canDownload" @click="download">下载</button>
        <button type="button" class="btn btn-ghost btn-sm" @click="findOpen = !findOpen">查找</button>
      </div>

      <div v-if="createMode" class="vfs-create">
        <span class="small muted">{{ createMode === 'file' ? '新文件' : '新目录' }}（相对当前目录）</span>
        <input v-model="createName" class="input" style="flex: 1" placeholder="name 或 path/to/name" @keyup.enter="submitCreate" />
        <button type="button" class="btn btn-primary btn-sm" @click="submitCreate">创建</button>
        <button type="button" class="btn btn-ghost btn-sm" @click="createMode = null">取消</button>
      </div>

      <div v-if="findOpen" class="vfs-create" style="flex-wrap: wrap">
        <input v-model="findPattern" class="input" style="width: 150px" placeholder="glob" />
        <input v-model="findRoot" class="input" style="width: 160px" placeholder="root" />
        <button type="button" class="btn btn-secondary btn-sm" @click="find">查找</button>
        <span class="small muted">{{ findResults.length }} 个结果</span>
        <button type="button" class="btn btn-ghost btn-sm" @click="findOpen = false">关闭</button>
        <div v-if="findResults.length" style="width: 100%; display: flex; flex-wrap: wrap; gap: 4px">
          <button v-for="path in findResults" :key="path" type="button" class="btn btn-ghost btn-sm mono" @click="openPath(path)">{{ path }}</button>
        </div>
      </div>

      <div class="vfs-body">
        <table class="file-table">
          <thead><tr><th>名称</th><th>类型</th><th>大小</th><th>权限</th><th>说明</th></tr></thead>
          <tbody>
            <tr
              v-for="node in currentNodes"
              :key="node.path"
              :class="{ active: selectedNode?.path === node.path }"
              @click="openNode(node)"
            >
              <td><span class="name-cell"><span>{{ icon(node) }}</span>{{ node.name }}</span></td>
              <td>{{ typeOf(node) }}</td>
              <td class="size">{{ formatSize(node.size) }}</td>
              <td class="size">{{ node.readonly ? '只读' : node.writable ? '可写' : '—' }}</td>
              <td class="description" :title="node.description">{{ node.description || '—' }}</td>
            </tr>
          </tbody>
        </table>
        <EmptyState v-if="currentNodes.length === 0" title="空目录" hint="可以用上方按钮新建文件/目录。" />

        <div v-if="selectedNode && read" class="vfs-editor">
          <div class="vfs-editor-head">
            <span class="mono">{{ selectedNode.path }}</span>
            <span v-if="selectedNode.description" class="small muted description-text" :title="selectedNode.description">{{ selectedNode.description }}</span>
            <span class="badge badge-muted">{{ read.kind }}</span>
            <span v-if="textRead?.truncated" class="badge badge-warn">已截断，只读</span>
            <span v-if="dirty" class="badge badge-warn">未保存</span>
            <span class="spacer" />
            <button v-if="textRead && !editorReadonly" type="button" class="btn btn-primary btn-sm" @click="save">保存</button>
            <button v-if="textRead && !editorReadonly" type="button" class="btn btn-ghost btn-sm" @click="readFile(selectedNode)">还原</button>
          </div>
          <div v-if="textRead" class="vfs-editor-body">
            <CodeEditor v-model="editorText" :language="language" :readonly="editorReadonly" @update:model-value="dirty = true" @save="save" />
          </div>
          <div v-else-if="binaryRead" class="vfs-preview">
            <img v-if="binaryRead.kind === 'image'" :src="`data:${binaryRead.mime};base64,${binaryRead.base64}`" :alt="selectedNode.name" />
            <span class="mono small">{{ binaryRead.mime }} · {{ formatSize(binaryRead.size) }}</span>
            <button type="button" class="btn btn-ghost" @click="download">下载</button>
          </div>
          <div v-else-if="tooLarge" class="vfs-preview">
            <strong>文件过大，未内联</strong>
            <span class="small muted">{{ tooLarge.mime }} · {{ formatSize(tooLarge.size) }}</span>
          </div>
        </div>
        <EmptyState v-else-if="selectedNode && selectedNode.is_directory" title="目录已选中" hint="点击文件查看/编辑内容。" />
      </div>
    </section>
  </div>

  <ConfirmDialog
    :open="discardOpen"
    title="未保存的修改"
    :message="`${selectedNode?.path ?? '当前文件'} 有未保存的修改，确定放弃并切换？`"
    confirm-text="放弃并切换"
    danger
    @cancel="cancelDiscard"
    @confirm="discardAndContinue"
  />

  <ConfirmDialog
    :open="removeTarget !== null"
    title="删除节点"
    :message="removeTarget ? `确定删除 ${removeTarget.path}？` : ''"
    confirm-text="删除"
    danger
    @cancel="removeTarget = null"
    @confirm="confirmRemove"
  >
    <label v-if="removeTarget?.is_directory" class="check" style="margin-top: 10px">
      <input v-model="recursive" type="checkbox" />递归删除目录内容
    </label>
  </ConfirmDialog>
</template>
