/**
 * Stand-ins for everything the recording engine takes from the browser, and the
 * world several tabs share: one database, one set of Web Locks, one disk.
 *
 * The worklet is the real one. `FakeContext.audioWorklet.addModule` reads the
 * blob the engine made, runs its source against a stand-in
 * `AudioWorkletProcessor`, and the node then drives that processor with 128-sample
 * quanta, so a voice take in these tests goes through the same code a browser
 * runs: samples in, messages out, `keep`, `stop`, `done`.
 *
 * Nothing here is clever. A track ends when a test says so; a permission arrives
 * when a test says so; a recorder hands over a piece, or its last piece, when a
 * test says so; a timer fires when a test fires it; a write lands when a test
 * lets it. That is what makes "in both orders" possible to write down.
 */
import { IDBKeyRange, createFakeIndexedDB } from 'fake-indexeddb';
import type { LockManagerLike } from '../../../astrid/packs/recorder/ui/recorder/captureLocks';
import {
  createRecorderEngine,
  type EngineScope,
  type RecorderEngine,
} from '../../../astrid/packs/recorder/ui/recorder/engine';
import type {
  AudioContextLike,
  EngineDeps,
  MediaRecorderLike,
  MediaStreamLike,
  MediaTrackLike,
  PendingWorkLike,
  RecorderDataEvent,
  WorkletNodeLike,
  WorkletNodeOptions,
} from '../../../astrid/packs/recorder/ui/recorder/engineDeps';
import {
  openLocalTakes,
  type LocalTakes,
  type TakesStorage,
} from '../../../astrid/packs/recorder/ui/recorder/localTakes';
import type { WorkletMessage } from '../../../astrid/packs/recorder/ui/recorder/voiceCapture';

Object.assign(globalThis, { IDBKeyRange });

export const PANEL_SCOPE: EngineScope = { person: 'person-1', workspace: 'workspace-1', project: 'project-1' };

export interface Gate {
  readonly promise: Promise<void>;
  open(): void;
}

export function gate(): Gate {
  let open!: () => void;
  const promise = new Promise<void>((resolve) => {
    open = resolve;
  });
  return { promise, open };
}

/** Polls, in real time, until `condition` holds: the fake database answers on its own schedule. */
export async function until(condition: () => boolean | Promise<boolean>, what = 'the condition'): Promise<void> {
  for (let i = 0; i < 2000; i++) {
    if (await condition()) return;
    await new Promise((resolve) => setTimeout(resolve, 1));
  }
  throw new Error(`Timed out waiting for ${what}.`);
}

/** Lets promise callbacks that are already queued run. */
export const flush = async (turns = 5): Promise<void> => {
  for (let i = 0; i < turns; i++) await Promise.resolve();
};

// ------------------------------------------------------------------- devices

export class FakeTrack implements MediaTrackLike {
  stopped = false;
  private readonly listeners = new Set<() => void>();

  constructor(
    readonly kind: 'audio' | 'video',
    readonly label: string,
    private readonly settings: Record<string, number | string> = {},
  ) {}

  getSettings() {
    return this.settings;
  }
  stop() {
    this.stopped = true;
  }
  addEventListener(_type: 'ended', listener: () => void) {
    this.listeners.add(listener);
  }
  removeEventListener(_type: 'ended', listener: () => void) {
    this.listeners.delete(listener);
  }
  /** The device went away: the browser fires `ended` on a track nobody stopped. */
  end() {
    if (!this.stopped) for (const listener of [...this.listeners]) listener();
  }
}

export class FakeStream implements MediaStreamLike {
  constructor(readonly tracks: readonly FakeTrack[]) {}
  getTracks() {
    return this.tracks;
  }
  getAudioTracks() {
    return this.tracks.filter((track) => track.kind === 'audio');
  }
  getVideoTracks() {
    return this.tracks.filter((track) => track.kind === 'video');
  }
  get live(): boolean {
    return this.tracks.some((track) => !track.stopped);
  }
}

interface PendingPermission {
  grant(): FakeStream;
  deny(name: string): void;
}

export class FakeMediaDevices {
  readonly calls: MediaStreamConstraints[] = [];
  readonly streams: FakeStream[] = [];
  /** `auto` answers at once; `manual` waits for a test to grant or deny. */
  mode: 'auto' | 'manual' = 'auto';
  /** When set, every request fails with this error name. */
  failWith: string | null = null;
  readonly pending: PendingPermission[] = [];

  private makeStream(constraints: MediaStreamConstraints): FakeStream {
    const tracks = [new FakeTrack('audio', 'Studio mic', { sampleRate: 48000, channelCount: 1, latency: 0.02 })];
    if (constraints.video) tracks.push(new FakeTrack('video', 'Desk camera', { width: 1920, height: 1080, frameRate: 30 }));
    const stream = new FakeStream(tracks);
    this.streams.push(stream);
    return stream;
  }

