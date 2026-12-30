/**
 * Adding a take to Astrid, against the real local takes (one database, one set of Web Locks, shared
 * by tabs) and fakes of the editor's media import and its documents.
 *
 * The walk is: store the request, import, store the ids, create the take document, read it back,
 * clear the copy on the device. What is proved:
 *
 * - nothing is called until the person presses the button;
 * - for every step boundary, a tab that stops just before it or just after it, then a retry from a
 *   fresh tab (or from two at once), ends with one gallery item, one take document and no copy here;
 * - a lost reply, a refusal, a conflicting take, a wrong project and a failed read-back each leave the
 *   take on the device, whole and playable, with a sentence that says why;
 * - the exact stored bytes and the same id are sent on every attempt, and the take is read live
 *   before the copy is cleared.
 */
import { describe, expect, it } from 'vitest';
import {
  ADDING_STATUS,
  MAX_TAKE_DOCUMENT_BYTES,
  MESSAGES,
  documentIdFor,
  importIdFor,
  storedRequest,
  takeDocumentOf,
  type AddOutcome,
  type AddRequest,
  type StoredMedia,
} from '../../../astrid/packs/recorder/ui/recorder/addToAstrid';
import { playable } from '../../../astrid/packs/recorder/ui/recorder/playable';
import { TAKE_KIND, sameTake, type Take, type TakeRecord } from '../../../astrid/packs/recorder/ui/recorder/takes';
import type { LocalTake, TakePrompt } from '../../../astrid/packs/recorder/ui/recorder/localTakes';
import {
  PROMPTS,
  REPAIRED_BYTES,
  SCOPE,
  WEBM_BYTES,
  closeTab,
  counts,
  newProject,
  openAddTab,
  seedTake,
  type AddTab,
  type Project,
  type Step,
} from './addFakes';
import { gate, until } from './engineFakes';

const TAKE_ID = 'take-A-1';
const DOCUMENT_ID = documentIdFor(TAKE_ID);

const bytesOf = async (blob: Blob): Promise<Uint8Array> => new Uint8Array(await blob.arrayBuffer());

/** The take on this device as the next tab sees it after a reload. */
async function reloaded(tab: AddTab, fallback: LocalTake): Promise<LocalTake> {
  return (await tab.takes.get(fallback.id)) ?? fallback;
}

/** The one take document Astrid holds, as a take. */
async function storedTake(project: Project): Promise<Take> {
  const page = await project.documents.list(TAKE_KIND, { limit: 50 });
  expect(page.items).toHaveLength(1);
  return page.items[0]!.content as Take;
}

/** The copy on this device is whole: it is listed, and its file plays as the bytes that were saved. */
async function expectIntact(tab: AddTab, take: LocalTake, bytes: Uint8Array = REPAIRED_BYTES): Promise<void> {
  const now = await tab.takes.get(take.id);
  expect(now).not.toBeNull();
  expect(now!.prompts).toEqual(take.prompts);
  expect(now!.marks).toEqual(take.marks);
  expect(await bytesOf(await playable(tab.takes, now!))).toEqual(bytes);
}

function outcomeKind(outcome: AddOutcome): string {
  return outcome.kind;
}

// ---------------------------------------------------------- before the click

describe('before the person presses Add to Astrid', () => {
  it('no import and no document call is made by having a take on the device, reading it, or opening the tab', async () => {
    const project = newProject();
    const take = await seedTake(project);
    const tab = openAddTab(project, { name: 'A' });

    await tab.takes.list(SCOPE);
    await playable(tab.takes, take);
    await tab.adder.listInAstrid(tab.host.documents()!, take.scriptId);

    expect(tab.trip.log.filter((step) => step !== 'read')).toEqual([]);
    expect(project.gallery.calls).toEqual([]);
    expect((await project.documents.list(TAKE_KIND, { limit: 50 })).items).toEqual([]);
    expect((await tab.takes.get(take.id))!.add_request).toBeNull();
  });
});

// ----------------------------------------------------- the whole walk, no stop

