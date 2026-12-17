import { flushPromises, mount } from '@vue/test-utils'
import { describe, expect, it } from 'vitest'
import StreamPanel from '../src/panels/StreamPanel.vue'
import {
  formatDuration,
  formatTimecode,
  streamInputEvents,
  streamWatchIdFromInput,
  timelineBlocks,
  type StreamDetail,
  type StreamOverview,
  type StreamSegment,
  type StreamSegmentIndex,
} from '../src/stores/stream'
import type { EventFrame, ReadResult } from '../src/types'

const TINY_PNG = 'iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mP8z8BQDwAEhQGAhKmMIQAAAABJRU5ErkJggg=='

const segment: StreamSegment = {
  segment_id: 's-1',
  vfs: 'stream://watches/w-1/segments/s-1',
  metadata_uri: 'stream://watches/w-1/segments/s-1/metadata.json',
  start_ms: 1_000,
  end_ms: 4_000,
  duration_ms: 3_000,
  timeline: { start_ms: 1_000, end_ms: 4_000 },
  config: { analysis_fps: 2 },
  processing: { mode: 'realtime' },
  acoustics: { speech_ratio: 0.7, rms_dbfs: -21.4 },
  asr: [
    { index: 0, start_ms: 1_200, end_ms: 2_400, status: 'done', text: '你好' },
  ],
  asr_text: '[1200-2400ms] 你好',
  contact_sheet_uri: 'stream://watches/w-1/segments/s-1/contact_sheet.webp',
  summary_uri: 'stream://watches/w-1/segments/s-1/summary.md',
  frames: [
    {
      timestamp_ms: 1_500,
      file: 'frames/0001.webp',
      uri: 'stream://watches/w-1/segments/s-1/frames/0001.webp',
      full_resolution_uri: 'stream://watches/w-1/segments/s-1/full_resolution/0001.png',
      width: 320,
      height: 180,
      score: 0.8,
    },
  ],
  degraded: [],
  missing: [],
  drops: {},
}

const segmentIndex: StreamSegmentIndex = {
  segment_id: 's-1',
  vfs: 'stream://watches/w-1/segments/s-1',
  metadata_uri: 'stream://watches/w-1/segments/s-1/metadata.json',
  start_ms: 1_000,
  end_ms: 4_000,
  duration_ms: 3_000,
  frame_count: 1,
  full_resolution_count: 1,
  degraded: [],
  missing: [],
}

const overview: StreamOverview = {
  available: true,
  root: '/stream',
  watches: [
    {
      watch_id: 'w-1',
      state: 'running',
      source: 'screen://0',
      profile: 'screen',
      config_fingerprint: 'fp',
      created_at: '2026-12-11T10:00:00',
      updated_at: '2026-12-11T10:01:00',
      segment_count: 1,
      last_segment_id: 's-1',
      queue_depth: 0,
      asr_status: 'done',
      error: null,
      degraded_reasons: [],
      missing: [],
      vfs: 'stream://watches/w-1/',
      delivery: { pushed: 1 },
      source_info: { uri: 'screen://0' },
      events: [{ name: 'source.ready', data: { fps: 10 }, at: '10:00:01' }],
    },
  ],
  results: [],
  profiles: ['screen'],
  counts: { watches: 1, results: 0 },
}

const detail: StreamDetail = {
  available: true,
  kind: 'watch',
  id: 'w-1',
  status: overview.watches[0]!,
  segments: [segmentIndex],
  segment_total: 1,
  config: segment.config,
  profiles: overview.profiles,
  summary: '',
}

const frames: EventFrame[] = [
  {
    seq: 1,
    ts: 1_700_000_000_000,
    event: { type: 'input', id: 'stream:w-1:s-1', state: 'accepted' },
  },
]

describe('stream helpers', () => {
  it('formats timecode and duration with a stable clock shape', () => {
    expect(formatTimecode(65_432)).toBe('01:05.432')
    expect(formatTimecode(3_723_000, false)).toBe('1:02:03')
    expect(formatDuration(1_500)).toBe('1.5s')
    expect(formatDuration(90_000)).toBe('01:30')
  })

  it('lays out proportional segment blocks', () => {
    const blocks = timelineBlocks([
      { ...segment, segment_id: 'a', start_ms: 0, end_ms: 1_000 },
      { ...segment, segment_id: 'b', start_ms: 1_000, end_ms: 3_000 },
    ])
    expect(blocks.map((block) => block.segment.segment_id)).toEqual(['a', 'b'])
    expect(blocks[0]?.left).toBe(0)
    expect(blocks[0]?.width).toBeCloseTo(33.33, 1)
    expect(blocks[1]?.left).toBeCloseTo(33.33, 1)
    expect(blocks[1]?.width).toBeCloseTo(66.67, 1)
  })

  it('extracts stream input lifecycle frames without ASR compensation ids', () => {
    expect(streamWatchIdFromInput('stream:w-1:s-1')).toBe('w-1')
    expect(streamWatchIdFromInput('stream:asr:w-1:s-1:1')).toBeNull()
    const events = streamInputEvents(frames)
    expect(events).toHaveLength(1)
    expect(events[0]?.watchId).toBe('w-1')
    expect(events[0]?.state).toBe('accepted')
  })
})

