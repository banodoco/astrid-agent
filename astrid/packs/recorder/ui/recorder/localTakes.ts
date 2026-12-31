/**
 * The Recorder's local takes: the bytes as they arrive, in the browser's own
 * database, so a take outlives a reload, a lost device, a full disk or a tab
 * that is closed while it is still recording.
 *
 * Nothing here is Astrid's own storage. A take is written to this computer and
 * stays there until a person removes it; `addToAstrid` (RP-18) is the only
 * thing that ever uploads one, and it is not this module.
 *
 * Three stores, one database:
 *
 * - `takes` — one record per take: its id, the scope it belongs to, the script
 *   id and version it was recorded against, the exact prompts that were shown,
 *   how it is being captured, its state and times, the final facts the engine
 *   adds, and the checkpoint. The checkpoint is what makes recovery cheap: the
 *   number of pieces saved, the bytes they add up to, and the marks that were
 *   known when the last piece was written.
 * - `pieces` — one record per piece, keyed `<take id>#<index>`, with an index
 *   on the take id so a take's pieces are found without walking every piece of
 *   every take.
 * - `repairs` — the repaired file for a take, written beside its pieces rather
 *   than over them. A repair that turns out not to play still leaves the
 *   original downloadable.
 *
 * **A piece and the checkpoint it moves are written in one transaction.** A
 * checkpoint that counted a piece the store does not hold, or a piece no
 * checkpoint counts, cannot happen: either both land or neither does. That is
 * the whole recovery story — after any stop, reopening reads exactly the pieces
 * that were saved, and nothing more.
 *
 * **A write is not reported done until the disk has it.** Every read-write
 * transaction is opened `strict`, which is not the browser's default: without it
 * a commit is allowed to stay in the operating system's cache while being
 * reported done, so a crash or a power cut loses a take the store already said
 * it had. Reads are left as they were.
 *
 * **This is the only copy of a take.** A copy in the person's Downloads folder
 * is the other one; nothing here uploads a take, and clearing this browser's
 * site data takes every take with it.
 *
 * **Opening changes nothing.** A take left in `recording` is a take that never
 * finished, but the module cannot know whether it is still being recorded in
 * another tab, so it marks nothing on its own. `recoverInterrupted` marks one
 * take `partial`, and the engine calls it for a take it has taken over, once it
 * holds that take's lock.
 *
 * **One writer, and it is checked, not trusted.** This module keeps no lock, so
 * it assumes one tab writes a take at a time. Taking a take over from a tab that
 * closed, and keeping two tabs apart, is RP-10's job. Because the other tab is
 * not imaginary, every write reads the take inside its own transaction: a take
 * that another tab has stopped or removed is refused in plain words rather than
 * written over.
 *
 * The browser objects are arguments, not globals: `indexedDB` because a test
 * has no real one, `storage` so free space and persistent storage are asked for
 * through something a test can answer, and `now` so times are not read from the
 * clock mid-test. Nothing here touches a camera or a microphone.
 */

/** Where a take belongs. The caller passes the ids; this module only compares them. */
export interface TakeScope {
  readonly personId: string;
  readonly workspaceId: string;
  readonly projectId: string;
}

/** One main recording per take: camera video with sound, or voice only. */
export type TakeCapture = 'camera' | 'voice';

/**
 * `recording` until the capture stops, then `complete` or `partial`. A take
 * found in `recording` after a reload never stopped, so it is marked `partial`.
 */
export type TakeState = 'recording' | 'complete' | 'partial';

/** One line of a card, exactly as the script had it when capture started. */
export interface TakeLine {
  readonly id: string;
  readonly label: string;
  readonly text: string;
}

/** One point to land, exactly as the card or pickup had it. */
export interface TakePoint {
  readonly id: string;
  readonly text: string;
  readonly emphasis: string | null;
}

/** One card visit: the exact words shown, frozen before the first byte was written. */
export interface TakePrompt {
  readonly id: string;
  readonly card_id: string;
  /** The pickup this visit reads, or `null` for the card as written. */
  readonly pickup_id: string | null;
  readonly lines: readonly TakeLine[];
  readonly points: readonly TakePoint[];
}

/** A span of the take's own media, in seconds, that one card visit covers. */
export interface TakeMark {
  readonly id: string;
  readonly prompt_id: string;
  readonly start: number;
  readonly end: number;
}