describe('adding a take', () => {
  it('imports the repaired copy with its measured length and pixel size, writes the take, reads it back, then clears the device', async () => {
    const project = newProject();
    const take = await seedTake(project);
    const tab = openAddTab(project, { name: 'A' });

    const outcome = await tab.adder.add(take, tab.host);

    expect(outcome).toEqual({ kind: 'added', documentId: DOCUMENT_ID, cleared: true, message: null });
    expect(tab.trip.log).toEqual(['read', 'store', 'import', 'store', 'create', 'read', 'remove']);
    const [call] = project.gallery.calls;
    expect(project.gallery.calls).toHaveLength(1);
    expect(call).toMatchObject({
      id: importIdFor(TAKE_ID),
      type: 'video/webm',
      durationSeconds: 11.4,
      width: 1280,
      height: 720,
    });
    expect(call!.name).toMatch(/\.webm$/);
    expect(call!.bytes).toEqual(REPAIRED_BYTES);

    const saved = await storedTake(project);
    const media: StoredMedia = { media_id: `sha256:${'1'.padStart(64, '0')}`, generation_id: 'gen-1', variant_id: 'var-1' };
    expect(saved).toEqual(takeDocumentOf(take, media));
    expect(saved).toMatchObject({
      subject: { kind: 'record', id: take.scriptId },
      script_version: 7,
      capture: 'camera',
      completion: 'complete',
      media: { kind: 'media', id: media.media_id },
      generation: { kind: 'generation', id: 'gen-1', variant: 'var-1' },
      duration_seconds: 11.4,
      audio: { requested_bits_per_second: 256000, reported_bits_per_second: 128000, sample_rate: 48000 },
      prompts: PROMPTS,
      marks: take.marks,
      archived_at: null,
    });
    expect(await counts(project)).toEqual({ gallery: 1, takes: 1, local: 0 });
    expect(tab.pendingWork.entries.map((entry) => [entry.status, entry.ended])).toEqual([[ADDING_STATUS, 1]]);
  });

  it('adds a take saved before adding existed, whose add request is null', async () => {
    const project = newProject();
    const take = await seedTake(project, { repaired: false });
    expect(take.add_request).toBeNull();
    const tab = openAddTab(project, { name: 'A' });

    expect((await tab.adder.add(take, tab.host)).kind).toBe('added');

    // No repaired copy: the pieces as saved are the file.
    expect(project.gallery.calls[0]!.bytes).toEqual(WEBM_BYTES);
    expect(await counts(project)).toEqual({ gallery: 1, takes: 1, local: 0 });
  });

  it('keeps a partial take marked partial, and a take with no marks with its note', async () => {
    const project = newProject();
    const reason = 'Recording stopped before it finished.';
    const note = 'The card times could not be matched to the recording, so the take has no card marks.';
    const take = await seedTake(project, { partial: reason, marks: [], cardsNote: note });
    const tab = openAddTab(project, { name: 'A' });

    expect((await tab.adder.add(take, tab.host)).kind).toBe('added');

    const saved = await storedTake(project);
    expect(saved).toMatchObject({ completion: 'partial', partial_reason: reason, cards_note: note, marks: [] });
  });

  it('adds a voice take without a pixel size, as a take that asked for no bit rate', async () => {
    const project = newProject();
    const take = await seedTake(project, { capture: 'voice' });
    const tab = openAddTab(project, { name: 'A' });

    expect((await tab.adder.add(take, tab.host)).kind).toBe('added');

    const [call] = project.gallery.calls;
    expect(call).toMatchObject({ type: 'audio/wav', width: undefined, height: undefined });
    expect(await storedTake(project)).toMatchObject({
      capture: 'voice',
      audio: { requested_bits_per_second: 'unavailable', reported_bits_per_second: 'unavailable', sample_rate: 48000 },
    });
  });

  it('stores the request on the take before anything is sent', async () => {
    const project = newProject();
    const take = await seedTake(project);
    let storedBeforeImport: AddRequest | null = null;
    const tab = openAddTab(project, {
      name: 'A',
      importMedia: async (request) => {
        const now = await project.world.openTakes().get(TAKE_ID);
        storedBeforeImport = storedRequest(now!);
        return project.gallery.importMedia(request);
      },
    });

    await tab.adder.add(take, tab.host);

    expect(storedBeforeImport).toMatchObject({
      version: 1,
      import_id: importIdFor(TAKE_ID),
      document_id: DOCUMENT_ID,
      file: { source: 'repaired', bytes: REPAIRED_BYTES.length },
      duration_seconds: 11.4,
      media: null,
    });
  });

  it('pressing twice in one tab is one walk', async () => {
    const project = newProject();
    const take = await seedTake(project);
    const tab = openAddTab(project, { name: 'A' });

    const [first, second] = await Promise.all([tab.adder.add(take, tab.host), tab.adder.add(take, tab.host)]);

    expect(first).toBe(second);
    expect(project.gallery.calls).toHaveLength(1);
    expect(await counts(project)).toEqual({ gallery: 1, takes: 1, local: 0 });
  });
});