  async getUserMedia(constraints: MediaStreamConstraints): Promise<MediaStreamLike> {
    this.calls.push(constraints);
    if (this.failWith) throw Object.assign(new Error('refused'), { name: this.failWith });
    if (this.mode === 'auto') return this.makeStream(constraints);
    return new Promise<MediaStreamLike>((resolve, reject) => {
      this.pending.push({
        grant: () => {
          const stream = this.makeStream(constraints);
          resolve(stream);
          return stream;
        },
        deny: (name) => reject(Object.assign(new Error('refused'), { name })),
      });
    });
  }

  /** What the browser lists as inputs; names are empty until a test says permission was given. */
  devices: Array<{ kind: string; deviceId: string; label: string }> = [];
  enumerateDevices = async () => this.devices;

  /** Every stream any request ever returned has been let go. */
  get released(): boolean {
    return this.streams.every((stream) => !stream.live);
  }
}

export class FakeRecorder implements MediaRecorderLike {
  state = 'inactive';
  ondataavailable: ((event: RecorderDataEvent) => void) | null = null;
  onerror: ((event: unknown) => void) | null = null;
  onstop: (() => void) | null = null;
  readonly startCalls: number[] = [];
  stopCalls = 0;
  /** When true, `stop()` does nothing further until a test calls {@link finishStop}. */
  holdStop = false;
  /** The piece the browser flushes when told to stop. */
  finalPiece: Blob | null = null;
  readonly mimeType: string;
  readonly audioBitsPerSecond = 128_000;
  readonly videoBitsPerSecond = 8_000_000;

  constructor(
    readonly stream: MediaStreamLike,
    readonly options: MediaRecorderOptions,
  ) {
    this.mimeType = options.mimeType ?? '';
  }

  /** Makes `start()` throw, as a browser that cannot encode the chosen format does. */
  startError: Error | null = null;

  start(timesliceMs: number) {
    if (this.startError) throw this.startError;
    this.state = 'recording';
    this.startCalls.push(timesliceMs);
  }
  stop() {
    if (this.state === 'inactive') throw new DOMException('not recording', 'InvalidStateError');
    this.stopCalls++;
    this.state = 'inactive';
    if (!this.holdStop) queueMicrotask(() => this.finishStop());
  }
  emit(data: Blob, timecode?: number) {
    this.ondataavailable?.({ data, ...(timecode === undefined ? {} : { timecode }) });
  }
  /** What the browser does after `stop()`: the last piece, then the stop event. */
  finishStop() {
    if (this.finalPiece) this.emit(this.finalPiece);
    this.onstop?.();
  }
  /** The recorder stops by itself, as it does when its device goes away. */
  stopByItself() {
    this.state = 'inactive';
    this.finishStop();
  }
}

// --------------------------------------------------------------------- audio

type ProcessorClass = new () => {
  port: { onmessage: ((event: { data: unknown }) => void) | null };
  process(inputs: Float32Array[][]): boolean;
};

export class FakeWorkletNode implements WorkletNodeLike {
  processor!: InstanceType<ProcessorClass>;
  onprocessorerror: (() => void) | null = null;
  disconnected = false;
  readonly port = {
    onmessage: null as ((event: { readonly data: WorkletMessage }) => void) | null,
    postMessage: (message: 'keep' | 'stop') => this.processor.port.onmessage?.({ data: message }),
  };
  connect() {
    return undefined;
  }
  disconnect() {
    this.disconnected = true;
  }
  /** Run the processor over `samples`, 128 at a time, as the audio thread does. */
  feed(samples: Float32Array) {
    for (let at = 0; at < samples.length; at += 128) {
      this.processor.process([[samples.subarray(at, Math.min(at + 128, samples.length))]]);
    }
  }
}

export class FakeContext implements AudioContextLike {
  readonly sampleRate = 48000;
  baseLatency: number | undefined = 0.01;
  readonly destination = { destination: true };
  closed = false;
  resumed = 0;
  /** When set, `resume()` never settles: a browser waiting for a click. */
  blockResume = false;
  failModule: Error | null = null;
  processor: ProcessorClass | null = null;
  node: FakeWorkletNode | null = null;
  readonly urls: string[] = [];
  audioWorklet: { addModule(url: string): Promise<void> } | undefined;

