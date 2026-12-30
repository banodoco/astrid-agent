/**
 * Adding a take to Astrid, and putting a take that is in Astrid on the timeline.
 *
 * Nothing leaves the browser until the person presses Add to Astrid. Then one
 * tab, holding the take's add lock, walks these steps in order:
 *
 * 1. **Store the request** on the local take: the import's operation id, the
 *    take document's id, which file is sent and the stamp that says it is still
 *    the same file, the length and the pixel size. Both ids are derived from the
 *    local take's id, so they are the same on every attempt, even from a tab that
 *    never saw the request. Nothing has been sent yet.
 * 2. **Import** the finished file with that id. The same id and the same bytes
 *    replay the import; the host refuses the same id with other bytes. The file is
 *    chosen once (the repaired copy when there is one) and stored with the request:
 *    a retry sends that file or stops, it never picks again. The ids the import
 *    returned are stored on the request too.
 * 3. **Create the take document** from the frozen words, the marks, the audio
 *    report and the returned ids, under the id stored in step 1. The document is
 *    checked with the pack's own rules and the host's schema check before it is
 *    sent. The surface takes a caller-chosen id and Runtime answers a repeat of the
 *    same document under that id with the same document and a different document
 *    under it with a refusal, so a lost reply is made safe by sending the same
 *    create again, never by searching for a match.
 * 4. **Read it back**, as the project holds it now, with a call of its own, and
 *    compare it with what was sent.
 * 5. **Remove the local copy.** Only after step 4 agreed.
 *
 * Every step can be repeated: a crash, a reload, a lost reply or a second tab
 * leaves one gallery item and one take document and a retry that finishes the
 * job. Anything refused or failed stops the walk and leaves the local copy exactly
 * as it was, playable, with the reason in plain words.
 *
 * The adder keeps what the views show (which take is being added, what went
 * wrong, which timeline placement is under way) outside any view, so leaving the
 * Record view, hiding the panel or drawing it again never interrupts an add.
 */
import type { PanelMediaImportResult, PanelVideoAdapter } from '@astrid/editor-sdk';
import { AUDIO_BITS_PER_SECOND } from './audioSettings';
import { addLockName, tryLock, type LockManagerLike } from './captureLocks';
import type { PendingWorkLike } from './engineDeps';
import type { LocalTake, LocalTakes, TakeAddRequest } from './localTakes';
import { chooseSource, readSource, stampOf, type FileSource } from './playable';
import {
  UNAVAILABLE,
  buildTake,
  clipAppRecorder,
  createTake,
  listTakes,
  readTake,
  sameTake,
  takeDocumentProblems,
  type Take,
  type TakeAudio,
  type TakeDocuments,
  type TakeRecord,
  type TakeSchemaCheck,
} from './takes';
import { fileName } from './views/record/run';

// ------------------------------------------------------------------ the host

/** What the editor offers the panel for adding takes, read when it is used. */
export interface AstridHost {
  /** The project documents surface, or `undefined` when the editor has none. */
  readonly documents: () => TakeDocuments | undefined;
  /** The project the editor has open now, or `null`. */
  readonly projectId: () => string | null;
  /** The panel's video adapter: `importMedia` and `placeMedia` are each optional. */
  readonly video: Pick<PanelVideoAdapter, 'importMedia' | 'placeMedia'> | undefined;
}

/** Whether this editor can store a take in Astrid. */
export function canAdd(host: AstridHost): boolean {
  return host.documents() !== undefined && typeof host.video?.importMedia === 'function';
}

/** Whether this editor can put stored media on the timeline. */
export function canPlace(host: AstridHost): boolean {
  return typeof host.video?.placeMedia === 'function';
}

// ---------------------------------------------------------------- the request

/** The ids the import returned. */
export interface StoredMedia {
  readonly media_id: string;
  readonly generation_id: string;
  readonly variant_id: string;
}

/** The file that is sent, chosen once. */
export interface RequestFile {
  readonly source: FileSource;
  readonly mime: string;
  readonly bytes: number;
  /** Changes whenever the file's bytes could have; the file is still the same while it matches. */
  readonly stamp: string;
  readonly name: string;
}

/** What adding one take will do, and what a retry continues from. Stored on the local take. */
export interface AddRequest extends TakeAddRequest {
  readonly version: 1;
  readonly import_id: string;
  readonly document_id: string;
  readonly file: RequestFile;
  readonly duration_seconds: number;
  readonly width: number | null;
  readonly height: number | null;
  readonly media: StoredMedia | null;
  readonly requested_at: string;
}

