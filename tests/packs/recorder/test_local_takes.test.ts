/**
 * The Recorder's local takes: the bytes as they arrive, and what is left behind
 * when a recording stops early.
 *
 * These tests never touch a camera, a microphone, a clock or a real disk. The
 * database is the App's aliased `fake-indexeddb` (a fresh one per test), free
 * space is answered by a stand-in for `navigator.storage`, and time is a
 * counter. jsdom has neither IndexedDB nor the `IDBKeyRange` global that a
 * browser has, so the global comes from the same aliased module.
 *
 * One thing this stand-in does not do: it answers a read through an index
 * without ever firing the transaction's `complete` event. Nothing here waits
 * for a read transaction to complete, and nothing should — the wait belongs to
 * the real browser, and `localTakes` documents what it waits for.
 */
import { describe, expect, it } from 'vitest';
import { IDBKeyRange, createFakeIndexedDB } from 'fake-indexeddb';
import {
  INTERRUPTED_REASON,
  MIN_FREE_BYTES,
  NO_SPACE_MESSAGE,
  TakesWriteError,
  openLocalTakes,
  type BeginTake,
  type LocalTakes,
  type TakePrompt,
  type TakeScope,
  type TakesStorage,
} from '../../../astrid/packs/recorder/ui/recorder/localTakes';

Object.assign(globalThis, { IDBKeyRange });

const SCOPE: TakeScope = { personId: 'person-1', workspaceId: 'workspace-1', projectId: 'project-1' };

/** A disk with room to spare, unless a test says otherwise. */
const ROOMY = { quota: 8_000_000_000, usage: 1_000_000_000 };

/** What was on screen when capture started. Section 4's prompt, as a value. */
const PROMPTS: readonly TakePrompt[] = [
  {
    id: 'prompt-1',
    card_id: 'c4',
    pickup_id: null,
    lines: [{ id: 'l4', label: '4a', text: 'This is where every scene starts.' }],
    points: [],
  },
  {
    id: 'prompt-2',
    card_id: 'c4',
    pickup_id: 'pickup-1',
    lines: [{ id: 'l5', label: '4b', text: 'One slider changes the whole room.' }],
    points: [{ id: 'p1', text: 'One slider changes the room.', emphasis: 'One slider' }],
  },
];

interface StorageStub extends TakesStorage {
  readonly calls: { estimate: number; persist: number };
  setRoom(room: { quota: number; usage: number } | null): void;
}

/** `navigator.storage`, with the room it reports under the test's control. */
function storageStub(room: { quota: number; usage: number } | null, granted = true): StorageStub {
  let reported = room;
  const calls = { estimate: 0, persist: 0 };
  return {
    calls,
    setRoom: (next) => {
      reported = next;
    },
    estimate: async () => {
      calls.estimate += 1;
      return reported ? { ...reported } : {};
    },
    persist: async () => {
      calls.persist += 1;
      return granted;
    },
  };
}

interface Harness {
  readonly store: LocalTakes;
  readonly storage: StorageStub;
  /** A second session on the same database: what reopening the page does. */
  reopen(): LocalTakes;
}

function harness(options: { room?: { quota: number; usage: number } | null; granted?: boolean } = {}): Harness {
  const factory = createFakeIndexedDB();
  const storage = storageStub(options.room ?? ROOMY, options.granted ?? true);
  let ticks = 0;
  // Fixed times, one second apart, so nothing depends on the real clock.
  const now = () => new Date(Date.UTC(2026, 11, 30, 12, 0, ticks++)).toISOString();
  return {
    store: openLocalTakes({ indexedDB: factory, storage, now }),
    storage,
    reopen: () => openLocalTakes({ indexedDB: factory, storage, now }),
  };
}

/** How one transaction was opened, as the store asked the database for it. */
interface Asked {
  readonly stores: readonly string[];
  readonly mode: string;
  readonly options: IDBTransactionOptions | undefined;
}

/**
 * The same stand-in, with every transaction it is asked for written down. The
 * third argument is the one a browser only honours from a real `IDBDatabase`, so
 * the stand-in is watched rather than trusted to check it.
 */
