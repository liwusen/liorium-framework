// TTS 队列：乱序完成、失败跳过、abort 清空、endTurn 吐尾、动作 token 归属。
import { describe, expect, it, vi } from 'vitest';
import { createTtsQueue, type TtsPlayerPort } from '../src/tts-queue';
import type { AudioChunkMeta, PlayResult } from '../src/audio';
import { deferred } from '../src/deferred';

interface FakeResponse {
  ok: boolean;
  status: number;
  arrayBuffer(): Promise<ArrayBuffer>;
  text(): Promise<string>;
}

function okResponse(bytes = 4): FakeResponse {
  return {
    ok: true,
    status: 200,
    arrayBuffer: async () => new Uint8Array(bytes).buffer,
    text: async () => '',
  };
}

function failResponse(status: number): FakeResponse {
  return {
    ok: false,
    status,
    arrayBuffer: async () => new ArrayBuffer(0),
    text: async () => 'boom',
  };
}

interface PendingFetch {
  resolve(response: FakeResponse): void;
  reject(error: Error): void;
}

function createFetcher() {
  const pending = new Map<string, PendingFetch>();
  const bodies: string[] = [];
  const fetcher = ((input: RequestInfo | URL, init?: RequestInit) => {
    expect(String(input)).toBe('/tts');
    const body = JSON.parse(String(init?.body)) as { text: string; lang: string };
    bodies.push(body.text);
    const { promise, resolve, reject } = deferred<FakeResponse>();
    pending.set(body.text, { resolve, reject });
    return promise;
  }) as unknown as typeof fetch;
  return { fetcher, pending, bodies };
}

interface FakePlayer extends TtsPlayerPort {
  played: AudioChunkMeta[];
  aborts: number;
}

function createPlayer(): FakePlayer {
  const player: FakePlayer = {
    played: [],
    aborts: 0,
    play: async (_buffer: ArrayBuffer, meta: AudioChunkMeta = {}): Promise<PlayResult> => {
      player.played.push(meta);
      return 'ended';
    },
    abort() {
      player.aborts += 1;
    },
  };
  return player;
}

function textOf(meta: AudioChunkMeta | undefined): string {
  return meta?.text ?? '';
}

const THREE_SENTENCES = '一二三四五六七八九十。甲乙丙丁戊己庚辛壬癸。子丑寅卯辰巳午未申酉。';