// ------------------------------------------------- every boundary of the walk

/** Each step that sends or writes, and which call of it: `read` 1 is the look before sending, 2 the read-back. */
const BOUNDARIES: readonly (readonly [Step, number])[] = [
  ['store', 1],
  ['import', 1],
  ['store', 2],
  ['create', 1],
  ['read', 2],
  ['remove', 1],
];

describe('a tab that stops at every step boundary', () => {
  for (const [step, nth] of BOUNDARIES) {
    for (const when of ['before', 'after'] as const) {
      describe(`stopped ${when} ${step} ${nth}`, () => {
        async function stopped(): Promise<{ project: Project; take: LocalTake; gone: AddTab }> {
          const project = newProject();
          const take = await seedTake(project);
          const gone = openAddTab(project, { name: 'A', trip: { step, nth, when, mode: 'hang' } });
          void gone.adder.add(take, gone.host);
          await until(() => gone.trip.reached, 'the tab to stop');
          return { project, take, gone };
        }

        it('is told another tab is adding it while that tab is alive, and does nothing', async () => {
          const { project, take } = await stopped();
          const before = { ...(await counts(project)), calls: project.gallery.calls.length };
          const other = openAddTab(project, { name: 'B' });

          const outcome = await other.adder.add(take, other.host);

          expect(outcome).toEqual({ kind: 'busy', message: MESSAGES.elsewhere });
          expect(other.trip.log).toEqual([]);
          expect({ ...(await counts(project)), calls: project.gallery.calls.length }).toEqual(before);
        });

        it('ends with one gallery item, one take and no copy here when one fresh tab retries', async () => {
          const { project, take, gone } = await stopped();
          closeTab(project, gone);
          const fresh = openAddTab(project, { name: 'B' });

          const outcome = await fresh.adder.add(await reloaded(fresh, take), fresh.host);

          expect(outcomeKind(outcome)).toBe('added');
          expect(await counts(project)).toEqual({ gallery: 1, takes: 1, local: 0 });
          expect(await storedTake(project)).toMatchObject({ prompts: PROMPTS, completion: 'complete' });
          // Every attempt sent the one stored file under the one id.
          expect(new Set(project.gallery.calls.map((call) => call.id))).toEqual(new Set([importIdFor(TAKE_ID)]));
          for (const call of project.gallery.calls) expect(call.bytes).toEqual(REPAIRED_BYTES);
        });

        it('ends the same when two fresh tabs retry at once, and a third press afterwards changes nothing', async () => {
          const { project, take, gone } = await stopped();
          closeTab(project, gone);
          const first = openAddTab(project, { name: 'B' });
          const second = openAddTab(project, { name: 'C' });
          const row = await reloaded(first, take);

          const results = await Promise.all([first.adder.add(row, first.host), second.adder.add(row, second.host)]);

          expect(results.map(outcomeKind).sort()).toEqual(['added', 'busy']);
          expect(await counts(project)).toEqual({ gallery: 1, takes: 1, local: 0 });

          // The tab that was told "elsewhere" presses again: the take is already there.
          const again = await second.adder.add(row, second.host);
          expect(again).toEqual({ kind: 'added', documentId: DOCUMENT_ID, cleared: true, message: null });
          expect(await counts(project)).toEqual({ gallery: 1, takes: 1, local: 0 });
        });
      });
    }
  }
});

// --------------------------------------------------------------- lost replies

describe('a reply that is lost', () => {
  it('on the import: the recording is not sent twice, and the retry finishes', async () => {
    const project = newProject();
    const take = await seedTake(project);
    const lost = openAddTab(project, { name: 'A', trip: { step: 'import', nth: 1, when: 'after', mode: 'throw' } });

    const first = await lost.adder.add(take, lost.host);

    expect(first.kind).toBe('kept');
    expect(first).toMatchObject({ message: expect.stringContaining('still on this device') });
    expect(project.gallery.items.size).toBe(1);
    await expectIntact(lost, take);

    const retry = await lost.adder.add(await reloaded(lost, take), lost.host);

    expect(retry.kind).toBe('added');
    expect(await counts(project)).toEqual({ gallery: 1, takes: 1, local: 0 });
    expect(project.gallery.calls).toHaveLength(2);
    expect(project.gallery.calls[1]!.bytes).toEqual(project.gallery.calls[0]!.bytes);
    expect(project.gallery.calls[1]!.id).toBe(project.gallery.calls[0]!.id);
  });

  it('on the create: the retry finds the take and does not write a second one', async () => {
    const project = newProject();
    const take = await seedTake(project);
    const lost = openAddTab(project, { name: 'A', trip: { step: 'create', nth: 1, when: 'after', mode: 'throw' } });

    const first = await lost.adder.add(take, lost.host);

    expect(first.kind).toBe('kept');
    expect((await project.documents.list(TAKE_KIND, { limit: 50 })).items).toHaveLength(1);
    await expectIntact(lost, take);

    const retry = await lost.adder.add(await reloaded(lost, take), lost.host);

    expect(retry.kind).toBe('added');
    expect(await counts(project)).toEqual({ gallery: 1, takes: 1, local: 0 });
    // The imported ids were stored, so the second walk did not import again.
    expect(project.gallery.calls).toHaveLength(1);
  });
});

