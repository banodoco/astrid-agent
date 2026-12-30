/**
 * Every browser object the engine uses, as an argument, and the real ones — in
 * one place.
 *
 * The engine (`engine.ts`) never reads a global. It is handed an
 * {@link EngineDeps}, and {@link browserDeps} is the only code in the pack that
 * names `navigator`, `MediaRecorder`, `AudioContext`, `performance`, `window`
 * and the rest. Each real default is made lazily, when it is used, so importing
 * this module in a browser without a camera, in a test, or in a build step
 * touches nothing. The types are the small parts of the DOM the engine reads,
 * so a test builds a fake of exactly that and nothing more.
 */
import type { MediaDevicesLike, StreamLike, TrackLike, TrackSettingsLike } from './audioSettings';
import type { LockManagerLike } from './captureLocks';
import type { LocalTakes } from './localTakes';
import { VOICE_SAMPLE_RATE, WORKLET_NAME, type WorkletMessage } from './voiceCapture';

/** A camera or microphone track. */
export interface MediaTrackLike extends TrackLike {
  /** Including `latency`: the input's own delay, in seconds, where the browser reports it. */
  getSettings(): TrackSettingsLike & { readonly latency?: number };
  stop(): void;
  addEventListener(type: 'ended', listener: () => void): void;
  removeEventListener(type: 'ended', listener: () => void): void;
}

export interface MediaStreamLike extends StreamLike {
  getTracks(): readonly MediaTrackLike[];
  getAudioTracks(): readonly MediaTrackLike[];
  getVideoTracks(): readonly MediaTrackLike[];
}

export interface UserMediaLike extends MediaDevicesLike {
  getUserMedia(constraints: MediaStreamConstraints): Promise<MediaStreamLike>;
}

/** A piece of a recording. `timecode` is Chromium's: media milliseconds at the start of the piece. */
export interface RecorderDataEvent {
  readonly data: Blob;
  readonly timecode?: number;
}

/** The part of `MediaRecorder` the engine drives. */
export interface MediaRecorderLike {
  readonly state: string;
  readonly mimeType?: string | null;
  readonly audioBitsPerSecond?: number | null;
  readonly videoBitsPerSecond?: number | null;
  ondataavailable: ((event: RecorderDataEvent) => void) | null;
  onerror: ((event: unknown) => void) | null;
  onstop: (() => void) | null;
  start(timesliceMs: number): void;
  stop(): void;
}

export interface MessagePortLike {
  onmessage: ((event: { readonly data: WorkletMessage }) => void) | null;
  postMessage(message: 'keep' | 'stop'): void;
}

export interface AudioNodeLike {
  connect(destination: unknown): unknown;
  disconnect(): void;
}

export interface WorkletNodeLike extends AudioNodeLike {
  readonly port: MessagePortLike;
  onprocessorerror: (() => void) | null;
}

export interface AudioContextLike {
  readonly sampleRate: number;
  readonly baseLatency?: number;
  readonly destination: unknown;
  readonly audioWorklet?: { addModule(url: string): Promise<void> };
  resume(): Promise<void>;
  close(): Promise<void>;
  createMediaStreamSource(stream: MediaStreamLike): AudioNodeLike;
}

export interface WorkletNodeOptions {
  readonly channelCount: 1;
  readonly channelCountMode: 'explicit';
  readonly outputChannelCount: readonly [1];
}

export interface AudioDeps {
  /** A context at {@link VOICE_SAMPLE_RATE}. */
  createContext(): AudioContextLike;
  createWorkletNode(context: AudioContextLike, options: WorkletNodeOptions): WorkletNodeLike;
  createObjectUrl(blob: Blob): string;
  revokeObjectUrl(url: string): void;
}

export interface TimerDeps {
  setTimeout(callback: () => void, ms: number): unknown;
  clearTimeout(handle: unknown): void;
}

/** The part of the editor's pending-work service the engine uses. */
export interface PendingWorkLike {
  begin(work: { readonly status: string; readonly stop: () => void | Promise<void> }): () => void;
}

