/**
 * The recording engine: one per editor session, outside the panel's view.
 *
 * Hiding the panel, going full screen or reopening it changes nothing here: the
 * engine is made once when the extension activates and the panel only reads its
 * {@link EngineSnapshot} (`subscribe` / `getSnapshot`, which suit
 * `useSyncExternalStore`) and calls its methods. The snapshot is plain data; the
 * live camera stream (for a preview element) and the microphone level (which
 * changes many times a second) are read separately.
 *
 * ```
 * idle ──openPreview──▶ asking ──granted──▶ preview ──start──▶ starting ──▶ recording
 *   ▲  ──start────────▶ asking ──granted───────────────────────▶ starting     │ stop · device lost · recorder
 *   │                    │ cancel · refused                                     │ error · full disk · writes behind
 *   │◀───────────────────┘                                                      │ · page closed · disposed
 *   │◀── cancel / device lost (preview) / cancel while starting                 ▼
 *   │                                                                      stopping ──▶ finished (complete | partial | nothing)
 *   └────────────────────────────── dismiss ◀───────────────────────────────────────────────┘
 * ```
 *
 * A request that arrives in a phase that cannot take it (a second Start while
 * recording, a preview while stopping) is ignored. Stop is safe in every phase
 * and any number of times: the second Stop gets the first one's result.
 *
 * ## What one take is
 *
 * 1. **Start** takes the capture lock (one per person and workspace; a second
 *    tab is told so and nothing is asked of the devices), then the camera and
 *    microphone (or the microphone alone: a voice take never requests video),
 *    then a fresh take id and *its* lock, and only then writes the take's first
 *    row. The first card mark opens on the card showing.
 * 2. **Camera:** a `MediaRecorder` with the settings from `audioSettings.ts` and
 *    a piece every second. **Voice:** an audio worklet hands over samples, which
 *    become 24-bit mono WAV data in pieces of about a second (`voiceCapture.ts`).
 *    Either way each piece goes to the local takes in order, through a queue of
 *    at most {@link MAX_PENDING_PIECES} unwritten pieces: a disk that falls
 *    further behind than that is a failure, not a reason to hold the recording
 *    in memory.
 * 3. **Stop** (from the panel, from the editor's Stop bar, or because something
 *    failed) reads the end time on the line before it stops the recorder, closes
 *    the open card, waits for the last piece, lets go of the camera and
 *    microphone, waits for the last write, then measures the length, saves the
 *    repaired copy beside the pieces, maps the card times and finishes the take.
 *    Locks and the Stop bar's entry are released last, after the take's final
 *    state is saved, so another tab never sees a recording that is really over.
 *
 * ## Failures
 *
 * A device that ends, a recorder error, a full disk, a write that falls behind,
 * a page that is closing and an extension that is turned off each stop the take
 * once. Everything written is kept and the take is marked `partial`, with one
 * reason in plain words ({@link Problem}). The first reason wins. If the length
 * cannot be read, or the cards cannot be matched, the take is still kept: with
 * no length it is marked partial with that reason, and with no marks it is
 * complete with {@link TakeResult.cards} saying why. Nothing here uploads
 * anything; the bytes stay in the local takes.
 *
 * ## Tabs
 *
 * See `captureLocks.ts`. On learning its scope, a tab recovers the takes of that
 * scope that are marked `recording` and whose take lock is free: they belong to
 * a tab that is gone. It marks them partial with `recoverInterrupted` and
 * repairs their length where it can. Without Web Locks nothing is recorded or
 * recovered, and the snapshot says why.
 *
 * ## Card times
 *
 * The panel reports each card change with {@link RecorderEngine.showCard}. The
 * engine reads the clock as the first thing it does and keeps the visits; a card
 * shown for no time at all (a change at the very instant of Start or Stop) is
 * not a visit. The observations `clock.ts` asks for are collected as that module
 * documents them. Card times are not checkpointed with each piece: if the tab
 * dies, the take is recovered without them, because the wall times that map them
 * died with the tab.
 */
import {
  captureConstraints,
  chooseRecordingFormat,
  describeRecording,
  recorderOptions,
  type CaptureKind,
  type ChosenInputs,
  type RecordingReport,
} from './audioSettings';
import { captureLockName, takeLockName, tryLock, type HeldLock } from './captureLocks';
import { mapWavMarks, mapWebmMarks, type Chunk, type ClockResult, type Reading, type WallMark } from './clock';
import {
  browserDeps,
  type AudioContextLike,
  type EngineDeps,
  type EngineOptions,
  type MediaRecorderLike,
  type MediaStreamLike,
  type RecorderDataEvent,
  type TimerDeps,
  type WorkletNodeLike,
} from './engineDeps';
import {
  INTERRUPTED_REASON,
  TakesWriteError,
  type LocalTake,
  type TakeMark,
  type TakePrompt,
  type TakeScope,
} from './localTakes';
import {
  VOICE_FORMAT,
  createPcmPieces,
  parsePcmMime,
  pcmMime,
  pcmSeconds,
  wavFile,
  WORKLET_SOURCE,
  type PcmPieces,
  type WorkletMessage,
} from './voiceCapture';
import { trimUnfinishedWebm, writeWebmLength } from './webmLength';

// ------------------------------------------------------------------ tuning

/** A camera recorder hands over a piece this often. */
export const PIECE_MS = 1000;
/** A voice piece holds about this much sound. */
export const VOICE_PIECE_SECONDS = 1;
/** Pieces waiting for the disk, at most, while recording: the most the engine holds in memory. */
export const MAX_PENDING_PIECES = 3;
/** How long a stopped recorder, or a worklet, has to hand over its last piece. */
export const FLUSH_TIMEOUT_MS = 5000;
/** How long the last writes have to land once the devices are let go. */
export const WRITE_TIMEOUT_MS = 60_000;
/** How long the browser has to start the audio context before it is called blocked. */
export const AUDIO_START_TIMEOUT_MS = 3000;
/** Voice takes read the sample counter against the wall clock no more often than this. */
export const READING_INTERVAL_MS = 250;

// ---------------------------------------------------------------- problems

export type ProblemCode =
  | 'no-scope'
  | 'no-locks'
  | 'other-tab'
  | 'no-format'
  | 'permission-denied'
  | 'device-missing'
  | 'device-unavailable'
  | 'device-busy'
  | 'device-failed'
  | 'no-voice-capture'
  | 'audio-blocked'
  | 'device-lost'
  | 'recorder-error'
  | 'recorder-stopped'
  | 'audio-error'
  | 'flush-timeout'
  | 'full-disk'
  | 'writes-behind'
  | 'write-stalled'
  | 'write-failed'
  | 'closed'
  | 'disposed'
  | 'length-unreadable'
  | 'save-failed'
  | 'nothing-recorded'
  | 'unexpected';