/** What capture reported about sound settings. RP-5 owns this shape; kept verbatim. */
export type TakeAudioReport = Readonly<Record<string, unknown>>;

/** What the engine adds once the capture has stopped. */
export interface TakeFacts {
  readonly duration_seconds: number;
  readonly marks: readonly TakeMark[];
  readonly audio: TakeAudioReport | null;
  /** Why the take stopped early. Given, the take is finished as `partial` in this one step. */
  readonly partial_reason?: string | null;
  /** Why the cards could not be matched to the recording, when they could not. */
  readonly cards_note?: string | null;
}

/** The checkpoint: every piece saved so far, added up. */
export interface TakePieces {
  readonly count: number;
  readonly bytes: number;
}

/** A repaired file, written beside the original pieces. */
export interface TakeRepair {
  readonly bytes: number;
  readonly mime: string;
  readonly saved_at: string;
}

/**
 * What adding this take to Astrid will record and retry with (RP-18). Opaque
 * here: this module stores it and hands it back, and never reads inside it.
 */
export interface TakeAddRequest {
  /** The id the import is retried with, so a retry never adds the video twice. */
  readonly import_id: string;
  readonly [field: string]: unknown;
}

/** One take, whole, without its bytes. */
export interface LocalTake {
  readonly id: string;
  readonly scope: TakeScope;
  /** The `recorder.script` document this take was recorded against. */
  readonly scriptId: string;
  /** The version of that script when capture started. */
  readonly scriptVersion: number;
  readonly prompts: readonly TakePrompt[];
  readonly capture: TakeCapture;
  readonly mime: string;
  readonly state: TakeState;
  readonly started_at: string;
  readonly updated_at: string;
  readonly completed_at: string | null;
  /** Why recording stopped early. Kept even after a repair finishes the take. */
  readonly partial_reason: string | null;
  readonly pieces: TakePieces;
  /** The marks known when the last piece was written; `finish` writes the final set. */
  readonly marks: readonly TakeMark[];
  readonly duration_seconds: number | null;
  readonly audio: TakeAudioReport | null;
  /** Why the card times could not be matched to the recording, so the take has no marks; `null` otherwise. */
  readonly cards_note: string | null;
  readonly repaired: TakeRepair | null;
  readonly add_request: TakeAddRequest | null;
}

/** What `begin` needs before the first byte is written. */
export interface BeginTake {
  /** The caller mints it, so the id is known before anything is recorded. */
  readonly id: string;
  readonly scope: TakeScope;
  readonly scriptId: string;
  readonly scriptVersion: number;
  readonly prompts: readonly TakePrompt[];
  readonly capture: TakeCapture;
  readonly mime: string;
}

/** How much room is left for recordings. */
export interface TakeFreeSpace {
  readonly free_bytes: number;
  readonly quota_bytes: number;
  readonly usage_bytes: number;
}

/** Why a write was refused. Every one is a state a caller can reach, not a bug. */
export type TakeWriteRefusal =
  | 'unknown-take'
  | 'already-begun'
  | 'not-recording'
  | 'gap'
  | 'different-bytes'
  | 'no-space';

/** A refusal, with a sentence a person can read. The panel shows `message`. */
export class TakesWriteError extends Error {
  readonly reason: TakeWriteRefusal;

  constructor(reason: TakeWriteRefusal, message: string) {
    super(message);
    this.name = 'TakesWriteError';
    this.reason = reason;
  }
}

/** `navigator.storage`, or a stand-in. */
export interface TakesStorage {
  estimate(): Promise<{ readonly quota?: number; readonly usage?: number }>;
  persist(): Promise<boolean>;
}

/** The browser objects this module is given, so a test needs no device and no clock. */
export interface TakesDeps {
  readonly indexedDB: IDBFactory;
  readonly storage: TakesStorage;
  /** Wall clock, ISO 8601. Defaults to the real one. */
  readonly now?: () => string;
}