// ------------------------------------------------- the exact bytes, and the id

describe('the file that is sent', () => {
  it('is the one chosen when adding began: a repaired copy that changed since is refused, and nothing more is sent', async () => {
    const project = newProject();
    const take = await seedTake(project);
    project.gallery.refuseNext = new Error('The project is busy.');
    const tab = openAddTab(project, { name: 'A' });

    const first = await tab.adder.add(take, tab.host);
    expect(first.kind).toBe('kept');
    expect(project.gallery.calls).toHaveLength(1);

    // The copy on the device is made again, with other bytes.
    await tab.takes.saveRepaired(TAKE_ID, new Blob([new Uint8Array([1, 2, 3])], { type: 'video/webm' }));
    const second = await tab.adder.add(await reloaded(tab, take), tab.host);

    expect(second).toMatchObject({ kind: 'kept', message: expect.stringContaining('has changed since adding began') });
    expect(project.gallery.calls).toHaveLength(1);
    expect(project.gallery.items.size).toBe(0);
    expect((await tab.takes.get(TAKE_ID))!.add_request).toMatchObject({ file: { source: 'repaired' } });
  });

  it('is not chosen again when the repaired copy appears later: the pieces that were chosen are sent', async () => {
    const project = newProject();
    const take = await seedTake(project, { repaired: false });
    project.gallery.refuseNext = new Error('The project is busy.');
    const tab = openAddTab(project, { name: 'A' });
    await tab.adder.add(take, tab.host);

    await tab.takes.saveRepaired(TAKE_ID, new Blob([REPAIRED_BYTES], { type: 'video/webm' }));
    const retry = await tab.adder.add(await reloaded(tab, take), tab.host);

    expect(retry.kind).toBe('added');
    expect(project.gallery.calls.map((call) => call.bytes)).toEqual([WEBM_BYTES, WEBM_BYTES]);
  });

  it('is sent again, same id and same bytes, after a rejected import, which is never taken for done', async () => {
    const project = newProject();
    const take = await seedTake(project);
    project.gallery.refuseNext = new Error('The project is full.');
    const tab = openAddTab(project, { name: 'A' });

    const first = await tab.adder.add(take, tab.host);

    expect(first).toMatchObject({ kind: 'kept', message: expect.stringContaining('Astrid did not take the recording') });
    expect(first).toMatchObject({ message: expect.stringContaining('The project is full.') });
    expect(project.gallery.items.size).toBe(0);
    expect(tab.trip.log).not.toContain('create');
    expect(tab.adder.getSnapshot().adds.get(TAKE_ID)).toMatchObject({ kind: 'problem' });
    await expectIntact(tab, take);

    const retry = await tab.adder.add(await reloaded(tab, take), tab.host);

    expect(retry.kind).toBe('added');
    expect(project.gallery.calls.map((call) => call.id)).toEqual([importIdFor(TAKE_ID), importIdFor(TAKE_ID)]);
    expect(project.gallery.calls[1]!.bytes).toEqual(project.gallery.calls[0]!.bytes);
    expect(await counts(project)).toEqual({ gallery: 1, takes: 1, local: 0 });
  });

  it('refuses, keeping the take, when the host says the same id already holds other bytes', async () => {
    const project = newProject();
    const take = await seedTake(project);
    project.gallery.items.set(importIdFor(TAKE_ID), {
      bytes: new Uint8Array([9, 9, 9]),
      result: { mediaId: 'sha256:other', generationId: 'gen-x', variantId: 'var-x' },
    });
    const tab = openAddTab(project, { name: 'A' });

    const outcome = await tab.adder.add(take, tab.host);

    expect(outcome).toMatchObject({ kind: 'kept', message: expect.stringContaining('already holds different media') });
    expect(tab.trip.log).not.toContain('create');
    await expectIntact(tab, take);
  });
});