/** One thing that went wrong, in words a person can act on. */
export interface Problem {
  readonly code: ProblemCode;
  readonly message: string;
}

const KEPT = 'What was recorded so far is kept.';

const NO_SCOPE: Problem = {
  code: 'no-scope',
  message:
    'Recording needs a signed-in person and an open project, because takes are kept on this computer under both, and the editor has not confirmed them. Open a project and try again.',
};
const NO_LOCKS: Problem = {
  code: 'no-locks',
  message:
    'This browser cannot keep two tabs from recording at once (it has no Web Locks), so recording is turned off. Use a current Chrome, Edge or Firefox.',
};
const NO_FORMAT: Problem = {
  code: 'no-format',
  message: 'This browser cannot record video. Record voice only, or use a current Chrome or Edge.',
};
const AUDIO_BLOCKED: Problem = {
  code: 'audio-blocked',
  message: 'The browser is holding back audio until you click on the page. Click anywhere in the editor and try again.',
};
const DEVICE_LOST: Problem = {
  code: 'device-lost',
  message: `The camera or microphone stopped working or was unplugged, so recording stopped. ${KEPT}`,
};
const RECORDER_ERROR: Problem = {
  code: 'recorder-error',
  message: `The browser's recorder reported an error, so recording stopped. ${KEPT}`,
};
const RECORDER_STOPPED: Problem = {
  code: 'recorder-stopped',
  message: `The browser stopped recording by itself. ${KEPT}`,
};
const AUDIO_ERROR: Problem = {
  code: 'audio-error',
  message: `The microphone capture failed, so recording stopped. ${KEPT}`,
};
const FLUSH_TIMEOUT: Problem = {
  code: 'flush-timeout',
  message: `The last second of the recording never arrived from the browser, so it is missing. ${KEPT}`,
};
const WRITES_BEHIND: Problem = {
  code: 'writes-behind',
  message: `This computer could not save the recording as fast as it arrived, so recording stopped rather than lose more. ${KEPT}`,
};
const WRITE_STALLED: Problem = {
  code: 'write-stalled',
  message: `Saving the last of the recording did not finish, so the end of the take may be missing. ${KEPT}`,
};
const CLOSED: Problem = {
  code: 'closed',
  message: `The page was closed while recording. ${KEPT}`,
};
const DISPOSED: Problem = {
  code: 'disposed',
  message: `The Recorder was turned off while recording. ${KEPT}`,
};
const NOTHING_RECORDED: Problem = {
  code: 'nothing-recorded',
  message: 'Nothing was recorded, so no take was kept.',
};

class ProblemError extends Error {
  constructor(readonly problem: Problem) {
    super(problem.message);
  }
}

const messageOf = (error: unknown): string => (error instanceof Error ? error.message : String(error));

/** The reason a refused or failed device request gets, by what the browser called it. */
function deviceProblem(error: unknown, capture: CaptureKind): Problem {
  const name = error instanceof Error || error instanceof DOMException ? error.name : '';
  const what = capture === 'voice' ? 'microphone' : 'camera and microphone';
  switch (name) {
    case 'NotAllowedError':
    case 'SecurityError':
      return {
        code: 'permission-denied',
        message: `The browser blocked the ${what}. Allow it for this site (the icon in the address bar), then try again.`,
      };
    case 'NotFoundError':
      return {
        code: 'device-missing',
        message: `No ${what} was found. Plug one in, or choose another input, then try again.`,
      };
    case 'OverconstrainedError':
      return {
        code: 'device-unavailable',
        message: `The ${what} you chose is not available any more. Choose another input and try again.`,
      };
    case 'NotReadableError':
    case 'AbortError':
      return {
        code: 'device-busy',
        message: `Another app or tab is using the ${what}. Close it, then try again.`,
      };
    default:
      return { code: 'device-failed', message: `The ${what} could not be opened: ${messageOf(error)}` };
  }
}

function writeProblem(error: unknown): Problem {
  if (error instanceof TakesWriteError && error.reason === 'no-space') {
    return { code: 'full-disk', message: error.message };
  }
  return {
    code: 'write-failed',
    message: `Saving the recording to this computer failed (${messageOf(error)}), so recording stopped. ${KEPT}`,
  };
}

// ---------------------------------------------------------------- the public face

export type EnginePhase = 'idle' | 'asking' | 'preview' | 'starting' | 'recording' | 'stopping' | 'finished';

/** What to open the devices for. */
export interface CaptureRequest {
  readonly capture: CaptureKind;
  readonly devices?: ChosenInputs;
}

/** What Start freezes before the first byte: the script, and the exact words every card shows. */
export interface StartRequest extends CaptureRequest {
  readonly script: { readonly id: string; readonly version: number };
  /** Copied and frozen: later edits to the script cannot change what the take says it read. */
  readonly prompts: readonly TakePrompt[];
  /** The card showing when Start was pressed (one of `prompts`), or `null` for none. */
  readonly promptId: string | null;
}

/** The person, workspace and project the editor verified. Passed on as it comes in the panel's props. */
export interface EngineScope {
  readonly person: string;
  readonly workspace: string;
  readonly project: string;
}

/** The take being recorded. */
export interface ActiveTake {
  readonly id: string;
  readonly scriptId: string;
  readonly startedAt: string;
  readonly piecesSaved: number;
  readonly bytesSaved: number;
}

/** A take recording in another tab. */
export interface RecordingElsewhere {
  readonly takeId: string;
  readonly scriptId: string;
  readonly startedAt: string;
}

export type TakeOutcome = 'complete' | 'partial' | 'nothing';

export interface TakeResult {
  readonly outcome: TakeOutcome;
  /** The take as saved, or `null` when nothing was recorded. */
  readonly take: LocalTake | null;
  /** Why the take is partial, or why nothing was kept. */
  readonly reason: Problem | null;
  /** Why the card times could not be matched, when they could not. The take is kept without marks. */
  readonly cards: string | null;
  /** What went wrong making the repaired copy or reading the length, when something did. */
  readonly lengthNote: string | null;
}

/** A take that was still `recording` when its tab went away, found and kept by this one. */
export interface RecoveredTake {
  readonly id: string;
  /** As saved after recovery; `null` for an empty take that was removed, or one that could not be recovered. */
  readonly take: LocalTake | null;
  readonly note: string | null;
}