const REQUEST_VERSION = 1;

/** Characters the Runtime accepts in an operation id. */
function safe(id: string): string {
  return id.replace(/[^A-Za-z0-9._~-]/g, '-');
}

/** The id the import is made with. Derived from the local take, so every attempt uses the same. */
export function importIdFor(takeId: string): string {
  return `recorder-take-${safe(takeId)}`;
}

/** The id the take document is created under. Derived from the local take, so a lost request costs nothing. */
export function documentIdFor(takeId: string): string {
  return `document:take-${safe(takeId)}`;
}

function isText(value: unknown): value is string {
  return typeof value === 'string' && value !== '';
}

function isObject(value: unknown): value is Record<string, unknown> {
  return typeof value === 'object' && value !== null && !Array.isArray(value);
}

/** The request stored on a take when it is one this version wrote for this take, otherwise `null`. */
export function storedRequest(take: LocalTake): AddRequest | null {
  const request = take.add_request;
  if (!isObject(request) || request.version !== REQUEST_VERSION) return null;
  if (request.import_id !== importIdFor(take.id) || request.document_id !== documentIdFor(take.id)) return null;
  const file = request.file;
  if (
    !isObject(file) ||
    (file.source !== 'repaired' && file.source !== 'saved') ||
    !isText(file.mime) ||
    typeof file.bytes !== 'number' ||
    !isText(file.stamp) ||
    !isText(file.name)
  ) {
    return null;
  }
  const media = request.media;
  if (media !== null) {
    if (!isObject(media) || !isText(media.media_id) || !isText(media.generation_id) || !isText(media.variant_id)) return null;
  }
  if (typeof request.duration_seconds !== 'number') return null;
  return request as unknown as AddRequest;
}

function positiveInteger(value: unknown): number | null {
  return typeof value === 'number' && Number.isInteger(value) && value > 0 ? value : null;
}

/** What the take says about its sound, in the shape a take document keeps. */
function audioOf(take: LocalTake): TakeAudio {
  const report = isObject(take.audio) && isObject(take.audio.audio) ? take.audio.audio : {};
  return {
    requested_bits_per_second: take.capture === 'camera' ? AUDIO_BITS_PER_SECOND : UNAVAILABLE,
    reported_bits_per_second: positiveInteger(report.bitsPerSecond) ?? UNAVAILABLE,
    sample_rate: positiveInteger(report.sampleRate) ?? UNAVAILABLE,
  };
}

/** The picture's pixel size as the browser reported it, for a camera take. */
function sizeOf(take: LocalTake): { readonly width: number | null; readonly height: number | null } {
  const video = isObject(take.audio) && isObject(take.audio.video) ? take.audio.video : null;
  if (take.capture !== 'camera' || video === null) return { width: null, height: null };
  const width = positiveInteger(video.width);
  const height = positiveInteger(video.height);
  return width === null || height === null ? { width: null, height: null } : { width, height };
}

/**
 * The take document a local take makes once its media is stored. Everything in it comes from the
 * local take and the returned ids, so a retry builds the same document.
 */
export function takeDocumentOf(take: LocalTake, media: StoredMedia): Take {
  return buildTake(
    {
      scriptId: take.scriptId,
      scriptVersion: take.scriptVersion,
      recordedAt: take.completed_at ?? take.started_at,
      capture: take.capture,
      completion: take.state === 'partial' ? 'partial' : 'complete',
      media: { kind: 'media', id: media.media_id },
      generation: { kind: 'generation', id: media.generation_id, variant: media.variant_id },
      durationSeconds: take.duration_seconds ?? 0,
      audio: audioOf(take),
      partialReason: take.state === 'partial' ? take.partial_reason : null,
      cardsNote: take.cards_note,
    },
    take.prompts,
    take.marks,
  );
}

/** What the timeline needs to place a take that is in Astrid, or `null` when this take has no stored copy it knows. */
export function placementOf(take: Take): PanelMediaImportResult | null {
  if (take.generation === null || take.generation.variant === null) return null;
  return { mediaId: take.media.id, generationId: take.generation.id, variantId: take.generation.variant };
}

// ------------------------------------------------------------------ outcomes