describe('StreamPanel', () => {
  function makeRpc(calls: { action: string; params: Record<string, unknown> }[]) {
    return async <T,>(action: string, params: Record<string, unknown> = {}): Promise<T> => {
      calls.push({ action, params })
      if (action === 'stream.overview') return overview as T
      if (action === 'stream.detail') return detail as T
      if (action === 'stream.segment') return { segment } as T
      if (action === 'vfs.read') {
        return { kind: 'image', mime: 'image/webp', base64: TINY_PNG, size: 68 } satisfies ReadResult as T
      }
      return {} as T
    }
  }

  it('loads overview, a lightweight timeline and one segment on demand', async () => {
    const calls: { action: string; params: Record<string, unknown> }[] = []
    const wrapper = mount(StreamPanel, {
      props: { rpc: makeRpc(calls), refreshTick: 0, frames, active: true },
    })
    await flushPromises()
    await flushPromises()
    await flushPromises()

    expect(calls.map((call) => call.action)).toContain('stream.overview')
    expect(calls.map((call) => call.action)).toContain('stream.detail')
    expect(calls.map((call) => call.action)).toContain('stream.segment')
    expect(calls.map((call) => call.action)).toContain('vfs.read')
    expect(wrapper.text()).toContain('w-1')
    expect(wrapper.text()).toContain('LIVE WATCH')
    expect(wrapper.text()).toContain('你好')
    expect(wrapper.text()).toContain('accepted')
    expect(wrapper.text()).toContain('原图')
    expect(wrapper.find('.stream-monitor-media img').attributes('src')).toContain('data:image/webp;base64,')
    wrapper.unmount()
  })

  it('loads full-resolution only on demand and evicts it when leaving the view', async () => {
    const readUris: string[] = []
    const calls: { action: string; params: Record<string, unknown> }[] = []
    const rpc = async <T,>(action: string, params: Record<string, unknown> = {}): Promise<T> => {
      calls.push({ action, params })
      if (action === 'stream.overview') return overview as T
      if (action === 'stream.detail') return detail as T
      if (action === 'stream.segment') return { segment } as T
      if (action === 'vfs.read') {
        readUris.push(String(params.path))
        return { kind: 'image', mime: 'image/webp', base64: TINY_PNG, size: 68 } satisfies ReadResult as T
      }
      return {} as T
    }
    const wrapper = mount(StreamPanel, {
      props: { rpc, refreshTick: 0, frames, active: true },
    })
    await flushPromises()
    await flushPromises()
    await flushPromises()

    const fullUri = segment.frames[0]!.full_resolution_uri!
    expect(readUris).not.toContain(fullUri)
    const modes = wrapper.findAll('.stream-view-switch button')
    await modes.find((button) => button.text() === '原图')!.trigger('click')
    await flushPromises()
    await flushPromises()
    expect(readUris).toContain(fullUri)
    expect(wrapper.find('.stream-monitor-media img').attributes('src')).toContain('data:image/webp;base64,')

    await modes.find((button) => button.text() === '拼图')!.trigger('click')
    await flushPromises()
    await modes.find((button) => button.text() === '原图')!.trigger('click')
    await flushPromises()
    await flushPromises()
    expect(readUris.filter((uri) => uri === fullUri)).toHaveLength(2)
    wrapper.unmount()
  })

  it('does not fetch images for unselected segments in a long timeline', async () => {
    const segment2: StreamSegment = {
      ...segment,
      segment_id: 's-2',
      vfs: 'stream://watches/w-1/segments/s-2',
      metadata_uri: 'stream://watches/w-1/segments/s-2/metadata.json',
      start_ms: 4_000,
      end_ms: 7_000,
      contact_sheet_uri: 'stream://watches/w-1/segments/s-2/contact_sheet.webp',
      summary_uri: 'stream://watches/w-1/segments/s-2/summary.md',
      frames: [
        {
          ...segment.frames[0]!,
          uri: 'stream://watches/w-1/segments/s-2/frames/0002.webp',
          full_resolution_uri:
            'stream://watches/w-1/segments/s-2/full_resolution/0002.png',
        },
      ],
    }
    const index2: StreamSegmentIndex = {
      ...segmentIndex,
      segment_id: 's-2',
      vfs: 'stream://watches/w-1/segments/s-2',
      metadata_uri: 'stream://watches/w-1/segments/s-2/metadata.json',
      start_ms: 4_000,
      end_ms: 7_000,
    }
    const longDetail: StreamDetail = {
      ...detail,
      segments: [segmentIndex, index2],
      segment_total: 2,
    }
    const readUris: string[] = []
    const rpc = async <T,>(action: string, params: Record<string, unknown> = {}): Promise<T> => {
      if (action === 'stream.overview') return overview as T
      if (action === 'stream.detail') return longDetail as T
      if (action === 'stream.segment') {
        return { segment: params.segment_id === 's-2' ? segment2 : segment } as T
      }
      if (action === 'vfs.read') {
        readUris.push(String(params.path))
        return { kind: 'image', mime: 'image/webp', base64: TINY_PNG, size: 68 } satisfies ReadResult as T
      }
      return {} as T
    }
    const wrapper = mount(StreamPanel, {
      props: { rpc, refreshTick: 0, frames, active: true },
    })
    await flushPromises()
    await flushPromises()
    await flushPromises()

    expect(readUris.some((uri) => uri.includes('/segments/s-2/'))).toBe(true)
    expect(readUris.some((uri) => uri.includes('/segments/s-1/'))).toBe(false)
    expect(readUris.some((uri) => uri.includes('/full_resolution/'))).toBe(false)
    wrapper.unmount()
  })
})