export interface EngineDeps {
  /** The Recorder's local takes. */
  readonly takes: LocalTakes;
  /** `ctx.creative.pendingWork`. */
  readonly pendingWork: PendingWorkLike;
  readonly mediaDevices: UserMediaLike;
  isTypeSupported(format: string): boolean;
  createRecorder(stream: MediaStreamLike, options: MediaRecorderOptions): MediaRecorderLike;
  readonly audio: AudioDeps;
  /**
   * Calls `onFrame` with the wall moment (the `performance.now()` clock) each
   * video frame was captured. `null` where the browser cannot say. Returns what
   * stops it.
   */
  tapFrames(stream: MediaStreamLike, onFrame: (captureMs: number) => void): (() => void) | null;
  /** Keeps the screen on, returning what lets it sleep again; `null` where the browser will not. */
  keepAwake(): (() => void) | null;
  /** `null` where the browser has no Web Locks, which turns recording off. */
  readonly locks: LockManagerLike | null;
  /** `performance.now()`. */
  now(): number;
  /** A fresh id for a take. */
  newId(): string;
  /** Calls `listener` when the page is being closed or hidden for good. Returns what stops it. */
  onPageHide(listener: () => void): () => void;
  readonly timers: TimerDeps;
}

/** What a caller must bring: the pack's own storage and the editor's service. */
export type EngineOptions = Pick<EngineDeps, 'takes' | 'pendingWork'> &
  Partial<Omit<EngineDeps, 'takes' | 'pendingWork'>>;

/** The defaults for everything else, made from the browser's own objects. */
export function browserDeps(): Omit<EngineDeps, 'takes' | 'pendingWork'> {
  return {
    // Not bound at creation: a browser without a camera has no `navigator.mediaDevices`.
    mediaDevices: {
      getUserMedia: (constraints) => navigator.mediaDevices.getUserMedia(constraints),
      enumerateDevices: () => navigator.mediaDevices.enumerateDevices(),
    },
    isTypeSupported: (format) => typeof MediaRecorder !== 'undefined' && MediaRecorder.isTypeSupported(format),
    // A real MediaStream and MediaRecorder have every member the engine reads; their event types are wider.
    createRecorder: (stream, options) =>
      new MediaRecorder(stream as unknown as MediaStream, options) as unknown as MediaRecorderLike,
    audio: {
      createContext: () => new AudioContext({ sampleRate: VOICE_SAMPLE_RATE }) as unknown as AudioContextLike,
      createWorkletNode: (context, options) =>
        new AudioWorkletNode(context as unknown as AudioContext, WORKLET_NAME, {
          ...options,
          outputChannelCount: [...options.outputChannelCount],
        }) as unknown as WorkletNodeLike,
      createObjectUrl: (blob) => URL.createObjectURL(blob),
      revokeObjectUrl: (url) => URL.revokeObjectURL(url),
    },
    tapFrames: tapVideoFrames,
    keepAwake,
    get locks() {
      return typeof navigator !== 'undefined' && navigator.locks ? (navigator.locks as unknown as LockManagerLike) : null;
    },
    now: () => performance.now(),
    newId: () => crypto.randomUUID(),
    onPageHide: (listener) => {
      window.addEventListener('pagehide', listener);
      return () => window.removeEventListener('pagehide', listener);
    },
    timers: {
      setTimeout: (callback, ms) => window.setTimeout(callback, ms),
      clearTimeout: (handle) => window.clearTimeout(handle as number),
    },
  };
}

/**
 * A detached, muted video element playing the stream, read with
 * `requestVideoFrameCallback`: its `captureTime` is the frame's moment on the
 * `performance.now()` clock, which is what `clock.ts` wants for the first frame.
 * Browsers without `captureTime` (Safari, Firefox) give `null` frames and the
 * clock falls back to looser evidence.
 */
function tapVideoFrames(stream: MediaStreamLike, onFrame: (captureMs: number) => void): (() => void) | null {
  if (typeof document === 'undefined') return null;
  const video = document.createElement('video');
  if (!('requestVideoFrameCallback' in video)) return null;
  video.muted = true;
  video.playsInline = true;
  video.srcObject = stream as unknown as MediaStream;
  let live = true;
  const next = () => {
    video.requestVideoFrameCallback((_now, metadata) => {
      if (!live) return;
      if (typeof metadata.captureTime === 'number') onFrame(metadata.captureTime);
      next();
    });
  };
  next();
  // A browser that will not play a hidden video gives no frames, and the clock does without.
  video.play().catch(() => undefined);
  return () => {
    live = false;
    video.pause();
    video.srcObject = null;
  };
}

function keepAwake(): (() => void) | null {
  if (typeof navigator === 'undefined' || !navigator.wakeLock) return null;
  let released = false;
  let sentinel: WakeLockSentinel | null = null;
  navigator.wakeLock
    .request('screen')
    .then((lock) => {
      if (released) void lock.release();
      else sentinel = lock;
    })
    // A page that is not visible, or a battery saver, refuses: recording goes on regardless.
    .catch(() => undefined);
  return () => {
    released = true;
    void sentinel?.release();
  };
}