/** What one press of Add to Astrid came to. */
export type AddOutcome =
  /** The take is in Astrid and was read back. `cleared` is false when the copy on this device is still there. */
  | { readonly kind: 'added'; readonly documentId: string; readonly cleared: boolean; readonly message: string | null }
  /** The take is being added in another tab, or another take is being added in this one. Nothing was done. */
  | { readonly kind: 'busy'; readonly message: string }
  /** The editor is not where the take can be added from. Nothing was done. */
  | { readonly kind: 'not-here'; readonly message: string }
  /** Refused, failed or stopped. The take on this device is as it was, and can be added again. */
  | { readonly kind: 'kept'; readonly message: string; readonly problems: readonly string[] };

/** What the views show of one take being added. */
export type AddState =
  | { readonly kind: 'working'; readonly step: string }
  | { readonly kind: 'problem'; readonly message: string }
  | { readonly kind: 'added'; readonly cleared: boolean; readonly message: string | null };

/** What the views show of one placement on the timeline. */
export type PlaceState =
  | { readonly kind: 'working' }
  | { readonly kind: 'placed'; readonly message: string }
  | { readonly kind: 'refused'; readonly message: string };

export interface AdderSnapshot {
  /** By local take id. */
  readonly adds: ReadonlyMap<string, AddState>;
  /** By take document id. */
  readonly places: ReadonlyMap<string, PlaceState>;
  /** Counts up whenever the takes on this device or in Astrid may have changed. */
  readonly changes: number;
}

/** The takes of one script that Astrid holds. */
export interface AstridTakes {
  readonly records: readonly TakeRecord[];
  /** Takes of this script that Astrid holds but this pack cannot read. */
  readonly unreadable: number;
}

export interface RemoveOutcome {
  readonly removed: boolean;
  readonly message: string | null;
}

export interface TakeAdder {
  subscribe(listener: () => void): () => void;
  getSnapshot(): AdderSnapshot;
  /** Add a take to Astrid. Pressing again while it is under way returns the same walk. */
  add(take: LocalTake, host: AstridHost): Promise<AddOutcome>;
  /** Delete a take from this device, unless it is being added here or in another tab. */
  remove(take: LocalTake): Promise<RemoveOutcome>;
  /** Put a take that is in Astrid on the timeline at the playhead. Pressing again while it is under way does nothing. */
  place(record: TakeRecord, host: AstridHost): Promise<void>;
  /** The takes of one script in the project, newest first. */
  listInAstrid(documents: TakeDocuments, scriptId: string): Promise<AstridTakes>;
}

export interface AdderDeps {
  readonly takes: LocalTakes;
  /** Web Locks, or `null` where the browser has none: adding is then turned off. */
  readonly locks: LockManagerLike | null;
  /** The editor's pending-work service: leaving the page warns, and switching project waits. */
  readonly pendingWork: PendingWorkLike;
  /** The host's compiled check for `schemas/take.v1.json`. */
  readonly check: TakeSchemaCheck;
  readonly now?: () => string;
}

/** The words beside the editor's Stop while a take is being added. */
export const ADDING_STATUS = 'Adding a take to Astrid';

const KEPT = 'The take is still on this device.';

/** The most JSON one take document may be: what the hosted route accepts, which is less than a direct Runtime does. */
export const MAX_TAKE_DOCUMENT_BYTES = 1024 * 1024;

/** Ids as long as the schema allows, standing in for the ones the import has not returned yet. */
const LONGEST_MEDIA: StoredMedia = {
  media_id: 'm'.repeat(200),
  generation_id: 'g'.repeat(200),
  variant_id: 'v'.repeat(200),
};

export const MESSAGES = {
  elsewhere: 'This take is being added in another tab.',
  another: 'Another take is being added. Wait for it to finish, then try again.',
  otherProject: 'This take was recorded in another project. Open that project to add it.',
  noEditor: 'This editor cannot keep takes in Astrid.',
  noLocks: 'This browser cannot stop two tabs adding the same take, so adding is turned off here.',
  gone: 'This take is no longer on this device.',
  noTimeline: 'This editor has no timeline to put a take on.',
  noCopy: 'This take has no stored copy the timeline can use.',
} as const;

/** An error's own words as one sentence. */
function reason(error: unknown): string {
  const text = (error instanceof Error && error.message !== '' ? error.message : String(error)).trim();
  return /[.!?]$/.test(text) ? text : `${text}.`;
}