export interface EngineSnapshot {
  readonly phase: EnginePhase;
  /** What the live devices (or the take) are for, while there are any. */
  readonly capture: CaptureKind | null;
  /** Why recording cannot start at all right now, known without trying. */
  readonly blocked: Problem | null;
  /** Why the last request did nothing: permission refused, another tab, a device that went away. */
  readonly problem: Problem | null;
  /** Set with `problem` when another tab is recording. */
  readonly elsewhere: RecordingElsewhere | null;
  /** Whether the microphone level is available for the live devices. */
  readonly meter: boolean;
  /** The card showing (while starting or recording). */
  readonly promptId: string | null;
  readonly take: ActiveTake | null;
  readonly result: TakeResult | null;
  readonly recovered: readonly RecoveredTake[];
}

export interface RecorderEngine {
  getSnapshot(): EngineSnapshot;
  subscribe(listener: () => void): () => void;
  /** The microphone level, 0 to 1, now. */
  level(): number;
  onLevel(listener: (level: number) => void): () => void;
  /** The live stream for a preview element, while there is one. */
  liveStream(): MediaStreamLike | null;
  /**
   * Tell the engine who and what the panel runs for; `undefined` when the editor
   * has not verified all three ids. Resolves when takes left over by a tab that
   * went away have been recovered.
   */
  setScope(scope: EngineScope | undefined): Promise<void>;
  /** Ask for the devices and show them live, recording nothing. */
  openPreview(request: CaptureRequest): Promise<void>;
  /** Start recording. Resolves once recording has begun, or once the attempt is over. */
  start(request: StartRequest): Promise<void>;
  /** The card showing changed. `false` when `promptId` is not one of the take's prompts. */
  showCard(promptId: string): boolean;
  /**
   * Stop, whatever is going on: close a preview, call off a request, or finish
   * the take. Safe at any time and any number of times. Resolves with the take's
   * result, or `null` when there was no take.
   */
  stop(): Promise<TakeResult | null>;
  /** Forget the last result and problem. */
  dismiss(): void;
  /** Stop everything, keeping a take in progress as partial, and end the engine. */
  dispose(): Promise<void>;
}

/** The one engine for this editor session. Everything the browser owns is in `options` or its defaults. */
export function createRecorderEngine(options: EngineOptions): RecorderEngine {
  return new Engine({ ...browserDeps(), ...options });
}

// ------------------------------------------------------------------ internals

function deferred<T = void>(): { promise: Promise<T>; resolve: (value: T) => void } {
  let resolve!: (value: T) => void;
  const promise = new Promise<T>((done) => {
    resolve = done;
  });
  return { promise, resolve };
}

const TIMED_OUT = Symbol('timed out');

/** `work`, or {@link TIMED_OUT} if it has not settled in `ms`. */
function within<T>(timers: TimerDeps, ms: number, work: Promise<T>): Promise<T | typeof TIMED_OUT> {
  return new Promise((resolve, reject) => {
    const handle = timers.setTimeout(() => resolve(TIMED_OUT), ms);
    work.then(
      (value) => {
        timers.clearTimeout(handle);
        resolve(value);
      },
      (error) => {
        timers.clearTimeout(handle);
        reject(error);
      },
    );
  });
}

const finite = (value: unknown): value is number => typeof value === 'number' && Number.isFinite(value);

/** A peak, 0 to 1 of full scale, as a meter level: -60 dB is empty and 0 dB is full. */
function levelOf(peak: number): number {
  if (!(peak > 0)) return 0;
  return Math.min(1, Math.max(0, (20 * Math.log10(peak) + 60) / 60));
}

function freezeCopy(prompts: readonly TakePrompt[]): readonly TakePrompt[] {
  const freeze = (value: unknown): void => {
    if (typeof value !== 'object' || value === null || Object.isFrozen(value)) return;
    Object.freeze(value);
    for (const inner of Object.values(value)) freeze(inner);
  };
  const copy: TakePrompt[] = JSON.parse(JSON.stringify(prompts));
  freeze(copy);
  return copy;
}

/** What is held while a request is in flight, and how to let it all go. Resources are released in reverse. */
class Attempt {
  dead = false;
  capture: Capture | null = null;
  promptId: string | null;
  prompts: readonly TakePrompt[] = [];
  private cleanups: Array<() => void | Promise<void>> = [];

  constructor(promptId: string | null) {
    this.promptId = promptId;
  }

  /** Release `cleanup` when the attempt ends badly. If it already has, now: a resource that arrives late is let go at once. */
  own(cleanup: () => void | Promise<void>): void {
    if (this.dead) void cleanup();
    else this.cleanups.push(cleanup);
  }

  /** The attempt worked: what it holds belongs to whoever took it over. */
  commit(): void {
    this.cleanups = [];
  }

  async kill(): Promise<void> {
    this.dead = true;
    const cleanups = this.cleanups.reverse();
    this.cleanups = [];
    for (const cleanup of cleanups) await cleanup();
  }
}

interface AudioGraph {
  readonly node: WorkletNodeLike;
  readonly source: { disconnect(): void };
}

/** The live camera and microphone, and what listens to them. */
class Capture {
  context: AudioContextLike | null = null;
  graph: AudioGraph | null = null;
  stopTap: (() => void) | null = null;
  stopAwake: (() => void) | null = null;
  /** Whether the frame tap was already delivering frames before recording started. */
  framesBeforeStart = false;
  onLost: () => void = () => undefined;
  private released = false;
  private readonly lost = () => {
    if (!this.released) this.onLost();
  };

  constructor(
    readonly kind: CaptureKind,
    readonly key: string,
    readonly stream: MediaStreamLike,
  ) {
    for (const track of stream.getTracks()) track.addEventListener('ended', this.lost);
  }

  get meter(): boolean {
    return this.graph !== null;
  }

  release(): void {
    if (this.released) return;
    this.released = true;
    for (const track of this.stream.getTracks()) {
      track.removeEventListener('ended', this.lost);
      track.stop();
    }
    this.stopTap?.();
    this.stopAwake?.();
    if (this.graph) {
      this.graph.node.port.onmessage = null;
      this.graph.node.onprocessorerror = null;
      this.graph.source.disconnect();
      this.graph.node.disconnect();
    }
    // Closing a context that is already closed rejects, and there is nothing to do about it.
    void this.context?.close().catch(() => undefined);
  }
}

/** Unwritten pieces, written in order, never more than a few at once. */
class PieceQueue {
  failure: unknown = null;
  pieces = 0;
  bytes = 0;
  private closed = false;
  private next = 0;
  private pending = 0;
  private tail: Promise<void> = Promise.resolve();