// ---------------------------------------- read before clearing, never a reply

describe('the take is read again before the copy on the device is cleared', () => {
  it('with a call of its own, after the create and before the removal', async () => {
    const project = newProject();
    const take = await seedTake(project);
    const tab = openAddTab(project, { name: 'A' });

    await tab.adder.add(take, tab.host);

    const log = tab.trip.log;
    expect(log.indexOf('create')).toBeLessThan(log.lastIndexOf('read'));
    expect(log.lastIndexOf('read')).toBeLessThan(log.indexOf('remove'));
  });

  it('keeps the copy when the create answered but the project does not hold the take', async () => {
    const project = newProject();
    const take = await seedTake(project);
    const tab = openAddTab(project, {
      name: 'A',
      // A reply that says it was written, for a take that was never stored.
      wrapDocuments: (documents) => ({
        ...documents,
        list: documents.list.bind(documents),
        get: documents.get.bind(documents),
        update: documents.update.bind(documents),
        create: async (kind, content, id) => ({
          document_id: id!,
          project_id: 'project-1',
          kind,
          content,
          version: 1,
          created_at: '2026-12-31T09:00:00Z',
          updated_at: '2026-12-31T09:00:00Z',
        }),
      }),
    });

    const outcome = await tab.adder.add(take, tab.host);

    expect(outcome.kind).toBe('kept');
    expect(tab.trip.log).not.toContain('remove');
    expect(await counts(project)).toEqual({ gallery: 1, takes: 0, local: 1 });
    await expectIntact(tab, take);
  });

  it('keeps the copy when the stored take is not what was sent', async () => {
    const project = newProject();
    const take = await seedTake(project);
    const tab = openAddTab(project, {
      name: 'A',
      wrapDocuments: (documents) => ({
        ...documents,
        list: documents.list.bind(documents),
        get: documents.get.bind(documents),
        update: documents.update.bind(documents),
        create: async (kind, content, id) => {
          const written = await documents.create(kind, content, id);
          // Somebody else rewrites it before it is read back.
          const other = structuredClone(content as Take) as { prompts: TakePrompt[] };
          other.prompts[0] = { ...other.prompts[0]!, lines: [{ id: 'l1', label: '1a', text: 'Different words.' }] };
          documents.write(id!, other);
          return written;
        },
      }),
    });

    const outcome = await tab.adder.add(take, tab.host);

    expect(outcome).toMatchObject({ kind: 'kept', message: expect.stringContaining('not what was sent') });
    expect(tab.trip.log).not.toContain('remove');
    await expectIntact(tab, take);
  });

  it('keeps the copy when the read-back itself fails', async () => {
    const project = newProject();
    const take = await seedTake(project);
    const tab = openAddTab(project, { name: 'A', trip: { step: 'read', nth: 2, when: 'before', mode: 'throw' } });

    const outcome = await tab.adder.add(take, tab.host);

    expect(outcome.kind).toBe('kept');
    expect(tab.trip.log).not.toContain('remove');
    await expectIntact(tab, take);
  });
});

// ------------------------------------------------------ nothing is lost, said