function watchedFactory(): { readonly factory: IDBFactory; readonly asked: Asked[] } {
  const inner = createFakeIndexedDB();
  const asked: Asked[] = [];
  const factory = {
    open: (name: string, version?: number) => {
      const request = inner.open(name, version);
      request.addEventListener('success', () => {
        const database = request.result;
        const transaction = database.transaction.bind(database);
        database.transaction = ((stores: string | string[], mode?: IDBTransactionMode, options?: IDBTransactionOptions) => {
          asked.push({
            stores: [...(Array.isArray(stores) ? stores : [stores])],
            mode: mode ?? 'readonly',
            options,
          });
          return transaction(stores as string[], mode, options);
        }) as IDBDatabase['transaction'];
      });
      return request;
    },
  } as unknown as IDBFactory;
  return { factory, asked };
}

function beginRequest(id: string, scope: TakeScope = SCOPE): BeginTake {
  return {
    id,
    scope,
    scriptId: 'document:script-1',
    scriptVersion: 7,
    prompts: PROMPTS,
    capture: 'voice',
    mime: 'audio/wav',
  };
}

function piece(label: string): Blob {
  return new Blob([label], { type: 'audio/wav' });
}

/** What `append`, `finish` and the rest refuse with, or `null` when they did not. */
async function refusal(run: () => Promise<unknown>): Promise<TakesWriteError | null> {
  try {
    await run();
    return null;
  } catch (error) {
    if (error instanceof TakesWriteError) return error;
    throw error;
  }
}