  constructor(
    private readonly takes: EngineDeps['takes'],
    private readonly takeId: string,
    private readonly onSaved: () => void,
    private readonly onFailure: (error: unknown) => void,
  ) {}

  /** `'behind'` when the disk is too far back to take more; `'closed'` once a write has failed. */
  push(piece: Blob, limited: boolean): 'queued' | 'behind' | 'closed' {
    if (this.closed || this.failure !== null) return 'closed';
    if (limited && this.pending >= MAX_PENDING_PIECES) {
      // What is already queued still gets written; a piece after a missing one could not be.
      this.closed = true;
      return 'behind';
    }
    const index = this.next++;
    this.pending++;
    this.tail = this.tail.then(async () => {
      try {
        if (this.failure === null) {
          await this.takes.append(this.takeId, index, piece);
          this.pieces++;
          this.bytes += piece.size;
          this.onSaved();
        }
      } catch (error) {
        this.failure ??= error;
        this.onFailure(error);
      } finally {
        this.pending--;
      }
    });
    return 'queued';
  }

  drain(): Promise<void> {
    return this.tail;
  }
}

interface Visit {
  readonly promptId: string;
  readonly startMs: number;
  endMs: number | null;
}

interface VoiceCapture {
  readonly pieces: PcmPieces;
  readonly readings: Reading[];
  readonly done: { promise: Promise<void>; resolve: (value: void) => void };
  readonly latencyS: number | null;
}

interface Session {
  readonly id: string;
  readonly scope: TakeScope;
  readonly capture: Capture;
  readonly camera: { recorder: MediaRecorderLike; stopped: Promise<void>; stoppedNow: () => void } | null;
  readonly voice: VoiceCapture | null;
  readonly prompts: readonly TakePrompt[];
  readonly queue: PieceQueue;
  readonly visits: Visit[];
  readonly chunks: Chunk[];
  readonly startedMs: number;
  firstSampleMs: number | undefined;
  cause: Problem | null;
  finalising: Promise<TakeResult> | null;
  readonly locks: HeldLock[];
  endPending: () => void;
}

const idleSnapshot = (blocked: Problem | null): EngineSnapshot => ({
  phase: 'idle',
  capture: null,
  blocked,
  problem: null,
  elsewhere: null,
  meter: false,
  promptId: null,
  take: null,
  result: null,
  recovered: [],
});

class Engine implements RecorderEngine {
  private state: EngineSnapshot;
  private readonly listeners = new Set<() => void>();
  private readonly levelListeners = new Set<(level: number) => void>();
  private currentLevel = 0;
  private scope: TakeScope | null = null;
  private attempt: Attempt | null = null;
  private preview: Capture | null = null;
  private session: Session | null = null;
  private readonly recoveries = new Map<string, Promise<void>>();
  private readonly stopPageHide: () => void;
  private disposed = false;

  constructor(private readonly d: EngineDeps) {
    this.state = idleSnapshot(this.blocker());
    this.stopPageHide = d.onPageHide(() => this.pageHidden());
  }

  getSnapshot = (): EngineSnapshot => this.state;

  subscribe = (listener: () => void): (() => void) => {
    this.listeners.add(listener);
    return () => this.listeners.delete(listener);
  };

  level = (): number => this.currentLevel;

  onLevel = (listener: (level: number) => void): (() => void) => {
    this.levelListeners.add(listener);
    return () => this.levelListeners.delete(listener);
  };

  liveStream(): MediaStreamLike | null {
    return (this.session?.capture ?? this.attempt?.capture ?? this.preview)?.stream ?? null;
  }

  // ------------------------------------------------------------ state plumbing

  private set(change: Partial<EngineSnapshot>): void {
    this.state = { ...this.state, ...change };
    for (const listener of [...this.listeners]) {
      try {
        listener();
      } catch (error) {
        // A panel that throws must not take the recording down with it; it is still reported.
        queueMicrotask(() => {
          throw error;
        });
      }
    }
  }

  private setLevel(level: number): void {
    this.currentLevel = level;
    for (const listener of [...this.levelListeners]) listener(level);
  }

  private blocker(): Problem | null {
    if (!this.d.locks) return NO_LOCKS;
    return this.scope ? null : NO_SCOPE;
  }

  setScope(scope: EngineScope | undefined): Promise<void> {
    if (this.disposed) return Promise.resolve();
    this.scope = scope ? { personId: scope.person, workspaceId: scope.workspace, projectId: scope.project } : null;
    this.set({ blocked: this.blocker() });
    if (!this.scope || !this.d.locks) return Promise.resolve();
    const key = `${this.scope.personId}\n${this.scope.workspaceId}\n${this.scope.projectId}`;
    let recovery = this.recoveries.get(key);
    if (!recovery) {
      recovery = this.recover(this.scope);
      this.recoveries.set(key, recovery);
    }
    return recovery;
  }

  // ------------------------------------------------------------------ preview

  async openPreview(request: CaptureRequest): Promise<void> {
    if (this.disposed || !['idle', 'preview', 'finished'].includes(this.state.phase)) return;
    this.closePreview();
    const attempt = new Attempt(null);
    this.attempt = attempt;
    this.set({ phase: 'asking', capture: request.capture, problem: null, elsewhere: null, result: null });
    try {
      const capture = await this.openCapture(request, attempt);
      if (!capture) return;
      attempt.commit();
      this.attempt = null;
      this.preview = capture;
      this.set({ phase: 'preview', meter: capture.meter });
    } catch (error) {
      if (!attempt.dead) await this.abandon(attempt, this.problemOf(error));
    }
  }

  private closePreview(): void {
    if (!this.preview) return;
    this.preview.release();
    this.preview = null;
    this.setLevel(0);
    this.set({ phase: 'idle', capture: null, meter: false });
  }

  // ---------------------------------------------------------------- devices

  /** Ask for the devices and make them ready. `null` when the attempt was called off while waiting. */
  private async openCapture(request: CaptureRequest, attempt: Attempt): Promise<Capture | null> {
    let stream: MediaStreamLike;
    try {
      stream = await this.d.mediaDevices.getUserMedia(captureConstraints(request.capture, request.devices));
    } catch (error) {
      throw new ProblemError(deviceProblem(error, request.capture));
    }
    const capture = new Capture(request.capture, captureKey(request), stream);
    // If the person has already pressed Cancel, this releases the stream at once.
    attempt.own(() => capture.release());
    if (attempt.dead) return null;
    attempt.capture = capture;
    capture.onLost = () => this.deviceLost(capture);
    if (request.capture === 'camera') {
      capture.stopTap = this.d.tapFrames(stream, (captureMs) => this.frameSeen(capture, captureMs));
    }
    await this.openAudio(capture, request.capture === 'voice');
    return attempt.dead ? null : capture;
  }

