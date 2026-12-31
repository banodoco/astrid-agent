/**
 * The copy of a finished take that goes to the person's Downloads folder, and the
 * one preference that decides whether a copy is made at all.
 *
 * The bytes and the file name are the same ones the Download button beside a take
 * uses, because it is the same function: what a person gets without asking is the
 * file they would have got by pressing Download — the length-repaired copy when
 * there is one, otherwise the pieces as they were saved. The bytes are handed to
 * the browser as they are; a blob of stored pieces is made of the pieces, so the
 * recording is not read into this page a second time.
 *
 * **Exactly one copy per take.** The outcome of each take is kept here, keyed by
 * the store the take lives in, and a take is started only once however often the
 * panel is drawn again, hidden, or pointed at another project — nothing about the
 * download lives in a view. A copy is started once and its outcome is read by
 * whoever is on screen when it lands.
 *
 * **A download is a request, not a result.** The browser takes the file and never
 * says whether it was written, so a copy that has been handed over is reported as
 * sent and no more than that. If handing it over fails, the take is still saved
 * here and the person is pointed at Download.
 *
 * **A copy never delays a take.** Every take is saved by `localTakes` before any
 * of this runs, and a copy that goes wrong is said in words next to the take
 * rather than raised at it.
 */
import type { LocalTake, LocalTakes } from '../../localTakes';
import { playable } from '../../playable';
import type { ScriptSummary } from '../../records';
import type { FileSink } from '../../services';
import { fileName } from './run';

/**
 * The title a take's file name is built from, worked out exactly as the takes
 * list works it out: the name the script is listed under, or `take` when the
 * script is gone. A copy made without asking and a copy made by pressing
 * Download are then the same file name over the same bytes.
 */
export function scriptTitleFor(summaries: readonly ScriptSummary[] | null, scriptId: string): string {
  const found = (summaries ?? []).find((summary) => summary.documentId === scriptId);
  if (found === undefined) return 'take';
  return found.title === '' ? 'Untitled script' : found.title;
}

/** The two things a copy needs: where the bytes are, and how a file is handed over. */
export interface CopyDeps {
  readonly takes: LocalTakes;
  readonly files: FileSink;
}

/** What became of one take's copy. `null` while none has been asked for. */
export type CopyOutcome = 'working' | 'sent' | 'failed';

/** Said once the browser has been handed the file. */
export const COPY_SENT = 'A copy was sent to your Downloads folder.';

/** Said when the file could not be handed over. The take is kept either way. */
export const COPY_FAILED = 'The copy to Downloads did not start. The take is still saved here; use Download to save one.';

/** The words of the checkbox in the setup. */
export const COPY_LABEL = 'Save a copy to Downloads after each take';

/** Where that checkbox is remembered. Only `off` is written: on is what a browser that says nothing gets. */
const COPY_KEY = 'astrid.recorder.copy-to-downloads.v1';

interface CopyState {
  readonly outcomes: Map<string, CopyOutcome>;
  readonly listeners: Set<() => void>;
}

/**
 * One set of outcomes per store: a fresh store in a test starts empty, and the
 * panel's own store lasts as long as the editor session does.
 */
const states = new WeakMap<LocalTakes, CopyState>();

function stateFor(takes: LocalTakes): CopyState {
  let state = states.get(takes);
  if (state === undefined) {
    state = { outcomes: new Map(), listeners: new Set() };
    states.set(takes, state);
  }
  return state;
}

function announce(state: CopyState): void {
  for (const listener of [...state.listeners]) listener();
}

/** Whether a take that finishes should be copied, as this browser was last told. */
export function copyAfterEachTake(): boolean {
  try {
    return window.localStorage.getItem(COPY_KEY) !== 'off';
  } catch {
    // A browser that will not read its storage keeps the default, which is on.
    return true;
  }
}

/** Remember the choice in this browser. A browser that will not write it keeps it for this visit. */
export function rememberCopyAfterEachTake(on: boolean): void {
  try {
    window.localStorage.setItem(COPY_KEY, on ? 'on' : 'off');
  } catch {
    // Nothing to do: the choice still holds until the page is closed.
  }
}

/** What became of this take's copy, or `null` when none was asked for. */
export function copyOutcome(deps: CopyDeps, takeId: string): CopyOutcome | null {
  return stateFor(deps.takes).outcomes.get(takeId) ?? null;
}

/** Called whenever a copy's outcome changes. */
export function subscribeCopies(deps: CopyDeps, listener: () => void): () => void {
  const state = stateFor(deps.takes);
  state.listeners.add(listener);
  return () => state.listeners.delete(listener);
}

/**
 * The one download of a take: the same file and the same name as the Download
 * button. Throws when the file cannot be read or handed over; the caller says so.
 */
export async function downloadTake(deps: CopyDeps, take: LocalTake, scriptTitle: string): Promise<void> {
  const blob = await playable(deps.takes, take);
  deps.files.download(blob, fileName(take, scriptTitle, blob.type || take.mime));
}

/**
 * Ask for this take's copy, once. A take already asked for is left alone, so a
 * view that is drawn again, hidden, or rebuilt for another project cannot send a
 * second file. Nothing is awaited: the caller is never held up by a download.
 */
export function copyTake(deps: CopyDeps, take: LocalTake, scriptTitle: string): void {
  const state = stateFor(deps.takes);
  if (state.outcomes.has(take.id)) return;
  state.outcomes.set(take.id, 'working');
  announce(state);
  void downloadTake(deps, take, scriptTitle).then(
    () => {
      state.outcomes.set(take.id, 'sent');
      announce(state);
    },
    () => {
      state.outcomes.set(take.id, 'failed');
      announce(state);
    },
  );
}
