/** 指针拖动工具：气泡 / 快捷栏 / 输入栏共用。 */
import type { Point } from './types'

export interface DragOptions {
  /** 是否从该事件目标开始拖动（默认总是允许）。 */
  shouldStart?: (target: HTMLElement) => boolean
  onStart?: () => void
  onMove: (delta: Point, event: PointerEvent) => void
  onEnd: (delta: Point) => void
}

/**
 * 绑定指针拖动；返回解绑函数。
 *
 * 用 `setPointerCapture` 保证拖出元素后仍收到 move/up；`touch-action: none` 由
 * 样式负责（快捷栏/输入栏在 CSS 里已设）。
 */
export function attachDrag(element: HTMLElement, options: DragOptions): () => void {
  let active = false
  let lastX = 0
  let lastY = 0
  let delta: Point = { x: 0, y: 0 }

  const onPointerDown = (event: PointerEvent): void => {
    if (active || event.button !== 0) return
    const target = event.target as HTMLElement | null
    if (target && options.shouldStart && !options.shouldStart(target)) return
    active = true
    lastX = event.clientX
    lastY = event.clientY
    delta = { x: 0, y: 0 }
    element.setPointerCapture?.(event.pointerId)
    element.classList.add('is-dragging')
    options.onStart?.()
    event.preventDefault()
  }

  const onPointerMove = (event: PointerEvent): void => {
    if (!active) return
    const dx = event.clientX - lastX
    const dy = event.clientY - lastY
    if (dx === 0 && dy === 0) return
    lastX = event.clientX
    lastY = event.clientY
    delta = { x: delta.x + dx, y: delta.y + dy }
    options.onMove({ x: dx, y: dy }, event)
  }

  const finish = (): void => {
    if (!active) return
    active = false
    element.classList.remove('is-dragging')
    options.onEnd({ ...delta })
  }

  const onPointerUp = (): void => finish()
  const onPointerCancel = (): void => finish()

  element.addEventListener('pointerdown', onPointerDown)
  element.addEventListener('pointermove', onPointerMove)
  element.addEventListener('pointerup', onPointerUp)
  element.addEventListener('pointercancel', onPointerCancel)

  return () => {
    finish()
    element.removeEventListener('pointerdown', onPointerDown)
    element.removeEventListener('pointermove', onPointerMove)
    element.removeEventListener('pointerup', onPointerUp)
    element.removeEventListener('pointercancel', onPointerCancel)
  }
}