  /**
   * The audio graph: the microphone through the capture worklet. A voice take
   * cannot exist without it. A camera take records through MediaRecorder and
   * only loses its level meter.
   */
  private async openAudio(capture: Capture, required: boolean): Promise<void> {
    const { audio, timers } = this.d;
    try {
      const context = audio.createContext();
      capture.context = context;
      if ((await within(timers, AUDIO_START_TIMEOUT_MS, context.resume())) === TIMED_OUT) {
        throw new ProblemError(AUDIO_BLOCKED);
      }
      if (!context.audioWorklet) throw new Error('this browser has no audio worklets');
      const url = audio.createObjectUrl(new Blob([WORKLET_SOURCE], { type: 'text/javascript' }));
      try {
        await context.audioWorklet.addModule(url);
      } finally {
        audio.revokeObjectUrl(url);
      }
      const node = audio.createWorkletNode(context, {
        channelCount: 1,
        channelCountMode: 'explicit',
        outputChannelCount: [1],
      });
      const source = context.createMediaStreamSource(capture.stream);
      source.connect(node);
      // The processor writes no output, so this plays silence; a node nothing pulls on is not run.
      node.connect(context.destination);
      node.port.onmessage = ({ data }) => this.workletMessage(capture, data);
      capture.graph = { node, source };
    } catch (error) {
      if (!required) return;
      throw error instanceof ProblemError
        ? error
        : new ProblemError({
            code: 'no-voice-capture',
            message: `This browser could not start voice capture (${messageOf(error)}). Record with the camera instead, or use a current Chrome or Edge.`,
          });
    }
  }

  private deviceLost(capture: Capture): void {
    const session = this.session;
    if (session?.capture === capture) {
      if (!session.finalising) void this.beginStop(session, DEVICE_LOST);
    } else if (this.attempt?.capture === capture) {
      void this.abandon(this.attempt, { ...DEVICE_LOST, message: 'The camera or microphone stopped working or was unplugged.' });
    } else if (this.preview === capture) {
      this.closePreview();
      this.set({ problem: { ...DEVICE_LOST, message: 'The camera or microphone stopped working or was unplugged.' } });
    }
  }

  private frameSeen(capture: Capture, captureMs: number): void {
    const deliveredMs = this.d.now();
    const session = this.session;
    if (!session || session.capture !== capture) {
      capture.framesBeforeStart = true;
      return;
    }
    // Only a tap that was already delivering before `start()` can say which frame the file begins with.
    if (session.firstSampleMs === undefined && capture.framesBeforeStart && deliveredMs >= session.startedMs) {
      session.firstSampleMs = captureMs;
      capture.stopTap?.();
      capture.stopTap = null;
    }
  }

  private workletMessage(capture: Capture, message: WorkletMessage): void {
    const arrivedMs = this.d.now();
    const session = this.session;
    if (message === 'done') {
      if (session?.capture === capture) session.voice?.done.resolve();
      return;
    }
    this.setLevel(levelOf(message.peak));
    if (message.block && session?.capture === capture && session.voice) {
      this.voiceBlock(session.voice, message.block, arrivedMs);
    }
  }

  // ---------------------------------------------------------------- abandoning

  /** A request failed or was called off: release everything it held and go back to idle. */
  private async abandon(
    attempt: Attempt,
    problem: Problem | null,
    elsewhere: RecordingElsewhere | null = null,
  ): Promise<void> {
    if (this.attempt !== attempt) return;
    this.attempt = null;
    this.setLevel(0);
    this.set({
      phase: 'idle',
      capture: null,
      meter: false,
      promptId: null,
      ...(problem ? { problem, elsewhere } : {}),
    });
    await attempt.kill();
  }

  private problemOf(error: unknown): Problem {
    return error instanceof ProblemError
      ? error.problem
      : { code: 'unexpected', message: `Something went wrong before recording started: ${messageOf(error)}` };
  }

  // -------------------------------------------------------------------- start

  async start(request: StartRequest): Promise<void> {
    if (this.disposed || !['idle', 'preview', 'finished'].includes(this.state.phase)) return;
    const blocked = this.blocker();
    if (blocked) {
      this.set({ blocked, problem: blocked });
      return;
    }
    const format = request.capture === 'camera' ? chooseRecordingFormat(this.d.isTypeSupported) : null;
    if (request.capture === 'camera' && !format) {
      this.set({ problem: NO_FORMAT });
      return;
    }
    const prompts = freezeCopy(request.prompts);
    if (request.promptId !== null && !prompts.some((prompt) => prompt.id === request.promptId)) {
      throw new RangeError(`The card ${request.promptId} is not one of the take's prompts.`);
    }
    const scope = this.scope as TakeScope;
    const locks = this.d.locks as NonNullable<EngineDeps['locks']>;
    const attempt = new Attempt(request.promptId);
    attempt.prompts = prompts;
    this.attempt = attempt;
    // A preview of the same devices is used as it is: no second permission, no second camera light.
    const reuse = this.preview?.key === captureKey(request) ? this.preview : null;
    if (reuse) {
      this.preview = null;
      attempt.capture = reuse;
      attempt.own(() => reuse.release());
    } else {
      this.closePreview();
    }
    this.set({
      phase: reuse ? 'starting' : 'asking',
      capture: request.capture,
      problem: null,
      elsewhere: null,
      result: null,
      promptId: request.promptId,
    });

    try {
      const captureLock = await tryLock(locks, captureLockName(scope));
      if (captureLock) attempt.own(() => captureLock.release());
      if (attempt.dead) return;
      if (!captureLock) {
        const elsewhere = await this.findElsewhere(scope);
        if (!attempt.dead) await this.abandon(attempt, otherTab(elsewhere), elsewhere);
        return;
      }

      const capture = reuse ?? (await this.openCapture(request, attempt));
      if (!capture || attempt.dead) return;
      this.set({ phase: 'starting', meter: capture.meter });

      // The take's lock comes before the take: a `recording` take with a free lock must mean its writer is gone.
      const id = this.d.newId();
      const takeLock = await tryLock(locks, takeLockName(id));
      if (!takeLock) throw new Error('a new take id is already locked');
      attempt.own(() => takeLock.release());
      if (attempt.dead) return;

      const mime = format ?? pcmMime(VOICE_FORMAT);
      const begun = await this.d.takes.begin({
        id,
        scope,
        scriptId: request.script.id,
        scriptVersion: request.script.version,
        prompts,
        capture: request.capture,
        mime,
      });
      attempt.own(() => this.discardIfEmpty(id));
      if (attempt.dead) return;

      // Nothing below waits: from here the take is recording, or this throws and the attempt is undone.
      const session = this.launch(attempt, capture, format, id, scope, prompts, [captureLock, takeLock]);
      session.endPending = this.d.pendingWork.begin({
        status: 'Recording',
        stop: async () => {
          await this.stop();
        },
      });
      attempt.commit();
      this.attempt = null;
      this.session = session;
      this.set({
        phase: 'recording',
        meter: capture.meter,
        take: { id, scriptId: request.script.id, startedAt: begun.started_at, piecesSaved: 0, bytesSaved: 0 },
      });
    } catch (error) {
      if (!attempt.dead) await this.abandon(attempt, this.problemOf(error));
    }
  }

