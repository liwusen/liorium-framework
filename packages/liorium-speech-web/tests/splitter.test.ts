// 金样：TS 版 TtsSplitter 与 faust 原 tts-splitter.js 在同输入下逐块一致。
import { describe, expect, it } from 'vitest';
import referenceSource from './fixtures/tts-splitter.reference.js?raw';
import {
  TtsSplitter,
  createChunker,
  demoSplit,
  tokenLength,
  type TtsChunk,
} from '../src/splitter';

interface ReferenceSplitter {
  tokenLength(text: string): number;
  extractCompletedSentences(buffer: string): { completed: TtsChunk[]; rest: string };
  createChunker(idealTokens?: number): { feed(delta: string): TtsChunk[]; flush(): TtsChunk[] };
  demoSplit(text: string, idealTokens?: number): string[];
}

function loadReference(): ReferenceSplitter {
  const win: Record<string, unknown> = {};
  // 经典脚本形态：IIFE 把 TtsSplitter 挂到 window 上
  new Function('window', referenceSource)(win);
  return win.TtsSplitter as unknown as ReferenceSplitter;
}

const reference = loadReference();

const TEXT_MIX =
  '你好呀。今天天气真不错，我们一起去公园散步，顺便聊聊最近的生活吧！据说周末会有短暂降雨，出门记得带伞哦。LSTM networks are widely used for sequence modeling tasks in modern deep learning systems.';
const LONG_SENTENCE =
  '这是一个很长的句子，' +
  '它用来测试超长句子的逗号切分逻辑，'.repeat(6) +
  '最后以句号结尾。';
const NO_PUNCT_TAIL =
  '第一句结束了。然后是一段没有任何标点的尾巴尾巴尾巴尾巴尾巴尾巴尾巴尾巴尾巴尾巴尾巴尾巴';
const RUNON = 'a'.repeat(400);
const MIXED_PUNCT = '短句；再来一句！还有一句？最后一行\n换行结束';
const ENGLISH_LONG =
  'This is a fairly long English sentence that should be split somewhere near the token cap because it has no punctuation at all and keeps going and going';

const CASES: { name: string; text: string }[] = [
  { name: '中英混排', text: TEXT_MIX },
  { name: '超长单句', text: LONG_SENTENCE },
  { name: '无标点尾部', text: NO_PUNCT_TAIL },
  { name: '无标点长串', text: RUNON },
  { name: '混合标点与换行', text: MIXED_PUNCT },
  { name: '英文长句', text: ENGLISH_LONG },
  { name: '单字', text: '嗯' },
  { name: '空串', text: '' },
];

const IDEALS = [10, 30, 100];
const DELTA_SIZES = [1, 3, 7, 13, 1000];

describe('TtsSplitter 与 faust 参考实现一致', () => {
  it('tokenLength 一致', () => {
    for (const { text } of CASES) {
      expect(tokenLength(text)).toBe(reference.tokenLength(text));
    }
    expect(tokenLength('abc')).toBe(1.5);
    expect(tokenLength('中文')).toBe(2);
    expect(tokenLength('，')).toBe(1);
  });

  it('extractCompletedSentences 一致', () => {
    for (const { text } of CASES) {
      expect(TtsSplitter.extractCompletedSentences(text)).toEqual(
        reference.extractCompletedSentences(text),
      );
    }
  });

  it('demoSplit 文本一致', () => {
    for (const { text } of CASES) {
      for (const ideal of IDEALS) {
        expect(demoSplit(text, ideal)).toEqual(reference.demoSplit(text, ideal));
      }
    }
  });

  it('跨 delta 喂入的块与偏移逐次一致', () => {
    for (const { name, text } of CASES) {
      for (const ideal of IDEALS) {
        for (const size of DELTA_SIZES) {
          const refChunker = reference.createChunker(ideal);
          const tsChunker = createChunker(ideal);
          let fed = '';
          for (let i = 0; i < text.length; i += size) {
            const delta = text.slice(i, i + size);
            fed += delta;
            const expected = refChunker.feed(delta);
            const actual = tsChunker.feed(delta);
            expect(actual, `${name} ideal=${ideal} size=${size} feed@${i}`).toEqual(expected);
            for (const chunk of actual) {
              expect(fed.slice(chunk.start, chunk.end)).toBe(chunk.text);
            }
          }
          expect(tsChunker.flush(), `${name} ideal=${ideal} size=${size} flush`).toEqual(
            refChunker.flush(),
          );
        }
      }
    }
  });

  it('内容守恒且块长不超过 2×ideal', () => {
    for (const text of [TEXT_MIX, LONG_SENTENCE, RUNON, ENGLISH_LONG]) {
      for (const ideal of IDEALS) {
        const chunks = demoSplit(text, ideal);
        expect(chunks.join('')).toBe(text);
        for (const chunk of chunks) {
          expect(tokenLength(chunk)).toBeLessThanOrEqual(ideal * 2 + 0.51);
        }
      }
    }
  });

  it('流式与一次性切分等价', () => {
    for (const { text } of CASES) {
      const oneShot = demoSplit(text, 30);
      const chunker = createChunker(30);
      const streamed: string[] = [];
      for (let i = 0; i < text.length; i += 5) {
        streamed.push(...chunker.feed(text.slice(i, i + 5)).map((c) => c.text));
      }
      streamed.push(...chunker.flush().map((c) => c.text));
      expect(streamed).toEqual(oneShot);
    }
  });

  it('ideal 被夹在 [10, 100]', () => {
    expect(demoSplit(TEXT_MIX, 1)).toEqual(demoSplit(TEXT_MIX, 10));
    expect(demoSplit(TEXT_MIX, 999)).toEqual(demoSplit(TEXT_MIX, 100));
    expect(demoSplit(TEXT_MIX, 0)).toEqual(demoSplit(TEXT_MIX, 30));
  });
});