  constructor(private readonly blobs: Map<string, Blob>) {
    this.audioWorklet = {
      addModule: async (url) => {
        this.urls.push(url);
        if (this.failModule) throw this.failModule;
        const source = await this.blobs.get(url)!.text();
        class Base {
          port = { onmessage: null as ((event: { data: unknown }) => void) | null, postMessage: (data: unknown) => this.owner?.port.onmessage?.({ data: data as WorkletMessage }) };
          owner: FakeWorkletNode | null = null;
        }
        const holder: { next: FakeWorkletNode | null } = { next: null };
        class Processor extends Base {
          constructor() {
            super();
            this.owner = holder.next;
          }
        }
        let registered: ProcessorClass | null = null;
        new Function('AudioWorkletProcessor', 'registerProcessor', source)(Processor, (_name: string, cls: ProcessorClass) => {
          registered = cls;
        });
        this.processor = registered;
        this.holder = holder;
      },
    };
  }
  holder: { next: FakeWorkletNode | null } | null = null;

  resume() {
    this.resumed++;
    return this.blockResume ? new Promise<void>(() => undefined) : Promise.resolve();
  }
  close() {
    this.closed = true;
    return Promise.resolve();
  }
  createMediaStreamSource() {
    return { connect: () => undefined, disconnect: () => undefined };
  }
  makeNode(): FakeWorkletNode {
    const node = new FakeWorkletNode();
    this.holder!.next = node;
    node.processor = new this.processor!();
    this.node = node;
    return node;
  }
}

// --------------------------------------------------------------------- locks

/** Web Locks as the browser shares them between tabs. A closed tab's locks are simply gone. */
export class FakeLocks {
  readonly held = new Map<string, { tab: string }>();
  readonly requests: string[] = [];

  forTab(tab: string): LockManagerLike {
    return {
      request: async (name, _options, callback) => {
        this.requests.push(`${tab}:${name}`);
        if (this.held.has(name)) return callback(null);
        const token = { tab };
        this.held.set(name, token);
        try {
          return await callback({ name });
        } finally {
          if (this.held.get(name) === token) this.held.delete(name);
        }
      },
    };
  }

  /** The tab closed or crashed: the browser drops what it held. */
  closeTab(tab: string): void {
    for (const [name, lock] of [...this.held]) if (lock.tab === tab) this.held.delete(name);
  }
}

export class ManualTimers {
  private next = 1;
  readonly timers = new Map<number, () => void>();
  setTimeout = (callback: () => void) => {
    const id = this.next++;
    this.timers.set(id, callback);
    return id;
  };
  clearTimeout = (handle: unknown) => {
    this.timers.delete(handle as number);
  };
  get pending(): number {
    return this.timers.size;
  }
  /** Time passes: everything that was waiting for it fires. */
  fireAll(): void {
    for (const [id, callback] of [...this.timers]) {
      this.timers.delete(id);
      callback();
    }
  }
}

export class FakePendingWork implements PendingWorkLike {
  readonly entries: Array<{ status: string; stop: () => void | Promise<void>; ended: number }> = [];
  begin(work: { status: string; stop: () => void | Promise<void> }) {
    const entry = { ...work, ended: 0 };
    this.entries.push(entry);
    return () => {
      entry.ended++;
    };
  }
  get open() {
    return this.entries.filter((entry) => entry.ended === 0);
  }
  /** The Stop bar's Stop: the newest open work with this status. */
  pressStop(status = 'Recording'): void | Promise<void> {
    const target = [...this.open].reverse().find((entry) => entry.status === status);
    return target?.stop();
  }
}

// -------------------------------------------------------------------- the world

/** Hooks on the one thing the engine writes to, so a test can make a write slow or a start late. */
export interface TakesHooks {
  beforeBegin?: () => Promise<void>;
  beforeAppend?: (index: number) => Promise<void>;
  finishCalls: number;
  /** Makes `finish` fail, as a database that has gone bad would. */
  finishError?: Error;
}

export function hookedTakes(inner: LocalTakes, hooks: TakesHooks): LocalTakes {
  return {
    ...inner,
    begin: async (request) => {
      await hooks.beforeBegin?.();
      return inner.begin(request);
    },
    append: async (takeId, index, blob, marks) => {
      await hooks.beforeAppend?.(index);
      return inner.append(takeId, index, blob, marks);
    },
    finish: (takeId, facts) => {
      hooks.finishCalls++;
      if (hooks.finishError) return Promise.reject(hooks.finishError);
      return inner.finish(takeId, facts);
    },
  };
}

export class FakeDisk implements TakesStorage {
  room: { quota: number; usage: number } = { quota: 8_000_000_000, usage: 1_000_000_000 };
  estimate = async () => ({ ...this.room });
  persist = async () => true;
}