  /** Begin capturing. Synchronous and all-or-nothing: the card mark opens and the recorder starts on the same line. */
  private launch(
    attempt: Attempt,
    capture: Capture,
    format: string | null,
    id: string,
    scope: TakeScope,
    prompts: readonly TakePrompt[],
    locks: HeldLock[],
  ): Session {
    const queue = new PieceQueue(
      this.d.takes,
      id,
      () => this.pieceSaved(id),
      (error) => this.writeFailed(id, error),
    );
    const camera = format ? this.makeRecorder(capture, format) : null;
    const voice = camera ? null : this.makeVoice(capture, (piece) => this.accept(session, piece));
    const startedMs = this.d.now();
    const session: Session = {
      id,
      scope,
      capture,
      camera,
      voice,
      prompts,
      queue,
      visits: [],
      chunks: [],
      startedMs,
      firstSampleMs: undefined,
      cause: null,
      finalising: null,
      locks,
      endPending: () => undefined,
    };
    if (attempt.promptId !== null) session.visits.push({ promptId: attempt.promptId, startMs: startedMs, endMs: null });
    if (camera) {
      this.wireRecorder(session, camera.recorder);
      camera.recorder.start(PIECE_MS);
    } else if (voice) {
      this.wireVoice(session, voice, capture);
      capture.graph?.node.port.postMessage('keep');
    }
    capture.stopAwake = this.d.keepAwake();
    return session;
  }

  private makeRecorder(capture: Capture, format: string): NonNullable<Session['camera']> {
    const recorder = this.d.createRecorder(capture.stream, recorderOptions(format));
    const stopped = deferred();
    return { recorder, stopped: stopped.promise, stoppedNow: () => stopped.resolve() };
  }

  private makeVoice(capture: Capture, onPiece: (piece: Blob) => void): VoiceCapture {
    const context = capture.context as AudioContextLike;
    const track = capture.stream.getAudioTracks()[0];
    const input = track?.getSettings().latency;
    return {
      readings: [],
      done: deferred(),
      latencyS: finite(context.baseLatency) && finite(input) ? context.baseLatency + input : null,
      pieces: createPcmPieces({
        format: VOICE_FORMAT,
        pieceSamples: VOICE_FORMAT.rate * VOICE_PIECE_SECONDS,
        onPiece,
      }),
    };
  }

  private wireRecorder(session: Session, recorder: MediaRecorderLike): void {
    recorder.ondataavailable = (event: RecorderDataEvent) => {
      const arrivedMs = this.d.now();
      if (event.data.size === 0) return;
      session.chunks.push({ arrivedMs, ...(finite(event.timecode) ? { timecodeMs: event.timecode } : {}) });
      this.accept(session, event.data);
    };
    recorder.onerror = () => this.fail(session, RECORDER_ERROR);
    recorder.onstop = () => {
      session.camera?.stoppedNow();
      if (!session.finalising) this.fail(session, RECORDER_STOPPED);
    };
  }

  private wireVoice(session: Session, voice: VoiceCapture, capture: Capture): void {
    const node = capture.graph?.node;
    if (!node) return;
    node.onprocessorerror = () => {
      this.fail(session, AUDIO_ERROR);
      voice.done.resolve();
    };
  }

  private voiceBlock(voice: VoiceCapture, block: Float32Array, arrivedMs: number): void {
    voice.pieces.write(block);
    const last = voice.readings[voice.readings.length - 1];
    if (!last || arrivedMs - last.atMs >= READING_INTERVAL_MS) {
      voice.readings.push({ atMs: arrivedMs, samples: voice.pieces.samples });
    }
  }

  /** A piece is ready: queue it for the disk. */
  private accept(session: Session, piece: Blob): void {
    const verdict = session.queue.push(piece, !session.finalising);
    if (verdict === 'behind') this.fail(session, WRITES_BEHIND);
  }

  private pieceSaved(id: string): void {
    const session = this.session;
    if (session?.id !== id || !this.state.take) return;
    this.set({ take: { ...this.state.take, piecesSaved: session.queue.pieces, bytesSaved: session.queue.bytes } });
  }

  private writeFailed(id: string, error: unknown): void {
    if (this.session?.id === id) this.fail(this.session, writeProblem(error));
  }

  /** Stop, once, for this reason. A failure that arrives during a stop only supplies the reason if there is none yet. */
  private fail(session: Session, problem: Problem): void {
    if (this.session !== session) return;
    if (session.finalising) session.cause ??= problem;
    else void this.beginStop(session, problem);
  }

  /** Remove a take that never got a piece: it holds nothing, and a recovery would find nothing in it. */
  private async discardIfEmpty(id: string): Promise<void> {
    try {
      const take = await this.d.takes.get(id);
      if (take && take.pieces.count === 0) await this.d.takes.remove(id);
    } catch {
      // The row stays marked `recording` with no lock and no pieces: the next open's recovery removes it.
    }
  }

  // ---------------------------------------------------------------- the cards

  showCard(promptId: string): boolean {
    const at = this.d.now();
    const session = this.session;
    if (session && !session.finalising) {
      if (!session.prompts.some((prompt) => prompt.id === promptId)) return false;
      const open = session.visits[session.visits.length - 1];
      if (open?.promptId === promptId) return true;
      if (open) open.endMs = at;
      session.visits.push({ promptId, startMs: at, endMs: null });
      this.set({ promptId });
      return true;
    }
    const attempt = this.attempt;
    if (attempt && this.state.phase !== 'recording' && this.state.phase !== 'stopping') {
      if (!attempt.prompts.some((prompt) => prompt.id === promptId)) return false;
      attempt.promptId = promptId;
      this.set({ promptId });
      return true;
    }
    return false;
  }

  // --------------------------------------------------------------------- stop

