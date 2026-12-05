// `<{MotionName}>` / `<{EXPRESSION:Name}>` 动作 token 的解析与剥离。
// 只做 cue 提取：动作由 avatar-render 根据 onChunkStart 里的 motions 触发。

/** 动作 token 在可见文本流中的位置。 */
export interface MotionToken {
  motion: string;
  /** 相对于可见文本流起点的字符偏移，用于把 token 分配给对应 chunk。 */
  pos: number;
}

export interface MotionExtractResult {
  /** 去掉动作 token 后的可见文本。 */
  visible: string;
  tokens: MotionToken[];
}

export interface MotionTokenExtractor {
  /** 喂入一段 delta，返回可见文本与新收集到的 token。 */
  feed(delta: string): MotionExtractResult;
  /** 结束回合：丢弃未闭合的 token 前缀，返回剩余内容（恒为空串）。 */
  flush(): string;
  /** 已产出的可见文本总长度。 */
  readonly visibleLength: number;
}

const OPEN = '<{';
const CLOSE = '}>';

/** 去掉文本中的动作 token。 */
export function stripMotionTokens(text: string): string {
  return String(text || '').replace(/<\{[^}]*\}>/g, '');
}

/** 一次性提取文本中的动作名（不含偏移）。 */
export function extractMotions(text: string): string[] {
  const out: string[] = [];
  const re = /<\{([^}]*)\}>/g;
  let m: RegExpExecArray | null;
  while ((m = re.exec(String(text || ''))) !== null) {
    const name = (m[1] || '').trim();
    if (name && !/\s/.test(name)) out.push(name);
  }
  return out;
}

/**
 * 跨 delta 的增量 token 解析器：支持 `'<'` 与 `'{Flick}>'` 分两次到达。
 * 未闭合的 `<{...` 前缀和结尾孤立 `<` 会留到下一次 feed；flush 时丢弃。
 */
export function createMotionTokenExtractor(): MotionTokenExtractor {
  let buffer = '';
  let visibleLength = 0;

  return {
    get visibleLength() {
      return visibleLength;
    },
    feed(delta: string): MotionExtractResult {
      const combined = buffer + String(delta || '');
      buffer = '';
      let visible = '';
      const tokens: MotionToken[] = [];
      let cursor = 0;
      while (cursor < combined.length) {
        const start = combined.indexOf(OPEN, cursor);
        if (start === -1) {
          // 结尾孤立 '<' 可能是下一个 delta 中 '<{' 的开头
          if (combined.endsWith('<')) {
            visible += combined.slice(cursor, combined.length - 1);
            buffer = '<';
          } else {
            visible += combined.slice(cursor);
          }
          visibleLength += visible.length;
          return { visible, tokens };
        }
        visible += combined.slice(cursor, start);
        const end = combined.indexOf(CLOSE, start + OPEN.length);
        if (end === -1) {
          // 已出现 '<{' 但未闭合：留待下一次
          buffer = combined.slice(start);
          visibleLength += visible.length;
          return { visible, tokens };
        }
        const name = combined.slice(start + OPEN.length, end).trim();
        if (name && !/\s/.test(name)) {
          tokens.push({ motion: name, pos: visibleLength + visible.length });
        }
        cursor = end + CLOSE.length;
      }
      visibleLength += visible.length;
      return { visible, tokens };
    },
    flush(): string {
      buffer = '';
      return '';
    },
  };
}