describe('a take that cannot be added', () => {
  it('keeps the copy and sends nothing when the take is one the project holds a different version of', async () => {
    const project = newProject();
    const take = await seedTake(project);
    const other = structuredClone(takeDocumentOf(take, { media_id: 'sha256:x', generation_id: 'g', variant_id: 'v' })) as {
      prompts: TakePrompt[];
    };
    other.prompts[0] = { ...other.prompts[0]!, lines: [{ id: 'l1', label: '1a', text: 'Some other words.' }] };
    project.documents.seed(DOCUMENT_ID, TAKE_KIND, other);
    const tab = openAddTab(project, { name: 'A' });

    const outcome = await tab.adder.add(take, tab.host);

    expect(outcome).toMatchObject({ kind: 'kept', message: expect.stringContaining('different take') });
    expect(project.gallery.calls).toEqual([]);
    expect(project.documents.stored(DOCUMENT_ID)!.content).toEqual(other);
    expect((await tab.takes.get(TAKE_ID))!.add_request).toBeNull();
    await expectIntact(tab, take);
  });

  it('keeps the copy when the project holds the same words with other media', async () => {
    const project = newProject();
    const take = await seedTake(project);
    const stored = takeDocumentOf(take, { media_id: 'sha256:elsewhere', generation_id: 'gen-9', variant_id: 'var-9' });
    project.documents.seed(DOCUMENT_ID, TAKE_KIND, stored);
    const tab = openAddTab(project, { name: 'A' });

    const outcome = await tab.adder.add(take, tab.host);

    expect(outcome).toMatchObject({ kind: 'kept', message: expect.stringContaining('different take') });
    expect(project.documents.stored(DOCUMENT_ID)!.content).toEqual(stored);
    expect(tab.trip.log).not.toContain('remove');
    await expectIntact(tab, take);
  });

  it('keeps the copy when what is stored under its name is not a take at all', async () => {
    const project = newProject();
    const take = await seedTake(project);
    project.documents.seed(DOCUMENT_ID, TAKE_KIND, { hello: 'there' });
    const tab = openAddTab(project, { name: 'A' });

    const outcome = await tab.adder.add(take, tab.host);

    expect(outcome.kind).toBe('kept');
    expect(project.gallery.calls).toEqual([]);
    await expectIntact(tab, take);
  });

  it('recognises its own take under that name, even when only the copy here was left', async () => {
    const project = newProject();
    const take = await seedTake(project);
    const first = openAddTab(project, { name: 'A', trip: { step: 'remove', nth: 1, when: 'before', mode: 'throw' } });
    const outcome = await first.adder.add(take, first.host);
    // The take is in Astrid and read back; only clearing the copy here failed.
    expect(outcome).toMatchObject({ kind: 'added', cleared: false });
    expect(await counts(project)).toEqual({ gallery: 1, takes: 1, local: 1 });

    const again = openAddTab(project, { name: 'B' });
    const retry = await again.adder.add(await reloaded(again, take), again.host);

    expect(retry).toEqual({ kind: 'added', documentId: DOCUMENT_ID, cleared: true, message: null });
    expect(await counts(project)).toEqual({ gallery: 1, takes: 1, local: 0 });
    expect(project.gallery.calls).toHaveLength(1);
  });

  it('refuses a storage failure before anything is sent', async () => {
    const project = newProject();
    const take = await seedTake(project);
    const tab = openAddTab(project, { name: 'A', trip: { step: 'store', nth: 1, when: 'before', mode: 'throw' } });

    const outcome = await tab.adder.add(take, tab.host);

    expect(outcome).toMatchObject({ kind: 'kept', message: expect.stringContaining('nothing was sent') });
    expect(project.gallery.calls).toEqual([]);
    expect((await project.documents.list(TAKE_KIND, { limit: 50 })).items).toEqual([]);
    await expectIntact(tab, take);

    const retry = await tab.adder.add(await reloaded(tab, take), tab.host);
    expect(retry.kind).toBe('added');
    expect(await counts(project)).toEqual({ gallery: 1, takes: 1, local: 0 });
  });

  it('does nothing in another project than the one the take was recorded in', async () => {
    const project = newProject();
    const take = await seedTake(project);
    project.open = 'project-2';
    const tab = openAddTab(project, { name: 'A' });

    const outcome = await tab.adder.add(take, tab.host);

    expect(outcome).toEqual({ kind: 'not-here', message: MESSAGES.otherProject });
    expect(tab.trip.log).toEqual([]);
    expect(project.gallery.calls).toEqual([]);
    expect((await tab.takes.get(TAKE_ID))!.add_request).toBeNull();
    await expectIntact(tab, take);
  });

  it('stops where it is when the editor moves to another project mid-way, and finishes once it is back', async () => {
    const project = newProject();
    const take = await seedTake(project);
    const tab = openAddTab(project, {
      name: 'A',
      importMedia: async (request) => {
        const imported = await project.gallery.importMedia(request);
        project.open = 'project-2';
        return imported;
      },
    });

    const outcome = await tab.adder.add(take, tab.host);

    expect(outcome).toEqual({ kind: 'not-here', message: MESSAGES.otherProject });
    expect(tab.trip.log).not.toContain('create');
    await expectIntact(tab, take);

    project.open = 'project-1';
    const retry = await tab.adder.add(await reloaded(tab, take), tab.host);

    expect(retry.kind).toBe('added');
    expect(project.gallery.calls).toHaveLength(1);
    expect(await counts(project)).toEqual({ gallery: 1, takes: 1, local: 0 });
  });

  it('refuses a take the pack would not store, before any import', async () => {
    const project = newProject();
    // Marks that run past the take's own length.
    const take = await seedTake(project, { duration: 5 });
    const tab = openAddTab(project, { name: 'A' });

    const outcome = await tab.adder.add(take, tab.host);

    expect(outcome).toMatchObject({ kind: 'kept', message: expect.stringContaining('nothing was sent') });
    expect(tab.trip.log).toEqual([]);
    expect(project.gallery.calls).toEqual([]);
    await expectIntact(tab, take);
  });

  it('refuses a take whose document would be larger than the hosted route takes, before any import', async () => {
    const project = newProject();
    const words = 'w'.repeat(2000);
    const big: TakePrompt[] = Array.from({ length: 100 }, (_, i) => ({
      id: `prompt-${i + 1}`,
      card_id: `c${i + 1}`,
      pickup_id: null,
      lines: Array.from({ length: 6 }, (_, k) => ({ id: `l${k + 1}`, label: `${k + 1}`, text: words })),
      points: [],
    }));
    expect(JSON.stringify(big).length).toBeGreaterThan(MAX_TAKE_DOCUMENT_BYTES);
    const take = await seedTake(project, { prompts: big, marks: [] });
    const tab = openAddTab(project, { name: 'A' });

    const outcome = await tab.adder.add(take, tab.host);

    expect(outcome).toMatchObject({ kind: 'kept', message: expect.stringContaining('too many words') });
    expect(tab.trip.log).toEqual([]);
    expect(project.gallery.calls).toEqual([]);
    await expectIntact(tab, take);
  });

  it('says so, and does nothing, when the editor offers no import', async () => {
    const project = newProject();
    const take = await seedTake(project);
    const tab = openAddTab(project, { name: 'A', withoutImport: true });

    const outcome = await tab.adder.add(take, tab.host);

    expect(outcome).toEqual({ kind: 'not-here', message: MESSAGES.noEditor });
    expect(tab.trip.log).toEqual([]);
  });
});