  stop(): Promise<TakeResult | null> {
    switch (this.state.phase) {
      case 'asking':
      case 'starting': {
        const attempt = this.attempt as Attempt;
        return this.abandon(attempt, null).then(() => null);
      }
      case 'preview':
        this.closePreview();
        return Promise.resolve(null);
      case 'recording':
      case 'stopping':
        return this.beginStop(this.session as Session, null);
      default:
        return Promise.resolve(this.state.result);
    }
  }

  dismiss(): void {
    const finished = this.state.phase === 'finished';
    this.set({
      ...(finished ? { phase: 'idle' as const, capture: null } : {}),
      result: null,
      problem: null,
      elsewhere: null,
      recovered: [],
    });
  }

  async dispose(): Promise<void> {
    if (this.disposed) return;
    this.disposed = true;
    this.stopPageHide();
    const session = this.session;
    if (session) await this.beginStop(session, DISPOSED);
    else await this.stop();
    this.listeners.clear();
    this.levelListeners.clear();
  }

  private pageHidden(): void {
    const session = this.session;
    if (session && !session.finalising) void this.beginStop(session, CLOSED);
    else if (!session) void this.stop();
  }

  /**
   * The synchronous start of a stop: the phase, the end time, the open card and
   * the recorder's own stop all happen on this one turn, so a card change or a
   * second Stop that arrives next sees a take that is already stopping.
   */
  private beginStop(session: Session, cause: Problem | null): Promise<TakeResult> {
    if (session.finalising) return session.finalising;
    session.cause = cause;
    const endMs = this.d.now();
    const open = session.visits[session.visits.length - 1];
    if (open) open.endMs = endMs;
    // `endMs` is read on the line before the recorder is stopped, as clock.ts requires.
    if (session.camera) {
      const { recorder } = session.camera;
      try {
        if (recorder.state !== 'inactive') recorder.stop();
      } catch (error) {
        session.cause ??= { ...RECORDER_ERROR, message: `${RECORDER_ERROR.message} (${messageOf(error)})` };
      }
    } else {
      session.capture.graph?.node.port.postMessage('stop');
    }
    session.finalising = this.finalise(session, endMs);
    // Announced last: a listener that calls Stop from inside it finds the stop already under way.
    this.set({ phase: 'stopping' });
    return session.finalising;
  }

  private async finalise(session: Session, endMs: number): Promise<TakeResult> {
    let result: TakeResult;
    try {
      await this.awaitLastPiece(session);
      const report = describeRecording(
        session.camera ? session.camera.recorder : { mimeType: 'audio/wav' },
        session.capture.stream,
      );
      // The devices go as soon as the last piece is in hand, before the slow part.
      session.capture.release();
      this.setLevel(0);
      await this.awaitWrites(session);
      result = await this.seal(session, report, endMs);
    } catch (error) {
      result = await this.salvage(session, error);
    } finally {
      session.capture.release();
      // The take's final state is saved by now; only then may another tab see its lock free.
      for (const lock of session.locks.reverse()) lock.release();
      session.endPending();
    }
    this.session = null;
    this.set({ phase: 'finished', capture: null, meter: false, promptId: null, take: null, result });
    return result;
  }

  private async awaitLastPiece(session: Session): Promise<void> {
    const { timers } = this.d;
    if (session.camera) {
      if ((await within(timers, FLUSH_TIMEOUT_MS, session.camera.stopped)) === TIMED_OUT) session.cause ??= FLUSH_TIMEOUT;
    } else if (session.voice) {
      if ((await within(timers, FLUSH_TIMEOUT_MS, session.voice.done.promise)) === TIMED_OUT) {
        session.cause ??= FLUSH_TIMEOUT;
      }
      session.voice.pieces.flush();
    }
  }

  private async awaitWrites(session: Session): Promise<void> {
    if ((await within(this.d.timers, WRITE_TIMEOUT_MS, session.queue.drain())) !== TIMED_OUT) return;
    session.cause ??= WRITE_STALLED;
    // No write may land after this: the take is read, measured and finished next.
    await this.d.takes.markPartial(session.id, WRITE_STALLED.message);
  }

  /** Measure, repair, match the cards and finish the take. */
  private async seal(session: Session, report: RecordingReport, endMs: number): Promise<TakeResult> {
    const { takes } = this.d;
    const saved = await takes.get(session.id);
    if (!saved || saved.pieces.count === 0) {
      if (saved) await takes.remove(session.id);
      return { outcome: 'nothing', take: null, reason: session.cause ?? NOTHING_RECORDED, cards: null, lengthNote: null };
    }
    const length = await this.repairSaved(saved);
    let cause = session.cause;
    let take: LocalTake;
    let cards: string | null = null;
    if (length.seconds === null) {
      cause ??= {
        code: 'length-unreadable',
        message: `The recording was kept, but its length could not be read: ${length.note}`,
      };
      take = await takes.markPartial(session.id, cause.message);
    } else {
      const matched = this.matchCards(session, length.seconds, report, endMs);
      cards = matched.cards;
      // One write: a take that stopped early is never seen as complete, not even for a moment.
      take = await takes.finish(session.id, {
        duration_seconds: length.seconds,
        marks: matched.marks,
        audio: { ...report },
        partial_reason: cause?.message ?? null,
        cards_note: cards,
      });
    }
    return { outcome: cause ? 'partial' : 'complete', take, reason: cause, cards, lengthNote: length.note };
  }

  private async salvage(session: Session, error: unknown): Promise<TakeResult> {
    const reason: Problem = session.cause ?? {
      code: 'save-failed',
      message: `The take could not be finished (${messageOf(error)}). Whatever was saved is kept.`,
    };
    // If the store itself is failing there may be nothing to mark; the result still says so.
    const take = await this.d.takes.markPartial(session.id, reason.message).catch(() => null);
    return { outcome: 'partial', take, reason, cards: null, lengthNote: null };
  }