/** What a local take store can do. */
export interface LocalTakes {
  begin(request: BeginTake): Promise<LocalTake>;
  /**
   * Write one piece, in the same transaction as the checkpoint that counts it.
   * `marks` are the marks known when this piece arrived; omitting them keeps the
   * ones already saved. Repeating a piece that is already saved is harmless.
   */
  append(takeId: string, index: number, blob: Blob, marks?: readonly TakeMark[]): Promise<void>;
  /** Finish the take with its facts: `complete`, or `partial` in the same write when `partial_reason` is given. */
  finish(takeId: string, facts: TakeFacts): Promise<LocalTake>;
  /**
   * Stop a take that never finished: `partial`, with the interrupted reason, but
   * only while it is still `recording`. The engine calls this for a take it has
   * taken over, once it holds that take's lock; opening changes nothing.
   */
  recoverInterrupted(takeId: string): Promise<LocalTake>;
  markPartial(takeId: string, reason: string): Promise<LocalTake>;
  list(scope: TakeScope): Promise<readonly LocalTake[]>;
  get(takeId: string): Promise<LocalTake | null>;
  /** Every saved piece, joined, without copying their bytes. */
  read(takeId: string): Promise<Blob>;
  /** Put a repaired file beside the original pieces. */
  saveRepaired(takeId: string, blob: Blob): Promise<TakeRepair>;
  /** The repaired file, or `null` when repair has not produced one. */
  readRepaired(takeId: string): Promise<Blob | null>;
  setAddRequest(takeId: string, request: TakeAddRequest): Promise<LocalTake>;
  /** The take, its pieces and its repair. Nothing else is ever deleted automatically. */
  remove(takeId: string): Promise<void>;
  /** Room left for recordings, or `null` when the browser will not say. */
  freeSpace(): Promise<TakeFreeSpace | null>;
  /** Ask for storage that is not cleared away. Answers whether it was granted. */
  requestPersistence(): Promise<boolean>;
}

const DATABASE_NAME = 'astrid.recorder.takes';
const DATABASE_VERSION = 1;
const TAKES_STORE = 'takes';
const PIECES_STORE = 'pieces';
const PIECES_BY_TAKE = 'take';
const REPAIRS_STORE = 'repairs';

/**
 * Stop recording while this much still remains, so the file that is already
 * written can be finished and the state saved. Filling the disk to the last
 * byte is how a database gets corrupted.
 */
export const MIN_FREE_BYTES = 8 * 1024 * 1024;

/** Said once, in plain words, when recording stops because the disk is full. */
export const NO_SPACE_MESSAGE =
  'There is not enough space left on this computer to keep recording. Everything recorded so far is kept.';

/** Said of a take that was still recording when the page went away. */
export const INTERRUPTED_REASON = 'Recording stopped before it finished.';

interface PieceRecord {
  readonly take_id: string;
  readonly index: number;
  readonly blob: Blob;
}

interface RepairRecord extends TakeRepair {
  readonly take_id: string;
  readonly blob: Blob;
}

/** The primary key of one piece. A string, so IndexedDB orders takes apart cleanly. */
function pieceKey(takeId: string, index: number): string {
  return `${takeId}#${index}`;
}

function unknownTake(takeId: string): TakesWriteError {
  return new TakesWriteError('unknown-take', `No take with the id ${takeId} is saved on this computer.`);
}

/** Refused because the take is no longer being recorded. */
function stoppedTake(takeId: string): TakesWriteError {
  return new TakesWriteError(
    'not-recording',
    `The take ${takeId} has already stopped, so nothing more can be added to it.`,
  );
}

/**
 * Whether two pieces hold the same recording data. A repeated piece is normally
 * the same object, but it can also be the same bytes sent twice after an error,
 * so the bytes are what counts.
 */
async function sameBytes(stored: Blob, incoming: Blob): Promise<boolean> {
  if (stored.size !== incoming.size) return false;
  const [left, right] = await Promise.all([stored.arrayBuffer(), incoming.arrayBuffer()]);
  const a = new Uint8Array(left);
  const b = new Uint8Array(right);
  return a.length === b.length && a.every((byte, at) => byte === b[at]);
}

/** Free space as the browser reports it, or `null` when it will not say. */
async function spaceLeft(storage: TakesStorage): Promise<TakeFreeSpace | null> {
  const { quota, usage } = await storage.estimate();
  if (typeof quota !== 'number' || typeof usage !== 'number') return null;
  return { quota_bytes: quota, usage_bytes: usage, free_bytes: Math.max(0, quota - usage) };
}