export function createAdder(deps: AdderDeps): TakeAdder {
  const { takes, check } = deps;
  const now = deps.now ?? (() => new Date().toISOString());
  let snapshot: AdderSnapshot = { adds: new Map(), places: new Map(), changes: 0 };
  const listeners = new Set<() => void>();
  const walks = new Map<string, Promise<AddOutcome>>();
  const stops = new Set<string>();
  const placing = new Set<string>();

  function publish(change: Partial<AdderSnapshot>, bump = false): void {
    snapshot = { ...snapshot, ...change, changes: snapshot.changes + (bump ? 1 : 0) };
    for (const listener of [...listeners]) listener();
  }

  function setAdd(takeId: string, state: AddState | null, bump = false): void {
    const adds = new Map(snapshot.adds);
    if (state === null) adds.delete(takeId);
    else adds.set(takeId, state);
    publish({ adds }, bump);
  }

  function setPlace(documentId: string, state: PlaceState): void {
    publish({ places: new Map(snapshot.places).set(documentId, state) });
  }

  const kept = (message: string, problems: readonly string[] = []): AddOutcome => ({
    kind: 'kept',
    message,
    problems,
  });

  /** One walk of the steps, holding the take's add lock. */
  async function walk(take: LocalTake, host: AstridHost): Promise<AddOutcome> {
    const say = (step: string): void => setAdd(take.id, { kind: 'working', step });
    const stopped = (): AddOutcome | null =>
      stops.has(take.id)
        ? kept(`Stopped. ${KEPT} Add it again to carry on from here.`)
        : null;
    const documents = host.documents();
    const importMedia = host.video?.importMedia;
    if (documents === undefined || typeof importMedia !== 'function') {
      return { kind: 'not-here', message: MESSAGES.noEditor };
    }

    // What is on this device now, read under the lock: another tab may have finished the add.
    let local = await takes.get(take.id);
    const documentId = documentIdFor(take.id);
    if (local === null) {
      const found = await readTake(documents, documentId, check);
      return found.status === 'loaded'
        ? { kind: 'added', documentId, cleared: true, message: null }
        : kept(MESSAGES.gone);
    }
    if (local.scope.projectId !== host.projectId()) return { kind: 'not-here', message: MESSAGES.otherProject };
    if (local.state === 'recording') return kept('This take is still being recorded, so it cannot be added yet.');
    if (local.duration_seconds === null || !(local.duration_seconds > 0)) {
      return kept(`The length of this take could not be read, so it cannot be added to Astrid yet. ${KEPT}`);
    }

    // Before anything is stored or sent: would the take document be accepted, and fit? The ids the import
    // returns are not known yet, so the longest the schema allows are used. A take that could not be
    // stored must not leave a recording in the gallery.
    const trial = takeDocumentOf(local, LONGEST_MEDIA);
    const trialProblems = takeDocumentProblems(trial, check);
    if (trialProblems.length > 0) {
      return kept(`This take cannot be stored in Astrid as it is, so nothing was sent. ${trialProblems[0]!} ${KEPT}`, trialProblems);
    }
    if (new TextEncoder().encode(JSON.stringify(trial)).length > MAX_TAKE_DOCUMENT_BYTES) {
      return kept(`This take holds too many words and marks to be kept in Astrid as one take, so nothing was sent. ${KEPT}`);
    }

    // A take already stored under this take's id must be this take, or nothing is sent: a recording
    // imported for a take that cannot be stored would be left in the gallery with no take beside it.
    let existing: unknown = null;
    try {
      existing = (await documents.get(documentId)).content;
    } catch (error) {
      if ((error as { status?: unknown } | null)?.status !== 404) {
        return kept(`Astrid did not answer when asked about this take. ${reason(error)} Nothing was sent. ${KEPT}`);
      }
    }
    if (existing !== null) {
      const unreadable = takeDocumentProblems(existing, check);
      if (unreadable.length > 0) {
        return kept(
          `Astrid already holds something under this take's name that is not a take this panel can read, so nothing was sent. ${KEPT}`,
          unreadable,
        );
      }
      if (!sameTake({ ...(existing as Take), media: null, generation: null }, { ...trial, media: null, generation: null })) {
        return kept(`Astrid already holds a different take for this recording, so nothing was sent. ${KEPT}`);
      }
    }

    // 1. Store the request, before anything is sent.
    say('Getting the take ready…');
    let request = storedRequest(local);
    if (request === null) {
      const source = chooseSource(local);
      const blob = await readSource(takes, local, source);
      if (blob === null) return kept(`The recording could not be read from this device. ${KEPT}`);
      const size = sizeOf(local);
      request = {
        version: REQUEST_VERSION,
        import_id: importIdFor(local.id),
        document_id: documentId,
        file: {
          source,
          mime: blob.type || local.mime,
          bytes: blob.size,
          stamp: stampOf(local, source) as string,
          name: fileName(local, 'take', blob.type || local.mime),
        },
        duration_seconds: local.duration_seconds,
        width: size.width,
        height: size.height,
        media: null,
        requested_at: now(),
      };
      try {
        local = await takes.setAddRequest(local.id, request);
      } catch (error) {
        return kept(`This device could not save what adding needs, so nothing was sent. ${reason(error)} ${KEPT}`);
      }
    }
    const early = stopped();
    if (early) return early;

    // 2. Import the file that was chosen, with the id that was stored.
    let media = request.media;
    if (media === null) {
      if (stampOf(local, request.file.source) !== request.file.stamp) {
        return kept(`The recording on this device has changed since adding began, so nothing more was sent. ${KEPT}`);
      }
      const blob = await readSource(takes, local, request.file.source);
      if (blob === null || blob.size !== request.file.bytes) {
        return kept(`The recording on this device is not the one adding began with, so nothing more was sent. ${KEPT}`);
      }
      if (local.scope.projectId !== host.projectId()) return { kind: 'not-here', message: MESSAGES.otherProject };
      say('Sending the recording…');
      let imported: PanelMediaImportResult;
      try {
        imported = await importMedia.call(host.video, {
          id: request.import_id,
          name: request.file.name,
          blob,
          durationSeconds: request.duration_seconds,
          ...(request.width !== null && request.height !== null ? { width: request.width, height: request.height } : {}),
        });
      } catch (error) {
        return kept(`Astrid did not take the recording. ${reason(error)} ${KEPT} You can try again.`);
      }
      if (!isText(imported?.mediaId) || !isText(imported?.generationId) || !isText(imported?.variantId)) {
        return kept(`Astrid did not say where it stored the recording. ${KEPT} You can try again.`);
      }
      media = { media_id: imported.mediaId, generation_id: imported.generationId, variant_id: imported.variantId };
      request = { ...request, media };
      try {
        local = await takes.setAddRequest(local.id, request);
      } catch (error) {
        return kept(
          `The recording is in Astrid, but this device could not save that. ${reason(error)} Try again: it will not be sent twice. ${KEPT}`,
        );
      }
    }
    const late = stopped();
    if (late) return late;

    // 3. Create the take document, checked first.
    const document = takeDocumentOf(local, media);
    const problems = takeDocumentProblems(document, check);
    if (problems.length > 0) {
      return kept(`This take cannot be stored in Astrid as it is. ${problems[0]!} ${KEPT}`, problems);
    }
    if (local.scope.projectId !== host.projectId()) return { kind: 'not-here', message: MESSAGES.otherProject };
    say('Saving the take…');
    try {
      const created = await createTake(documents, document, check, request.document_id);
      if (created.status === 'refused') {
        return kept(
          `Astrid already holds a different take for this recording, so nothing was changed. ${KEPT}`,
          created.problems,
        );
      }
    } catch (error) {
      return kept(`Astrid did not answer while saving the take. ${reason(error)} ${KEPT} You can try again.`);
    }

    // 4. Read it back as it is now, with a call of its own, and compare.
    say('Checking it…');
    try {
      const read = await readTake(documents, request.document_id, check);
      if (read.status !== 'loaded') {
        return kept(`Astrid saved the take, but it cannot be read back. ${KEPT}`, read.problems);
      }
      if (!sameTake(read.record.take, document)) {
        return kept(`Astrid saved the take, but what it holds is not what was sent, so the copy here was kept. ${KEPT}`);
      }
    } catch (error) {
      return kept(`The take was saved, but Astrid did not answer when it was checked. ${reason(error)} ${KEPT}`);
    }

    // 5. Only now, clear the copy on this device.
    say('Clearing the copy on this device…');
    try {
      await takes.remove(local.id);
    } catch (error) {
      return {
        kind: 'added',
        documentId: request.document_id,
        cleared: false,
        message: `The take is in Astrid, but its copy on this device could not be cleared. ${reason(error)}`,
      };
    }
    return { kind: 'added', documentId: request.document_id, cleared: true, message: null };
  }

  /** The whole press: the lock, the editor's pending-work entry, and the state the views read. */
  async function attempt(take: LocalTake, host: AstridHost): Promise<AddOutcome> {
    if (deps.locks === null) return { kind: 'not-here', message: MESSAGES.noLocks };
    const held = await tryLock(deps.locks, addLockName(take.id));
    if (held === null) return { kind: 'busy', message: MESSAGES.elsewhere };
    stops.delete(take.id);
    const end = deps.pendingWork.begin({
      status: ADDING_STATUS,
      stop: () => {
        stops.add(take.id);
      },
    });
    setAdd(take.id, { kind: 'working', step: 'Getting the take ready…' });
    try {
      return await walk(take, host);
    } catch (error) {
      return kept(`Adding did not finish. ${reason(error)} ${KEPT} You can try again.`);
    } finally {
      end();
      stops.delete(take.id);
      held.release();
    }
  }

  function settle(takeId: string, outcome: AddOutcome): AddOutcome {
    switch (outcome.kind) {
      case 'added':
        setAdd(takeId, { kind: 'added', cleared: outcome.cleared, message: outcome.message }, true);
        break;
      case 'kept':
        setAdd(takeId, { kind: 'problem', message: outcome.message }, true);
        break;
      case 'busy':
      case 'not-here':
        setAdd(takeId, { kind: 'problem', message: outcome.message });
        break;
    }
    return outcome;
  }

  return {
    subscribe(listener) {
      listeners.add(listener);
      return () => listeners.delete(listener);
    },
    getSnapshot: () => snapshot,

    add(take, host) {
      const running = walks.get(take.id);
      if (running) return running;
      if (walks.size > 0) return Promise.resolve(settle(take.id, { kind: 'busy', message: MESSAGES.another }));
      const walking = attempt(take, host)
        .then((outcome) => settle(take.id, outcome))
        .finally(() => walks.delete(take.id));
      walks.set(take.id, walking);
      return walking;
    },

    async remove(take) {
      if (walks.has(take.id)) return { removed: false, message: 'This take is being added to Astrid.' };
      // Without Web Locks nothing can be added, so nothing is being added in another tab.
      const held = deps.locks === null ? null : await tryLock(deps.locks, addLockName(take.id));
      if (deps.locks !== null && held === null) return { removed: false, message: MESSAGES.elsewhere };
      try {
        await takes.remove(take.id);
        publish({}, true);
        return { removed: true, message: null };
      } catch (error) {
        return { removed: false, message: `That take could not be deleted. ${reason(error)}` };
      } finally {
        held?.release();
      }
    },

    async place(record, host) {
      const id = record.documentId;
      if (placing.has(id)) return;
      placing.add(id);
      try {
        const placeMedia = host.video?.placeMedia;
        if (typeof placeMedia !== 'function') return setPlace(id, { kind: 'refused', message: MESSAGES.noTimeline });
        const media = placementOf(record.take);
        if (media === null) return setPlace(id, { kind: 'refused', message: MESSAGES.noCopy });
        setPlace(id, { kind: 'working' });
        try {
          const result = await placeMedia.call(host.video, { media, app: { ...clipAppRecorder(id) } });
          setPlace(
            id,
            result.placed
              ? { kind: 'placed', message: 'Added at the playhead. Undo removes it.' }
              : { kind: 'refused', message: result.message },
          );
        } catch (error) {
          setPlace(id, {
            kind: 'refused',
            message: `That take could not be put on the timeline. ${reason(error)} Nothing was added that you can see; try again.`,
          });
        }
      } finally {
        placing.delete(id);
      }
    },

    async listInAstrid(documents, scriptId) {
      const summaries = await listTakes(documents, scriptId);
      const reads = await Promise.all(summaries.map((summary) => readTake(documents, summary.documentId, check)));
      const records: TakeRecord[] = [];
      let unreadable = 0;
      for (const read of reads) {
        if (read.status === 'refused') unreadable += 1;
        else if (read.record.take.archived_at === null) records.push(read.record);
      }
      records.sort((left, right) => Date.parse(right.take.recorded_at) - Date.parse(left.take.recorded_at));
      return { records, unreadable };
    },
  };
}