  /**
   * The saved pieces' length, measured; and the repaired copy, saved beside
   * them. A WebM gets its length written in; a WAV gets its header. An MP4 or a
   * WebM that already states its length is its own repaired copy.
   *
   * `unfinished` is for a take that was interrupted: its last piece can stop in
   * the middle of an element, which leaves a file nothing can read a length out
   * of. The half-written tail is dropped — in the repaired copy only, never in
   * the pieces — and the length is read from the last whole frame. A take the
   * person stopped keeps the strict refusal: a cut-off file there is a fault,
   * not something to trim quietly.
   */
  private async repairSaved(take: LocalTake, options: { unfinished?: boolean } = {}): Promise<{ seconds: number | null; note: string | null }> {
    const { takes } = this.d;
    const raw = await takes.read(take.id);
    const pcm = parsePcmMime(take.mime);
    if (pcm) {
      const seconds = pcmSeconds(raw.size, pcm);
      try {
        await takes.saveRepaired(take.id, wavFile(pcm, raw));
      } catch (error) {
        return { seconds, note: `The WAV copy could not be made: ${messageOf(error)}` };
      }
      return { seconds, note: null };
    }
    // A trim that cannot make a readable file changes nothing: the file's own
    // refusal below is the one the person is told about.
    const trimmed = options.unfinished ? await trimUnfinishedWebm(raw) : null;
    const fixed = await writeWebmLength(trimmed?.ok === true && trimmed.status === 'trimmed' ? trimmed.blob : raw);
    if (!fixed.ok) return { seconds: null, note: fixed.message };
    if (fixed.status === 'repaired') await takes.saveRepaired(take.id, fixed.blob);
    return { seconds: fixed.seconds, note: null };
  }

  private matchCards(
    session: Session,
    lengthS: number,
    report: RecordingReport,
    endMs: number,
  ): { marks: TakeMark[]; cards: string | null } {
    // A card shown for no time at all was never seen.
    const visits = session.visits.filter((visit) => (visit.endMs ?? endMs) > visit.startMs);
    if (visits.length === 0) return { marks: [], cards: null };
    const wall: WallMark[] = visits.map((visit, i) => ({
      id: `mark-${i + 1}`,
      startMs: visit.startMs,
      endMs: visit.endMs ?? endMs,
    }));
    const result = session.camera
      ? this.mapCamera(session, wall, lengthS, report, endMs)
      : this.mapVoice(session, wall, lengthS);
    if (!result.ok) {
      return {
        marks: [],
        cards: `The card times could not be matched to the recording (${result.detail}), so the take has no card marks.`,
      };
    }
    const promptOf = new Map(wall.map((mark, i) => [mark.id, visits[i].promptId]));
    return {
      cards: null,
      marks: result.marks
        .filter((mark) => mark.end > mark.start)
        .map((mark) => ({ id: mark.id, prompt_id: promptOf.get(mark.id) as string, start: mark.start, end: mark.end })),
    };
  }

  private mapCamera(
    session: Session,
    wall: WallMark[],
    lengthS: number,
    report: RecordingReport,
    endMs: number,
  ): ClockResult {
    const frameRate = report.video?.frameRate;
    // The browser either gives a timecode for every piece or for none.
    const timed = session.chunks.every((chunk) => finite(chunk.timecodeMs));
    return mapWebmMarks(
      {
        startedMs: session.startedMs,
        ...(session.firstSampleMs === undefined ? {} : { firstSampleMs: session.firstSampleMs }),
        chunks: timed ? session.chunks : session.chunks.map((chunk) => ({ arrivedMs: chunk.arrivedMs })),
        endMs,
        lengthS,
        frameS: finite(frameRate) ? 1 / frameRate : 1 / 15,
      },
      wall,
    );
  }

  private mapVoice(session: Session, wall: WallMark[], lengthS: number): ClockResult {
    const voice = session.voice as VoiceCapture;
    // What was saved is what the file holds; a reading past it counts samples that never reached the disk.
    const totalSamples = Math.round(lengthS * VOICE_FORMAT.rate);
    return mapWavMarks(
      {
        readings: voice.readings.filter((reading) => reading.samples <= totalSamples),
        sampleRate: VOICE_FORMAT.rate,
        totalSamples,
        latencyS: voice.latencyS,
      },
      wall,
    );
  }

  // ----------------------------------------------------------------- tabs

  private async findElsewhere(scope: TakeScope): Promise<RecordingElsewhere | null> {
    const locks = this.d.locks as NonNullable<EngineDeps['locks']>;
    try {
      for (const take of await this.d.takes.list(scope)) {
        if (take.state !== 'recording') continue;
        const held = await tryLock(locks, takeLockName(take.id));
        if (held) {
          held.release();
          continue;
        }
        return { takeId: take.id, scriptId: take.scriptId, startedAt: take.started_at };
      }
    } catch {
      // The takes could not be listed; the message then says only that another tab is recording.
    }
    return null;
  }

  /**
   * Takes of this scope marked `recording` whose lock is free belong to a tab
   * that is gone. Each is marked partial, and its length repaired where possible.
   */
  private async recover(scope: TakeScope): Promise<void> {
    const locks = this.d.locks as NonNullable<EngineDeps['locks']>;
    const found: RecoveredTake[] = [];
    let listed: readonly LocalTake[];
    try {
      listed = await this.d.takes.list(scope);
    } catch (error) {
      this.set({
        problem: {
          code: 'unexpected',
          message: `Takes left over by a closed tab could not be checked: ${messageOf(error)}`,
        },
      });
      return;
    }
    for (const take of listed) {
      if (take.state !== 'recording') continue;
      const held = await tryLock(locks, takeLockName(take.id));
      // Still being written (or recovered) by a live tab: not ours to touch.
      if (!held) continue;
      try {
        found.push(await this.recoverOne(take));
      } catch (error) {
        found.push({ id: take.id, take: null, note: `This take could not be recovered: ${messageOf(error)}` });
      } finally {
        held.release();
      }
    }
    if (found.length > 0) this.set({ recovered: [...this.state.recovered, ...found] });
  }

  private async recoverOne(interrupted: LocalTake): Promise<RecoveredTake> {
    const { takes } = this.d;
    let take = await takes.recoverInterrupted(interrupted.id);
    if (take.pieces.count === 0) {
      await takes.remove(take.id);
      return { id: take.id, take: null, note: 'It had recorded nothing, so it was removed.' };
    }
    const length = await this.repairSaved(take, { unfinished: true });
    if (length.seconds !== null) {
      take = await takes.finish(take.id, {
        duration_seconds: length.seconds,
        marks: take.marks,
        audio: take.audio,
        partial_reason: INTERRUPTED_REASON,
      });
    }
    return { id: take.id, take, note: length.note };
  }
}

function captureKey(request: CaptureRequest): string {
  return `${request.capture}|${request.devices?.microphoneId ?? ''}|${request.devices?.cameraId ?? ''}`;
}

function otherTab(elsewhere: RecordingElsewhere | null): Problem {
  const since = elsewhere
    ? ` (started at ${new Date(elsewhere.startedAt).toLocaleTimeString([], { hour: 'numeric', minute: '2-digit' })})`
    : '';
  return {
    code: 'other-tab',
    message: `Recording is already running in another browser tab${since}, or is about to start there. Stop it in that tab, or close that tab, before recording here.`,
  };
}