describe('createTtsQueue', () => {
  it('并发合成乱序完成仍按序播放', async () => {
    const { fetcher, pending, bodies } = createFetcher();
    const player = createPlayer();
    const queue = createTtsQueue({
      endpoint: '/tts',
      lang: 'zh',
      chunkIdealTokens: 10,
      player,
      fetch: fetcher,
    });

    expect(queue.feed(THREE_SENTENCES)).toBe(THREE_SENTENCES);
    await Promise.resolve();
    expect(bodies).toHaveLength(3);

    const texts = [...bodies];
    pending.get(texts[2] as string)?.resolve(okResponse());
    pending.get(texts[0] as string)?.resolve(okResponse());
    pending.get(texts[1] as string)?.resolve(okResponse());

    await queue.endTurn();
    expect(player.played.map(textOf)).toEqual(texts);
    expect(player.played.map((m) => m.index)).toEqual([0, 1, 2]);
  });

  it('失败块跳过且不阻塞后续块', async () => {
    const { fetcher, pending, bodies } = createFetcher();
    const player = createPlayer();
    const errors: string[] = [];
    const queue = createTtsQueue({
      endpoint: '/tts',
      chunkIdealTokens: 10,
      player,
      fetch: fetcher,
      onError: (error, info) => errors.push(`${info.text}:${error.message}`),
    });

    queue.feed(THREE_SENTENCES);
    await Promise.resolve();
    const texts = [...bodies];
    pending.get(texts[0] as string)?.resolve(okResponse());
    pending.get(texts[1] as string)?.resolve(failResponse(500));
    pending.get(texts[2] as string)?.resolve(okResponse());

    await queue.endTurn();
    expect(player.played.map(textOf)).toEqual([texts[0], texts[2]]);
    expect(errors).toHaveLength(1);
    expect(errors[0]).toContain(texts[1] as string);
  });

  it('abort 清空队列、停音频，并让 endTurn 结束', async () => {
    const { fetcher, pending, bodies } = createFetcher();
    const player = createPlayer();
    const queue = createTtsQueue({
      endpoint: '/tts',
      chunkIdealTokens: 10,
      player,
      fetch: fetcher,
    });

    queue.feed(THREE_SENTENCES);
    await Promise.resolve();
    const done = queue.endTurn();
    queue.abort();
    await done;
    expect(player.aborts).toBe(1);
    expect(player.played).toHaveLength(0);

    // abort 后的块即使合成返回也不再播放
    for (const text of bodies) pending.get(text)?.resolve(okResponse());
    await Promise.resolve();
    await Promise.resolve();
    expect(player.played).toHaveLength(0);
    expect(queue.idle).toBe(true);
  });

  it('endTurn flush 无标点尾部', async () => {
    const { fetcher, pending, bodies } = createFetcher();
    const player = createPlayer();
    const queue = createTtsQueue({
      endpoint: '/tts',
      chunkIdealTokens: 30,
      player,
      fetch: fetcher,
    });

    expect(queue.feed('你好呀，今天天气不错')).toBe('你好呀，今天天气不错');
    await Promise.resolve();
    expect(bodies).toHaveLength(0);

    const done = queue.endTurn();
    await Promise.resolve();
    expect(bodies).toEqual(['你好呀，今天天气不错']);
    pending.get('你好呀，今天天气不错')?.resolve(okResponse());
    await done;
    expect(player.played.map(textOf)).toEqual(['你好呀，今天天气不错']);
  });

  it('动作 token 从文本剥离并归属到所在块', async () => {
    const { fetcher, pending, bodies } = createFetcher();
    const player = createPlayer();
    const queue = createTtsQueue({
      endpoint: '/tts',
      chunkIdealTokens: 10,
      player,
      fetch: fetcher,
    });

    // token 被 delta 切开：'<' + '{Flick}>'
    expect(queue.feed('你好。再<')).toBe('你好。再');
    expect(queue.feed('{Flick}>见。')).toBe('见。');
    const done = queue.endTurn();
    await Promise.resolve();
    expect(bodies).toEqual(['你好。再见。']);
    pending.get('你好。再见。')?.resolve(okResponse());
    await done;
    expect(player.played[0]?.motions).toEqual(['Flick']);
    expect(player.played[0]?.text).toBe('你好。再见。');
  });

  it('尾部未分配的 token 挂到最后一个块', async () => {
    const { fetcher, pending, bodies } = createFetcher();
    const player = createPlayer();
    const queue = createTtsQueue({
      endpoint: '/tts',
      chunkIdealTokens: 10,
      player,
      fetch: fetcher,
    });

    queue.feed('一句完整的话。<{EXPRESSION:Smile}>');
    await Promise.resolve();
    const done = queue.endTurn();
    await Promise.resolve();
    const text = bodies[0] as string;
    pending.get(text)?.resolve(okResponse());
    await done;
    expect(player.played[0]?.motions).toEqual(['EXPRESSION:Smile']);
  });

  it('空 delta 不产生请求', async () => {
    const { fetcher, bodies } = createFetcher();
    const player = createPlayer();
    const queue = createTtsQueue({ endpoint: '/tts', player, fetch: fetcher });
    expect(queue.feed('')).toBe('');
    expect(bodies).toHaveLength(0);
  });

  it('播放器抛错不阻塞后续块', async () => {
    const { fetcher, pending, bodies } = createFetcher();
    const played: string[] = [];
    const errors: string[] = [];
    const player: TtsPlayerPort = {
      play: async (_buffer, meta) => {
        const text = meta?.text ?? '';
        if (played.length === 0) {
          played.push(text);
          throw new Error('play failed');
        }
        played.push(text);
        return 'ended';
      },
      abort: vi.fn(),
    };
    const queue = createTtsQueue({
      endpoint: '/tts',
      chunkIdealTokens: 10,
      player,
      fetch: fetcher,
      onError: (error) => errors.push(error.message),
    });

    queue.feed(THREE_SENTENCES);
    await Promise.resolve();
    const texts = [...bodies];
    for (const text of texts) pending.get(text)?.resolve(okResponse());
    await queue.endTurn();
    expect(played).toEqual(texts);
    expect(errors).toEqual(['play failed']);
  });
});