function completed(transaction: IDBTransaction): Promise<void> {
  return new Promise((resolve, reject) => {
    transaction.addEventListener('complete', () => resolve());
    transaction.addEventListener('abort', () => reject(transaction.error ?? new Error('The write was cancelled.')));
    transaction.addEventListener('error', () => reject(transaction.error ?? new Error('The write failed.')));
  });
}

function result<T>(request: IDBRequest<T>): Promise<T> {
  return new Promise((resolve, reject) => {
    request.addEventListener('success', () => resolve(request.result));
    request.addEventListener('error', () => reject(request.error ?? new Error('The database request failed.')));
  });
}

/**
 * How a write is opened. `strict` is not the browser's default: without it a
 * commit is allowed to sit in the operating system's cache and be reported done,
 * so a crash or a power cut can lose a take the store already said it had. With
 * it, a write is reported done once its bytes are on the disk, which is what a
 * take being "saved" has to mean. Reads are left exactly as they were: there is
 * nothing to flush, and a read is not a promise about the disk.
 */
const WRITE_OPTIONS: IDBTransactionOptions = { durability: 'strict' };

/**
 * Run one transaction. A write is reported done only once the store has
 * committed it — a blob is allowed to fail at commit, and a caller that was
 * told "saved" must have been told the truth. A write is opened `strict`, so
 * "committed" means on the disk and not merely in memory. A read is done when
 * its answer arrives; waiting for the commit of a read would say nothing more.
 *
 * Nothing outside the database is awaited inside `run`: a transaction closes
 * when the page returns to the event loop, so reading the clock or asking for
 * free space inside one would end it early.
 */
async function transact<T>(
  database: IDBDatabase,
  stores: readonly string[],
  mode: IDBTransactionMode,
  run: (transaction: IDBTransaction) => Promise<T>,
): Promise<T> {
  const transaction = database.transaction([...stores], mode, mode === 'readwrite' ? WRITE_OPTIONS : undefined);
  const finished = mode === 'readwrite' ? completed(transaction) : null;
  // The caller sees whatever `run` threw; a transaction error is not reported twice.
  finished?.catch(() => undefined);
  const value = await run(transaction);
  await finished;
  return value;
}

function openDatabase(factory: IDBFactory): Promise<IDBDatabase> {
  return new Promise((resolve, reject) => {
    const request = factory.open(DATABASE_NAME, DATABASE_VERSION);
    request.addEventListener('upgradeneeded', () => {
      const database = request.result;
      if (!database.objectStoreNames.contains(TAKES_STORE)) {
        database.createObjectStore(TAKES_STORE, { keyPath: 'id' });
      }
      if (!database.objectStoreNames.contains(PIECES_STORE)) {
        database.createObjectStore(PIECES_STORE).createIndex(PIECES_BY_TAKE, 'take_id');
      }
      if (!database.objectStoreNames.contains(REPAIRS_STORE)) {
        database.createObjectStore(REPAIRS_STORE, { keyPath: 'take_id' });
      }
    });
    request.addEventListener('success', () => resolve(request.result));
    request.addEventListener('error', () => reject(request.error ?? new Error('The takes database did not open.')));
  });
}

/**
 * Open the Recorder's local takes. Opening changes nothing: the database is
 * opened, and every take in it is left exactly as it was saved.
 */