export class World {
  readonly factory = createFakeIndexedDB();
  readonly disk = new FakeDisk();
  readonly locks = new FakeLocks();
  private ticks = 0;
  /** A clock for the database's own timestamps: one second per call, so nothing reads the real one. */
  readonly stamp = () => new Date(Date.UTC(2026, 11, 30, 12, 0, this.ticks++)).toISOString();

  openTakes(): LocalTakes {
    return openLocalTakes({ indexedDB: this.factory, storage: this.disk, now: this.stamp });
  }
}

export interface TabOptions {
  tab?: string;
  /** `false` leaves the scope unset, as the editor does before it has verified one. */
  scope?: boolean;
  locks?: boolean;
  isTypeSupported?: (format: string) => boolean;
}

/** One browser tab: its own engine, devices, clock and timers, on the shared world. */
export class Tab {
  readonly media = new FakeMediaDevices();
  readonly recorders: FakeRecorder[] = [];
  readonly contexts: FakeContext[] = [];
  readonly timers = new ManualTimers();
  readonly pendingWork = new FakePendingWork();
  readonly hooks: TakesHooks = { finishCalls: 0 };
  readonly takes: LocalTakes;
  readonly blobs = new Map<string, Blob>();
  readonly revoked: string[] = [];
  readonly tapStops: number[] = [];
  readonly taps: Array<(captureMs: number) => void> = [];
  awake = { requested: 0, released: 0 };
  pageHide: (() => void) | null = null;
  tapAvailable = true;
  /** Set before Start: every recorder made after this throws when started. */
  recorderStartError: Error | null = null;
  /** Set before the first audio context is made: that context's module fails to load. */
  moduleError: Error | null = null;
  /** Set before the first audio context is made: it waits for a click to start. */
  blockResume = false;
  /** `performance.now()` for this tab, advanced by the test. */
  time = 1000;
  engine!: RecorderEngine;

  constructor(
    readonly world: World,
    readonly name: string,
    options: TabOptions,
  ) {
    this.takes = hookedTakes(world.openTakes(), this.hooks);
    const deps: Partial<EngineDeps> & Pick<EngineDeps, 'takes' | 'pendingWork'> = {
      takes: this.takes,
      pendingWork: this.pendingWork,
      mediaDevices: this.media,
      isTypeSupported: options.isTypeSupported ?? ((format) => format === 'video/webm;codecs=vp9,opus'),
      createRecorder: (stream, recorderOptions) => {
        const recorder = new FakeRecorder(stream, recorderOptions);
        recorder.startError = this.recorderStartError;
        this.recorders.push(recorder);
        return recorder;
      },
      audio: {
        createContext: () => {
          const context = new FakeContext(this.blobs);
          context.failModule = this.moduleError;
          context.blockResume = this.blockResume;
          this.contexts.push(context);
          return context;
        },
        createWorkletNode: (context: AudioContextLike, _options: WorkletNodeOptions) =>
          (context as FakeContext).makeNode(),
        createObjectUrl: (blob) => {
          const url = `blob:fake/${this.blobs.size + 1}`;
          this.blobs.set(url, blob);
          return url;
        },
        revokeObjectUrl: (url) => {
          this.revoked.push(url);
        },
      },
      tapFrames: (_stream, onFrame) => {
        if (!this.tapAvailable) return null;
        this.taps.push(onFrame);
        return () => {
          this.tapStops.push(this.taps.length);
        };
      },
      keepAwake: () => {
        this.awake.requested++;
        return () => {
          this.awake.released++;
        };
      },
      locks: options.locks === false ? null : world.locks.forTab(name),
      now: () => this.time,
      newId: (() => {
        let count = 0;
        return () => `take-${name}-${++count}`;
      })(),
      onPageHide: (listener) => {
        this.pageHide = listener;
        return () => {
          this.pageHide = null;
        };
      },
      timers: this.timers,
    };
    this.engine = createRecorderEngine(deps);
  }

  advance(ms: number): void {
    this.time += ms;
  }

  get recorder(): FakeRecorder {
    return this.recorders[this.recorders.length - 1];
  }

  get node(): FakeWorkletNode {
    return this.contexts[this.contexts.length - 1].node!;
  }

  /** Every device, audio context, lock and Stop-bar entry this tab ever took has been let go. */
  get clean(): boolean {
    return (
      this.media.released &&
      this.contexts.every((context) => context.closed) &&
      this.pendingWork.open.length === 0 &&
      ![...this.world.locks.held.values()].some((lock) => lock.tab === this.name)
    );
  }
}

export async function openTab(world: World, options: TabOptions = {}): Promise<Tab> {
  const tab = new Tab(world, options.tab ?? 'A', options);
  if (options.scope !== false) await tab.engine.setScope(PANEL_SCOPE);
  return tab;
}