// ------------------------------------------------------- delete, Stop, tabs

describe('while a take is being added', () => {
  it('cannot be deleted here or in another tab, and the editor can stop it between steps', async () => {
    const project = newProject();
    const take = await seedTake(project);
    const opened = gate();
    const tab = openAddTab(project, {
      name: 'A',
      importMedia: async (request) => {
        await opened.promise;
        return project.gallery.importMedia(request);
      },
    });
    const other = openAddTab(project, { name: 'B' });

    const walking = tab.adder.add(take, tab.host);
    await until(() => tab.pendingWork.open.length === 1 && tab.trip.log.includes('import'), 'the import to start');

    expect(await tab.adder.remove(take)).toMatchObject({ removed: false });
    expect(await other.adder.remove(take)).toEqual({ removed: false, message: MESSAGES.elsewhere });
    expect(tab.adder.getSnapshot().adds.get(TAKE_ID)).toMatchObject({ kind: 'working' });
    expect(await counts(project)).toMatchObject({ local: 1 });

    // The Stop in the editor's bar: the walk stops before its next step, and nothing is lost.
    void tab.pendingWork.pressStop(ADDING_STATUS);
    opened.open();
    const outcome = await walking;

    expect(outcome).toMatchObject({ kind: 'kept', message: expect.stringContaining('Stopped') });
    expect(tab.pendingWork.open).toEqual([]);
    expect(tab.trip.log).not.toContain('create');
    await expectIntact(tab, take);

    // It carries on from what was stored, without sending the recording again.
    const retry = await tab.adder.add(await reloaded(tab, take), tab.host);
    expect(retry.kind).toBe('added');
    expect(project.gallery.calls).toHaveLength(1);
    expect(await counts(project)).toEqual({ gallery: 1, takes: 1, local: 0 });
  });

  it('can be deleted once nothing is adding it', async () => {
    const project = newProject();
    const take = await seedTake(project);
    const tab = openAddTab(project, { name: 'A' });

    expect(await tab.adder.remove(take)).toEqual({ removed: true, message: null });
    expect(await counts(project)).toEqual({ gallery: 0, takes: 0, local: 0 });
  });

  it('is told to wait when another take is already being added in this tab', async () => {
    const project = newProject();
    const first = await seedTake(project);
    const second = await seedTake(project, { id: 'take-A-2' });
    const opened = gate();
    const tab = openAddTab(project, {
      name: 'A',
      importMedia: async (request) => {
        await opened.promise;
        return project.gallery.importMedia(request);
      },
    });

    const walking = tab.adder.add(first, tab.host);
    await until(() => tab.trip.log.includes('import'), 'the import to start');
    const refused = await tab.adder.add(second, tab.host);

    expect(refused).toEqual({ kind: 'busy', message: MESSAGES.another });
    opened.open();
    await walking;
    expect((await tab.adder.add((await tab.takes.get('take-A-2'))!, tab.host)).kind).toBe('added');
    expect(await counts(project)).toEqual({ gallery: 2, takes: 2, local: 0 });
  });
});