export function openLocalTakes(deps: TakesDeps): LocalTakes {
  const now = deps.now ?? (() => new Date().toISOString());
  let opening: Promise<IDBDatabase> | null = null;

  const connection = (): Promise<IDBDatabase> => {
    opening ??= openDatabase(deps.indexedDB);
    return opening;
  };

  async function readTake(takeId: string): Promise<LocalTake | null> {
    const database = await connection();
    return transact(database, [TAKES_STORE], 'readonly', async (transaction) =>
      ((await result<LocalTake | undefined>(transaction.objectStore(TAKES_STORE).get(takeId))) ?? null),
    );
  }

  async function readPiece(takeId: string, index: number): Promise<PieceRecord | null> {
    const database = await connection();
    const piece = await transact(database, [PIECES_STORE], 'readonly', (transaction) =>
      result<PieceRecord | undefined>(transaction.objectStore(PIECES_STORE).get(pieceKey(takeId, index))),
    );
    return piece ?? null;
  }

  /**
   * Change one take in one transaction. The take is read inside that
   * transaction, so a tab that has just stopped or removed it is seen, and the
   * change is refused instead of being written over what that tab saved.
   */
  async function updateTake(takeId: string, change: (take: LocalTake) => LocalTake): Promise<LocalTake> {
    const database = await connection();
    return transact(database, [TAKES_STORE], 'readwrite', async (transaction) => {
      const store = transaction.objectStore(TAKES_STORE);
      const take = await result<LocalTake | undefined>(store.get(takeId));
      if (!take) throw unknownTake(takeId);
      const changed = change(take);
      await result(store.put(changed));
      return changed;
    });
  }

  async function storedPieces(takeId: string): Promise<PieceRecord[]> {
    const database = await connection();
    const pieces = await transact(database, [PIECES_STORE], 'readonly', (transaction) =>
      result<PieceRecord[]>(
        transaction.objectStore(PIECES_STORE).index(PIECES_BY_TAKE).getAll(IDBKeyRange.only(takeId)),
      ),
    );
    // The store orders keys as text, where `10` sorts before `2`; the index is
    // what a take is found by, never what its pieces are in.
    return pieces.sort((left, right) => left.index - right.index);
  }

  function markPartial(takeId: string, reason: string): Promise<LocalTake> {
    return updateTake(takeId, (take) => ({
      ...take,
      state: 'partial',
      partial_reason: reason,
      updated_at: now(),
    }));
  }

  return {
    begin: async (request) => {
      const database = await connection();
      const stamped = now();
      return transact(database, [TAKES_STORE], 'readwrite', async (transaction) => {
        const store = transaction.objectStore(TAKES_STORE);
        if (await result<LocalTake | undefined>(store.get(request.id))) {
          throw new TakesWriteError(
            'already-begun',
            `A take with the id ${request.id} is already saved on this computer.`,
          );
        }
        const take: LocalTake = {
          ...request,
          state: 'recording',
          started_at: stamped,
          updated_at: stamped,
          completed_at: null,
          partial_reason: null,
          pieces: { count: 0, bytes: 0 },
          marks: [],
          duration_seconds: null,
          audio: null,
          cards_note: null,
          repaired: null,
          add_request: null,
        };
        await result(store.put(take));
        return take;
      });
    },

    append: async (takeId, index, blob, marks) => {
      // Settled before the write, because a repeat is compared byte for byte and
      // reading those bytes would take the write transaction past its commit.
      const take = await readTake(takeId);
      if (!take) throw unknownTake(takeId);
      if (take.state !== 'recording') throw stoppedTake(takeId);
      const { count } = take.pieces;
      if (index < count) {
        const stored = await readPiece(takeId, index);
        if (stored && (await sameBytes(stored.blob, blob))) return;
        throw new TakesWriteError(
          'different-bytes',
          `Piece ${index} of the take ${takeId} is already saved with different recording data, so it was left alone.`,
        );
      }
      if (index > count) {
        throw new TakesWriteError(
          'gap',
          `Piece ${index} of the take ${takeId} arrived before piece ${count}, so it was not saved.`,
        );
      }

      const space = await spaceLeft(deps.storage);
      if (space && space.free_bytes < blob.size + MIN_FREE_BYTES) {
        await markPartial(takeId, NO_SPACE_MESSAGE);
        throw new TakesWriteError('no-space', NO_SPACE_MESSAGE);
      }

      const stamped = now();
      const piece: PieceRecord = { take_id: takeId, index, blob };
      const database = await connection();
      await transact(database, [PIECES_STORE, TAKES_STORE], 'readwrite', async (transaction) => {
        const takes = transaction.objectStore(TAKES_STORE);
        const saved = await result<LocalTake | undefined>(takes.get(takeId));
        if (!saved) throw unknownTake(takeId);
        if (saved.state !== 'recording') throw stoppedTake(takeId);
        const checkpoint: LocalTake = {
          ...saved,
          pieces: { count: saved.pieces.count + 1, bytes: saved.pieces.bytes + blob.size },
          marks: marks ?? saved.marks,
          updated_at: stamped,
        };
        await result(transaction.objectStore(PIECES_STORE).put(piece, pieceKey(takeId, index)));
        await result(takes.put(checkpoint));
      });
    },

    finish: async (takeId, facts) => {
      const stamped = now();
      return updateTake(takeId, (take) => {
        if (take.state === 'complete') throw stoppedTake(takeId);
        const early = facts.partial_reason ?? null;
        return {
          ...take,
          state: early === null ? 'complete' : 'partial',
          partial_reason: early ?? take.partial_reason,
          duration_seconds: facts.duration_seconds,
          marks: facts.marks,
          audio: facts.audio,
          cards_note: facts.cards_note ?? null,
          completed_at: stamped,
          updated_at: stamped,
        };
      });
    },

    recoverInterrupted: async (takeId) => {
      const database = await connection();
      return transact(database, [TAKES_STORE], 'readwrite', async (transaction) => {
        const store = transaction.objectStore(TAKES_STORE);
        const take = await result<LocalTake | undefined>(store.get(takeId));
        if (!take) throw unknownTake(takeId);
        if (take.state !== 'recording') return take;
        const stopped: LocalTake = {
          ...take,
          state: 'partial',
          partial_reason: INTERRUPTED_REASON,
          updated_at: now(),
        };
        await result(store.put(stopped));
        return stopped;
      });
    },

    markPartial,

    list: async (scope) => {
      const database = await connection();
      const takes = await transact(database, [TAKES_STORE], 'readonly', (transaction) =>
        result<LocalTake[]>(transaction.objectStore(TAKES_STORE).getAll()),
      );
      return takes
        .filter(
          (take) =>
            take.scope.personId === scope.personId &&
            take.scope.workspaceId === scope.workspaceId &&
            take.scope.projectId === scope.projectId,
        )
        .sort((left, right) => left.started_at.localeCompare(right.started_at) || left.id.localeCompare(right.id));
    },

    get: readTake,

    read: async (takeId) => {
      const take = await readTake(takeId);
      if (!take) throw unknownTake(takeId);
      const pieces = await storedPieces(takeId);
      // One blob made of the saved pieces: the browser keeps their bytes where
      // they are instead of copying the recording a second time.
      return new Blob(
        pieces.map((piece) => piece.blob),
        { type: take.mime },
      );
    },

    saveRepaired: async (takeId, blob) => {
      const database = await connection();
      const stamped = now();
      return transact(database, [REPAIRS_STORE, TAKES_STORE], 'readwrite', async (transaction) => {
        const takes = transaction.objectStore(TAKES_STORE);
        const take = await result<LocalTake | undefined>(takes.get(takeId));
        if (!take) throw unknownTake(takeId);
        const repair: RepairRecord = {
          take_id: takeId,
          bytes: blob.size,
          mime: blob.type || take.mime,
          saved_at: stamped,
          blob,
        };
        const repaired: TakeRepair = { bytes: repair.bytes, mime: repair.mime, saved_at: stamped };
        await result(transaction.objectStore(REPAIRS_STORE).put(repair));
        await result(takes.put({ ...take, repaired, updated_at: stamped }));
        return repaired;
      });
    },

    readRepaired: async (takeId) => {
      const database = await connection();
      const repair = await transact(database, [REPAIRS_STORE], 'readonly', (transaction) =>
        result<RepairRecord | undefined>(transaction.objectStore(REPAIRS_STORE).get(takeId)),
      );
      return repair?.blob ?? null;
    },

    setAddRequest: (takeId, request) =>
      updateTake(takeId, (take) => ({ ...take, add_request: request, updated_at: now() })),

    remove: async (takeId) => {
      const database = await connection();
      await transact(database, [PIECES_STORE, TAKES_STORE, REPAIRS_STORE], 'readwrite', async (transaction) => {
        const pieces = transaction.objectStore(PIECES_STORE);
        const keys = await result<IDBValidKey[]>(
          pieces.index(PIECES_BY_TAKE).getAllKeys(IDBKeyRange.only(takeId)),
        );
        for (const key of keys) await result(pieces.delete(key));
        await result(transaction.objectStore(TAKES_STORE).delete(takeId));
        await result(transaction.objectStore(REPAIRS_STORE).delete(takeId));
      });
    },

    freeSpace: () => spaceLeft(deps.storage),

    requestPersistence: () => deps.storage.persist(),
  };
}
