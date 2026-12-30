/**
 * What the Recorder panel keeps about a recording outside any one view: the
 * frozen reading list, which card is showing, the 3, 2, 1, and the recovered
 * takes nobody has been told about yet.
 *
 * It lives beside the engine, in the editor session, for the same reason the
 * engine does: the panel can be hidden, taken full screen or drawn again in the
 * middle of a take, and none of that may lose the words in front of the reader.
 * The engine records; this decides when it is asked to, and what is on screen
 * for each card.
 */
import type { CaptureKind, ChosenInputs } from '../../audioSettings';
import type { EnginePhase, RecorderEngine, RecoveredTake } from '../../engine';
import type { ReadyToRecord } from '../../session';
import { buildRun, scopeSummary, type Run, type ScopeChoice } from './run';

/** The count before a take starts: three, two, one, one second each. */
export const COUNTDOWN_FROM = 3;
export const COUNTDOWN_STEP_MS = 1000;

export interface FlowState {
  /** The script is being stored before anything is asked of the devices. */
  readonly saving: boolean;
  /** Why recording did not start: the script could not be stored, or there was nothing to read. */
  readonly refused: readonly string[] | null;
  /** The number on screen during the count, or `null` when there is no count. */
  readonly count: number | null;
  /** The frozen reading list, from the click on Record until Done. */
  readonly run: Run | null;
  /** The card showing, as a place in `run.cards`. */
  readonly index: number;
  /** When recording began, as `Date.now()`; the take's clock. */
  readonly takeSince: number | null;
  /** When the card now showing came up; the card's clock. */
  readonly cardSince: number | null;
  /** Takes left over by a closed tab, found by this one, that nobody has been told about yet. */
  readonly recovered: readonly RecoveredTake[];
}

export interface BeginRequest {
  readonly capture: CaptureKind;
  readonly devices: ChosenInputs;
  readonly choice: ScopeChoice;
  /** Store the script and say which version of it is stored. */
  readonly ready: () => Promise<ReadyToRecord>;
}

export interface RecordFlow {
  getSnapshot(): FlowState;
  subscribe(listener: () => void): () => void;
  /** Store the script, freeze it, count down, then start the engine. Does nothing while one is under way. */
  begin(request: BeginRequest): Promise<void>;
  /** Call off the saving or the count, before anything is recorded. */
  cancel(): void;
  /** Show the card at this place, if the engine is taking it. */
  go(to: number): void;
  /** Done with the take: forget the reading list and the result. */
  finish(): void;
  /** These recovered takes have been told to the person. */
  acknowledge(ids: readonly string[]): void;
}

const IDLE: FlowState = {
  saving: false,
  refused: null,
  count: null,
  run: null,
  index: 0,
  takeSince: null,
  cardSince: null,
  recovered: [],
};

export function createRecordFlow(engine: RecorderEngine): RecordFlow {
  let state: FlowState = IDLE;
  const listeners = new Set<() => void>();
  let ticket = 0;
  let timer: number | undefined;
  let phase: EnginePhase = engine.getSnapshot().phase;
  const seen = new Set<string>();

  const set = (change: Partial<FlowState>): void => {
    state = { ...state, ...change };
    for (const listener of [...listeners]) listener();
  };

  engine.subscribe(() => {
    const snapshot = engine.getSnapshot();
    const before = phase;
    phase = snapshot.phase;
    // Each recovered take is picked up once, however often the engine says it again, and
    // stays picked up after the person has been told, so it is announced once and no more.
    const fresh = snapshot.recovered.filter((take) => !seen.has(take.id));
    for (const take of fresh) seen.add(take.id);
    if (fresh.length > 0) set({ recovered: [...state.recovered, ...fresh] });
    if (phase === 'recording' && before !== 'recording') {
      const now = Date.now();
      set({ takeSince: now, cardSince: now });
    }
    // An attempt that ended without recording (cancelled, refused, another tab): the words go.
    if (phase === 'idle' && state.run !== null && state.count === null && !state.saving) {
      set({ run: null, index: 0, takeSince: null, cardSince: null });
    }
  });

  async function launch(mine: number, run: Run, devices: ChosenInputs): Promise<void> {
    set({ count: null });
    await engine.start({
      capture: run.capture,
      devices,
      script: { id: run.scriptId, version: run.scriptVersion },
      prompts: run.prompts,
      promptId: run.cards[state.index]?.promptId ?? null,
    });
    // The attempt ended without a take under way: nothing is being read any more.
    if (mine === ticket && engine.getSnapshot().phase === 'idle') set({ run: null, index: 0 });
  }

  function countDown(mine: number, run: Run, devices: ChosenInputs, from: number): void {
    set({ count: from });
    timer = window.setTimeout(() => {
      if (mine !== ticket) return;
      if (from > 1) countDown(mine, run, devices, from - 1);
      else void launch(mine, run, devices);
    }, COUNTDOWN_STEP_MS);
  }

  return {
    getSnapshot: () => state,
    subscribe(listener) {
      listeners.add(listener);
      return () => listeners.delete(listener);
    },

    async begin(request) {
      if (state.saving || state.count !== null || state.run !== null) return;
      const mine = ++ticket;
      set({ saving: true, refused: null });
      const ready = await request.ready();
      // Called off while the script was being stored: nothing more happens.
      if (mine !== ticket) return;
      if (!ready.ok) {
        set({ saving: false, refused: ready.problems });
        return;
      }
      const run = buildRun(ready.script, request.choice, ready, request.capture);
      if (run === null) {
        set({
          saving: false,
          refused: [scopeSummary(ready.script, request.choice).reason ?? 'There is nothing to record.'],
        });
        return;
      }
      set({ saving: false, run, index: 0, takeSince: null, cardSince: null });
      countDown(mine, run, request.devices, COUNTDOWN_FROM);
    },

    cancel() {
      if (!state.saving && state.count === null) return;
      ticket += 1;
      window.clearTimeout(timer);
      set({ saving: false, count: null, run: null, index: 0 });
    },

    go(to) {
      const run = state.run;
      if (run === null || !['asking', 'starting', 'recording'].includes(phase)) return;
      const at = Math.max(0, Math.min(run.cards.length - 1, to));
      if (at === state.index) return;
      if (!engine.showCard(run.cards[at]!.promptId)) return;
      set({ index: at, cardSince: Date.now() });
    },

    finish() {
      ticket += 1;
      window.clearTimeout(timer);
      engine.dismiss();
      set({ saving: false, refused: null, count: null, run: null, index: 0, takeSince: null, cardSince: null });
    },

    acknowledge(ids) {
      const told = new Set(ids);
      set({ recovered: state.recovered.filter((take) => !told.has(take.id)) });
    },
  };
}