// ------------------------------------------------------------ add to timeline

describe('putting a take that is in Astrid on the timeline', () => {
  const MEDIA: StoredMedia = { media_id: 'sha256:1', generation_id: 'gen-1', variant_id: 'var-1' };

  async function inAstrid(): Promise<{ record: TakeRecord }> {
    const project = newProject();
    const take = await seedTake(project);
    return { record: { documentId: DOCUMENT_ID, version: 1, take: takeDocumentOf(take, MEDIA), updatedAt: '2026-12-31T09:00:00Z' } };
  }

  it('sends the stored ids and the take reference, once, however many times it is pressed', async () => {
    const { record } = await inAstrid();
    const project = newProject();
    const opened = gate();
    const sent: unknown[] = [];
    const tab = openAddTab(project, {
      name: 'A',
      placeMedia: async (request) => {
        sent.push(request);
        await opened.promise;
        return { placed: true, clipId: 'clip-1', trackId: 'track-1' };
      },
    });

    const first = tab.adder.place(record, tab.host);
    const second = tab.adder.place(record, tab.host);
    await second;
    opened.open();
    await first;

    expect(sent).toEqual([
      {
        media: { mediaId: 'sha256:1', generationId: 'gen-1', variantId: 'var-1' },
        app: { recorder: { take_id: DOCUMENT_ID } },
      },
    ]);
    expect(tab.adder.getSnapshot().places.get(DOCUMENT_ID)).toEqual({
      kind: 'placed',
      message: 'Added at the playhead. Undo removes it.',
    });
  });

  it('shows the sentence of each refusal the editor returns', async () => {
    const { record } = await inAstrid();
    const project = newProject();
    const sentences = [
      'Open a timeline before placing recorded media.',
      "That recording is not in this project's media, so it was not placed.",
      'The recording did not fit on this timeline at the playhead.',
    ];
    let at = 0;
    const tab = openAddTab(project, {
      name: 'A',
      placeMedia: async () => ({ placed: false, reason: 'placement', message: sentences[at++]! }),
    });

    for (const sentence of sentences) {
      await tab.adder.place(record, tab.host);
      expect(tab.adder.getSnapshot().places.get(DOCUMENT_ID)).toEqual({ kind: 'refused', message: sentence });
    }
  });

  it('turns a thrown error into a plain sentence, and can be pressed again', async () => {
    const { record } = await inAstrid();
    const project = newProject();
    let calls = 0;
    const tab = openAddTab(project, {
      name: 'A',
      placeMedia: async () => {
        calls += 1;
        throw new Error('The timeline store went away');
      },
    });

    await tab.adder.place(record, tab.host);

    const state = tab.adder.getSnapshot().places.get(DOCUMENT_ID);
    expect(state).toMatchObject({ kind: 'refused', message: expect.stringContaining('could not be put on the timeline') });
    expect(state).toMatchObject({ message: expect.stringContaining('The timeline store went away.') });
    await tab.adder.place(record, tab.host);
    expect(calls).toBe(2);
  });

  it('says there is no stored copy for a take without a generation, and sends nothing', async () => {
    const { record } = await inAstrid();
    const project = newProject();
    let calls = 0;
    const tab = openAddTab(project, {
      name: 'A',
      placeMedia: async () => {
        calls += 1;
        return { placed: true, clipId: 'c', trackId: 't' };
      },
    });

    await tab.adder.place({ ...record, take: { ...record.take, generation: null } }, tab.host);

    expect(calls).toBe(0);
    expect(tab.adder.getSnapshot().places.get(DOCUMENT_ID)).toEqual({ kind: 'refused', message: MESSAGES.noCopy });
  });

  it('the take it places from is the one the adder wrote', async () => {
    const project = newProject();
    const take = await seedTake(project);
    const tab = openAddTab(project, { name: 'A' });
    await tab.adder.add(take, tab.host);
    const saved = await storedTake(project);

    expect(sameTake(saved, takeDocumentOf(take, { media_id: saved.media.id, generation_id: saved.generation!.id, variant_id: saved.generation!.variant! }))).toBe(true);
  });
});
