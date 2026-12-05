// liorium-speech-web：浏览器语音交互（TTS 分块/并发合成/顺序播放 + 麦克风/VAD/ASR）。
export {
  TtsSplitter,
  createChunker,
  demoSplit,
  extractCompletedSentences,
  tokenLength,
} from './splitter';
export type { SentenceScan, TtsChunk, TtsChunker } from './splitter';

export { createTtsQueue } from './tts-queue';
export type {
  TtsPlayerPort,
  TtsQueue,
  TtsQueueErrorInfo,
  TtsQueueOptions,
} from './tts-queue';

export { createAudioPlayer } from './audio';
export type {
  AudioChunkMeta,
  AudioPlayer,
  AudioPlayerOptions,
  PlayResult,
} from './audio';

export {
  DEFAULT_VAD_CONFIG,
  createMicCapture,
  encodeWav,
  resampleFloat32,
} from './mic';
export type {
  MicCapture,
  MicCaptureOptions,
  MicState,
  VadConfig,
  VadConnectionState,
} from './mic';

export {
  createSpeechController,
  setVueLifecycleHooks,
  useSpeech,
} from './core';
export type {
  SpeechChunkInfo,
  SpeechController,
  SpeechControllerOptions,
  SpeechEndpoints,
  SpeechState,
  SpeechVadOptions,
  UseSpeechOptions,
  VueLifecycleHooks,
} from './core';

export {
  createMotionTokenExtractor,
  extractMotions,
  stripMotionTokens,
} from './motions';
export type { MotionExtractResult, MotionToken, MotionTokenExtractor } from './motions';