describe('local takes', () => {
  it('opens every write strictly, so a take it says is saved is on the disk', async () => {
    const { factory, asked } = watchedFactory();
    let ticks = 0;
    const store = openLocalTakes({
      indexedDB: factory,
      storage: storageStub(ROOMY),
      now: () => new Date(Date.UTC(2026, 11, 30, 12, 0, ticks++)).toISOString(),
    });

    await store.begin(beginRequest('take-strict'));
    await store.append('take-strict', 0, piece('one'));
    await store.finish('take-strict', { duration_seconds: 1, marks: [], audio: null });
    await store.read('take-strict');

    const writes = asked.filter((one) => one.mode === 'readwrite');
    const reads = asked.filter((one) => one.mode !== 'readwrite');
    // The starting write, the piece with its checkpoint, and the facts: one write each.
    expect(writes).toHaveLength(3);
    expect(writes.every((one) => one.options?.durability === 'strict')).toBe(true);
    // Nothing about a read is a promise about the disk, so reads are left alone.
    expect(reads.length).toBeGreaterThan(0);
    expect(reads.every((one) => one.options === undefined)).toBe(true);

    // The piece and the checkpoint that counts it are one write, opened strictly.
    expect(asked.filter((one) => one.stores.includes('pieces'))).toHaveLength(2);

    // The stand-in takes the third argument without complaint, and the take is there.
    const take = await store.get('take-strict');
    expect(take?.state).toBe('complete');
    expect(take?.pieces).toEqual({ count: 1, bytes: 3 });
    expect((await store.read('take-strict')).size).toBe(3);
  });

  it('keeps a take, its pieces and its checkpoint, and joins them on read', async () => {
    const { store } = harness();
    const begun = await store.begin(beginRequest('take-1'));
    expect(begun).toMatchObject({
      id: 'take-1',
      scope: SCOPE,
      scriptId: 'document:script-1',
      scriptVersion: 7,
      capture: 'voice',
      mime: 'audio/wav',
      state: 'recording',
      completed_at: null,
      partial_reason: null,
      pieces: { count: 0, bytes: 0 },
      repaired: null,
      add_request: null,
    });
    expect(begun.prompts).toEqual(PROMPTS);
    expect(begun.started_at).toBe(begun.updated_at);

    await store.append('take-1', 0, piece('one'));
    await store.append('take-1', 1, piece('two'));
    await store.append('take-1', 2, piece('three'));

    const take = await store.get('take-1');
    expect(take?.pieces).toEqual({ count: 3, bytes: 3 + 3 + 5 });
    expect(take?.state).toBe('recording');

    const joined = await store.read('take-1');
    expect(joined.type).toBe('audio/wav');
    expect(await joined.text()).toBe('onetwothree');
  });

  it('treats a repeated piece as harmless, and never counts it twice', async () => {
    const { store } = harness();
    await store.begin(beginRequest('take-1'));
    await store.append('take-1', 0, piece('one'));
    await store.append('take-1', 1, piece('two'));

    await store.append('take-1', 0, piece('one'));
    await store.append('take-1', 1, new Blob(['two'], { type: 'audio/wav' }));

    const take = await store.get('take-1');
    expect(take?.pieces).toEqual({ count: 2, bytes: 6 });
    expect(await (await store.read('take-1')).text()).toBe('onetwo');
  });

  it('refuses the same index with different data, and changes nothing', async () => {
    const { store } = harness();
    await store.begin(beginRequest('take-1'));
    await store.append('take-1', 0, piece('one'));
    await store.append('take-1', 1, piece('two'));

    const error = await refusal(() => store.append('take-1', 1, piece('TWO')));

    expect(error?.reason).toBe('different-bytes');
    expect((await store.get('take-1'))?.pieces).toEqual({ count: 2, bytes: 6 });
    expect(await (await store.read('take-1')).text()).toBe('onetwo');
  });

  it('refuses a gap, and takes the piece once the one before it arrives', async () => {
    const { store } = harness();
    await store.begin(beginRequest('take-1'));
    await store.append('take-1', 0, piece('one'));

    const gap = await refusal(() => store.append('take-1', 5, piece('six')));
    expect(gap?.reason).toBe('gap');
    expect(gap?.message).toContain('piece 1');
    expect((await store.get('take-1'))?.pieces).toEqual({ count: 1, bytes: 3 });

    await store.append('take-1', 1, piece('two'));
    await store.append('take-1', 2, piece('three'));
    expect((await store.get('take-1'))?.pieces).toEqual({ count: 3, bytes: 11 });
    expect(await (await store.read('take-1')).text()).toBe('onetwothree');
  });

  it('stops once, in plain words, when the disk is full, and keeps what was saved', async () => {
    const { store, storage, reopen } = harness();
    await store.begin(beginRequest('take-1'));
    await store.append('take-1', 0, piece('one'));
    await store.append('take-1', 1, piece('two'));

    storage.setRoom({ quota: 100_000_000, usage: 100_000_000 - MIN_FREE_BYTES + 1 });
    const full = await refusal(() => store.append('take-1', 2, piece('three')));
    expect(full?.reason).toBe('no-space');
    expect(full?.message).toBe(NO_SPACE_MESSAGE);

    const stopped = await store.get('take-1');
    expect(stopped).toMatchObject({ state: 'partial', partial_reason: NO_SPACE_MESSAGE });
    expect(stopped?.pieces).toEqual({ count: 2, bytes: 6 });
    expect(await (await store.read('take-1')).text()).toBe('onetwo');

    // Reported once: asking again is not another full-disk report, and the two
    // pieces already saved are untouched.
    const again = await refusal(() => store.append('take-1', 2, piece('three')));
    expect(again?.reason).toBe('not-recording');
    expect((await store.get('take-1'))?.pieces).toEqual({ count: 2, bytes: 6 });

    const reopened = await reopen().get('take-1');
    expect(reopened).toMatchObject({ state: 'partial', partial_reason: NO_SPACE_MESSAGE });
    expect(reopened?.pieces).toEqual({ count: 2, bytes: 6 });
  });

  it('finishes a partial take without losing why it stopped', async () => {
    const { store } = harness();
    await store.begin(beginRequest('take-1'));
    await store.append('take-1', 0, piece('one'));
    await store.markPartial('take-1', 'The camera was taken away.');

    const finished = await store.finish('take-1', {
      duration_seconds: 4.2,
      marks: [{ id: 'm1', prompt_id: 'prompt-1', start: 0, end: 4.2 }],
      audio: { reported_bitrate: 128_000 },
    });

    expect(finished).toMatchObject({
      state: 'complete',
      partial_reason: 'The camera was taken away.',
      duration_seconds: 4.2,
      audio: { reported_bitrate: 128_000 },
    });
    expect(finished.marks).toEqual([{ id: 'm1', prompt_id: 'prompt-1', start: 0, end: 4.2 }]);
    expect(finished.completed_at).not.toBeNull();
  });

  it('finishes a take as partial in one step, with the reason it stopped', async () => {
    const { store } = harness();
    await store.begin(beginRequest('take-1'));
    await store.append('take-1', 0, piece('one'));
    const finished = await store.finish('take-1', {
      duration_seconds: 2,
      marks: [],
      audio: null,
      partial_reason: 'The camera was taken away.',
    });

    expect(finished).toMatchObject({ state: 'partial', partial_reason: 'The camera was taken away.', duration_seconds: 2 });
    expect(finished.completed_at).not.toBeNull();
    expect((await store.get('take-1'))?.state).toBe('partial');
  });

  it('keeps on the take why its cards could not be matched, and nothing when they could', async () => {
    const { store, reopen } = harness();
    await store.begin(beginRequest('take-1'));
    await store.append('take-1', 0, piece('one'));
    expect((await store.get('take-1'))?.cards_note).toBeNull();

    await store.finish('take-1', {
      duration_seconds: 2,
      marks: [],
      audio: null,
      cards_note: 'The card times could not be matched to the recording, so the take has no card marks.',
    });
    expect(await reopen().get('take-1')).toMatchObject({
      state: 'complete',
      cards_note: 'The card times could not be matched to the recording, so the take has no card marks.',
    });

    await store.begin(beginRequest('take-2'));
    await store.append('take-2', 0, piece('one'));
    await store.finish('take-2', { duration_seconds: 2, marks: [], audio: null });
    expect((await reopen().get('take-2'))?.cards_note).toBeNull();
  });

  it('keeps the marks that came with the last piece until the final ones arrive', async () => {
    const { store } = harness();
    await store.begin(beginRequest('take-1'));
    await store.append('take-1', 0, piece('one'));
    await store.append('take-1', 1, piece('two'), [{ id: 'm1', prompt_id: 'prompt-1', start: 0, end: 2 }]);
    await store.append('take-1', 2, piece('three'));

    expect((await store.get('take-1'))?.marks).toEqual([
      { id: 'm1', prompt_id: 'prompt-1', start: 0, end: 2 },
    ]);
  });

  it('shows exactly what was saved after an interrupted write', async () => {
    const { store, reopen } = harness();
    await store.begin(beginRequest('take-1'));
    await store.append('take-1', 0, piece('one'));
    await store.append('take-1', 1, piece('two'));
    await store.append('take-1', 2, piece('three'));

    // The page went away here. Opening the takes again changes nothing: the take
    // is still recording until whoever holds its lock says otherwise.
    const page = reopen();
    expect((await page.get('take-1'))?.state).toBe('recording');

    const recovered = await page.recoverInterrupted('take-1');
    expect(recovered).toMatchObject({ state: 'partial', partial_reason: INTERRUPTED_REASON, completed_at: null });
    expect(recovered.pieces).toEqual({ count: 3, bytes: 11 });
    expect(await (await page.read('take-1')).text()).toBe('onetwothree');

    // Recovering twice says the same thing, and the take can be finished later.
    const second = await reopen().recoverInterrupted('take-1');
    expect(second).toEqual(recovered);
    await page.finish('take-1', { duration_seconds: 1.5, marks: [], audio: null });
    expect((await reopen().get('take-1'))?.state).toBe('complete');
  });

  it('changes nothing when it opens a database another tab is still recording into', async () => {
    const { store, reopen } = harness();
    await store.begin(beginRequest('take-1'));
    await store.append('take-1', 0, piece('one'));

    const second = reopen();
    expect((await second.get('take-1'))?.state).toBe('recording');
    expect((await second.list(SCOPE)).map((take) => take.state)).toEqual(['recording']);

    await store.append('take-1', 1, piece('two'));
    expect(await second.get('take-1')).toMatchObject({
      state: 'recording',
      partial_reason: null,
      pieces: { count: 2, bytes: 6 },
    });
    expect(await (await second.read('take-1')).text()).toBe('onetwo');
  });

  it('stops one take when it is asked to, and refuses the tab that was still writing', async () => {
    const { store, reopen } = harness();
    await store.begin(beginRequest('take-1'));
    await store.begin(beginRequest('take-2'));
    await store.append('take-1', 0, piece('one'));

    const takingOver = reopen();
    const recovered = await takingOver.recoverInterrupted('take-1');

    expect(recovered).toMatchObject({ state: 'partial', partial_reason: INTERRUPTED_REASON });
    expect(await (await takingOver.read('take-1')).text()).toBe('one');
    // The take that was not asked about is untouched.
    expect((await takingOver.get('take-2'))?.state).toBe('recording');

    // The tab still writing is refused, and nothing of its piece is saved.
    expect((await refusal(() => store.append('take-1', 1, piece('two'))))?.reason).toBe('not-recording');
    expect((await takingOver.get('take-1'))?.pieces).toEqual({ count: 1, bytes: 3 });
    expect(await (await takingOver.read('take-1')).text()).toBe('one');
  });

  it('leaves a take that has already stopped exactly as it is when it recovers it', async () => {
    const { store, reopen } = harness();
    await store.begin(beginRequest('take-1'));
    await store.append('take-1', 0, piece('one'));
    const finished = await store.finish('take-1', { duration_seconds: 1, marks: [], audio: null });

    const page = reopen();
    expect(await page.recoverInterrupted('take-1')).toEqual(finished);
    expect(await page.get('take-1')).toEqual(finished);
  });

  it('refuses append, finish and recovery once another tab has removed the take', async () => {
    const { store, reopen } = harness();
    await store.begin(beginRequest('take-1'));
    await store.append('take-1', 0, piece('one'));

    await reopen().remove('take-1');

    expect((await refusal(() => store.append('take-1', 1, piece('two'))))?.reason).toBe('unknown-take');
    expect(
      (await refusal(() => store.finish('take-1', { duration_seconds: 1, marks: [], audio: null })))?.reason,
    ).toBe('unknown-take');
    expect((await refusal(() => store.recoverInterrupted('take-1')))?.reason).toBe('unknown-take');
    expect((await refusal(() => store.markPartial('take-1', 'gone')))?.reason).toBe('unknown-take');
  });

  it('refuses to add to or finish a take another tab has already finished', async () => {
    const { store, reopen } = harness();
    await store.begin(beginRequest('take-1'));
    await store.append('take-1', 0, piece('one'));
    const finished = await store.finish('take-1', { duration_seconds: 1, marks: [], audio: null });

    const second = reopen();
    expect((await refusal(() => second.append('take-1', 1, piece('two'))))?.reason).toBe('not-recording');
    expect(
      (await refusal(() => second.finish('take-1', { duration_seconds: 9, marks: [], audio: null })))?.reason,
    ).toBe('not-recording');
    expect(await second.get('take-1')).toEqual(finished);
  });

  it('leaves a finished take exactly as it was finished', async () => {
    const { store, reopen } = harness();
    await store.begin(beginRequest('take-1'));
    await store.append('take-1', 0, piece('one'));
    await store.finish('take-1', { duration_seconds: 1, marks: [], audio: null });

    const reopened = await reopen().get('take-1');
    expect(reopened).toMatchObject({ state: 'complete', duration_seconds: 1, partial_reason: null });
    expect(reopened?.completed_at).not.toBeNull();
  });

  it('lists only the takes of the scope it is asked about', async () => {
    const { store } = harness();
    const otherProject = { ...SCOPE, projectId: 'project-2' };
    const otherPerson = { ...SCOPE, personId: 'person-2' };
    await store.begin(beginRequest('take-1'));
    await store.begin(beginRequest('take-2'));
    await store.begin(beginRequest('take-3', otherProject));
    await store.begin(beginRequest('take-4', otherPerson));

    const mine = await store.list(SCOPE);
    expect(mine.map((take) => take.id)).toEqual(['take-1', 'take-2']);
    expect((await store.list(otherProject)).map((take) => take.id)).toEqual(['take-3']);
    expect(await store.list({ ...SCOPE, workspaceId: 'workspace-9' })).toEqual([]);
    expect((await store.list(SCOPE))[0]?.prompts).toEqual(PROMPTS);
  });

  it('keeps a repaired file beside the original pieces', async () => {
    const { store, reopen } = harness();
    await store.begin(beginRequest('take-1'));
    await store.append('take-1', 0, piece('one'));
    await store.append('take-1', 1, piece('two'));

    const repaired = await store.saveRepaired('take-1', new Blob(['repaired!'], { type: 'video/webm' }));

    expect(repaired).toMatchObject({ bytes: 9, mime: 'video/webm' });
    expect(await (await store.readRepaired('take-1'))?.text()).toBe('repaired!');
    // The original is still there, piece for piece.
    expect(await (await store.read('take-1')).text()).toBe('onetwo');

    const reopened = await reopen();
    expect((await reopened.get('take-1'))?.repaired).toEqual(repaired);
    expect(await (await reopened.readRepaired('take-1'))?.text()).toBe('repaired!');
    expect(await reopened.readRepaired('take-2')).toBeNull();
  });

  it('remembers the request that adding this take to Astrid will replay', async () => {
    const { store, reopen } = harness();
    await store.begin(beginRequest('take-1'));

    const request = { import_id: 'import-1', media_id: 'media-1', retries: 0, note: 'first try' };
    const updated = await store.setAddRequest('take-1', request);

    expect(updated.add_request).toEqual(request);
    expect((await reopen().get('take-1'))?.add_request).toEqual(request);
  });

  it('removes a take, its pieces and its repair, and nothing else', async () => {
    const { store } = harness();
    await store.begin(beginRequest('take-1'));
    await store.begin(beginRequest('take-2'));
    await store.append('take-1', 0, piece('one'));
    await store.append('take-2', 0, piece('two'));
    await store.saveRepaired('take-1', new Blob(['repaired!']));

    await store.remove('take-1');

    expect(await store.get('take-1')).toBeNull();
    expect(await store.readRepaired('take-1')).toBeNull();
    expect((await refusal(() => store.read('take-1')))?.reason).toBe('unknown-take');
    expect((await store.list(SCOPE)).map((take) => take.id)).toEqual(['take-2']);
    expect((await store.get('take-2'))?.pieces).toEqual({ count: 1, bytes: 3 });
    expect(await (await store.read('take-2')).text()).toBe('two');

    await store.remove('take-1');
  });

  it('refuses work on a take it has never been given', async () => {
    const { store } = harness();
    expect(await store.get('take-1')).toBeNull();
    expect((await refusal(() => store.read('take-1')))?.reason).toBe('unknown-take');
    expect((await refusal(() => store.append('take-1', 0, piece('one'))))?.reason).toBe('unknown-take');
    expect((await refusal(() => store.markPartial('take-1', 'gone')))?.reason).toBe('unknown-take');
    expect(
      (await refusal(() => store.finish('take-1', { duration_seconds: 1, marks: [], audio: null })))?.reason,
    ).toBe('unknown-take');
    expect((await refusal(() => store.saveRepaired('take-1', piece('one'))))?.reason).toBe('unknown-take');
    expect((await refusal(() => store.setAddRequest('take-1', { import_id: 'import-1' })))?.reason).toBe(
      'unknown-take',
    );
  });

  it('refuses to begin a take that is already saved, and to add to one that stopped', async () => {
    const { store } = harness();
    await store.begin(beginRequest('take-1'));
    expect((await refusal(() => store.begin(beginRequest('take-1'))))?.reason).toBe('already-begun');

    await store.finish('take-1', { duration_seconds: 1, marks: [], audio: null });
    expect((await refusal(() => store.append('take-1', 0, piece('one'))))?.reason).toBe('not-recording');
  });

  it('reports the room left, asks for storage that lasts, and copes with a browser that will not say', async () => {
    const { store, storage } = harness({ room: { quota: 5_000, usage: 1_200 }, granted: false });

    expect(await store.freeSpace()).toEqual({ quota_bytes: 5_000, usage_bytes: 1_200, free_bytes: 3_800 });
    expect(await store.requestPersistence()).toBe(false);
    expect(storage.calls).toEqual({ estimate: 1, persist: 1 });

    storage.setRoom(null);
    expect(await store.freeSpace()).toBeNull();
    // A browser that will not report space does not stop a recording.
    await store.begin(beginRequest('take-1'));
    await store.append('take-1', 0, piece('one'));
    expect((await store.get('take-1'))?.pieces).toEqual({ count: 1, bytes: 3 });
  });

  it('writes twenty minutes of pieces in steady time, however long the take is', async () => {
    const { store } = harness();
    const PIECES = 2_400; // 20 minutes at one piece every 500 ms
    const perPiece = 512;
    await store.begin(beginRequest('take-long'));
    const chunk = new Blob([new Uint8Array(perPiece)], { type: 'audio/wav' });

    const written: number[] = [];
    for (let index = 0; index < PIECES; index += 1) {
      const started = performance.now();
      await store.append('take-long', index, chunk);
      written.push(performance.now() - started);
    }

    const take = await store.get('take-long');
    expect(take?.pieces).toEqual({ count: PIECES, bytes: PIECES * perPiece });
    expect((await store.read('take-long')).size).toBe(PIECES * perPiece);

    // The work per piece does not grow with the number of pieces already saved:
    // the last fifth of the take is written no slower than the first.
    const mean = (durations: number[]) => durations.reduce((total, value) => total + value, 0) / durations.length;
    const first = mean(written.slice(0, 200));
    const last = mean(written.slice(-200));
    expect(last).toBeLessThan(first * 4 + 5);
  });
});
