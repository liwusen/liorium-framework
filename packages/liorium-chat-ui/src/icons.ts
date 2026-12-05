/** 内联 SVG 图标（与 Faust ui-icons 同形状，省掉 sprite 依赖）。 */

const svg = (body: string, extra = ''): string =>
  `<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.7" ` +
  `stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"${extra}>${body}</svg>`

/** Faust composer 图标：20×20、路径原样（styles.css 的 .composer-icon 决定描边）。 */
const composerSvg = (path: string): string =>
  `<svg class="composer-icon" viewBox="0 0 20 20" aria-hidden="true" focusable="false">` +
  `<path d="${path}" /></svg>`

export const ICONS: Record<string, string> = {
  mic: svg(
    '<path d="M12 3.2a2.8 2.8 0 0 1 2.8 2.8v5.2a2.8 2.8 0 1 1-5.6 0V6A2.8 2.8 0 0 1 12 3.2Z"/>' +
      '<path d="M5.8 11.2a6.2 6.2 0 0 0 12.4 0"/><path d="M12 17.4V21"/><path d="M9.2 21h5.6"/>',
  ),
  chat: svg('<path d="M20 6.5a2 2 0 0 0-2-2H6a2 2 0 0 0-2 2v13l4.5-3.5H18a2 2 0 0 0 2-2Z"/>'),
  speaker: svg(
    '<path d="M4 9.5h3L11.5 6v12L7 14.5H4z"/>' +
      '<path d="M15.5 9.2a4.2 4.2 0 0 1 0 5.6M18.2 6.6a7.6 7.6 0 0 1 0 10.8"/>',
  ),
  wave: svg('<path d="M4 10v4M8 7.5v9M12 5v14M16 8.5v7M20 10.5v3"/>'),
  stop: svg('<rect x="6.5" y="6.5" width="11" height="11" rx="2.2"/>'),
  spark: svg(
    '<path d="M12 3.5l1.8 4.9 4.9 1.8-4.9 1.8L12 16.9l-1.8-4.9L5.3 10.2l4.9-1.8L12 3.5Z"/>' +
      '<path d="M18.5 15.5l.7 1.9 1.9.7-1.9.7-.7 1.9-.7-1.9-1.9-.7 1.9-.7.7-1.9Z"/>',
  ),
  model: svg(
    '<path d="M12 3 4 7v10l8 4 8-4V7z"/><path d="M4 7l8 4 8-4"/><path d="M12 11v10"/>',
  ),
  ptt: svg('<path d="M12 4v10"/><path d="m8 10 4 4 4-4"/><path d="M5 20h14"/>'),
  plus: composerSvg('M10 4.4v11.2M4.4 10h11.2'),
  send: composerSvg('M10 15.6V4.4M4.8 9.6 10 4.4l5.2 5.2'),
  close: svg('<path d="M6.5 6.5l11 11M17.5 6.5l-11 11"/>'),
  image: svg(
    '<rect x="3.5" y="4.5" width="17" height="15" rx="2"/><circle cx="9" cy="9" r="1.5"/>' +
      '<path d="M4.5 17l4.8-4.5 3.2 3 2.4-2.2 4.6 4.2"/>',
  ),
  doc: svg(
    '<path d="M6.5 3.5h8l3 3v14h-11z"/>' +
      '<path d="M9.5 9.5h5M9.5 12.5h5M9.5 15.5h3"/>',
  ),
  clock: svg('<circle cx="12" cy="12" r="9"/><path d="M12 7v5l3 2"/>'),
}

export function iconSvg(name: string | undefined): string {
  if (!name) return ''
  return ICONS[name] ?? ''
}
