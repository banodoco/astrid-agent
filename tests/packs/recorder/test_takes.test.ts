/**
 * The Recorder's takes: the words a visit froze, the rules a take keeps, and the
 * storage a retry can trust.
 *
 * The examples the pack ships are read as data here — the take, the script it was
 * read from, and the reference a timeline clip carries back to it — so a sample
 * can never drift from what the code does. The host's compiled check is the
 * pack's own `schemas/take.v1.json`, the same file the panel compiles, so the two
 * cannot disagree about what a take is.
 *
 * `ctx.creative.documents` is stood in for by `documentsFake`, which enforces
 * versions and pages at 50 the way the Runtime does.
 */
import { describe, expect, it } from 'vitest';
import { createDocumentSchemaChecker } from '@astrid/editor-sdk';
import {
  MAX_TAKE_DIFFERENCES,
  TAKE_KIND,
  TAKE_MARKER,
  TAKE_PAGE_LIMIT,
  archiveTake,
  buildTake,
  clipAppRecorder,
  createTake,
  freezePrompt,
  listTakes,
  readTake,
  sameTake,
  takeDocumentProblems,
  takeProblems,
  takesForItem,
  unarchiveTake,
  type Take,
  type TakeAudio,
  type TakeMark,
  type TakePrompt,
  type TakeRecord,
  type TakeSchemaCheck,
} from '../../../astrid/packs/recorder/ui/recorder/takes';
import { editLine, insertPickup, type Script, type ScriptRef } from '../../../astrid/packs/recorder/ui/recorder/script';
import { buildRun } from '../../../astrid/packs/recorder/ui/recorder/views/record/run';
import { fakeDocuments, type FakeDocuments } from './documentsFake';
import takeSchema from '../../../astrid/packs/recorder/schemas/take.v1.json';
import scriptSample from '../../../astrid/packs/recorder/samples/script-studio-tour.json';
import takeSample from '../../../astrid/packs/recorder/examples/take-studio-tour.json';
import clipSample from '../../../astrid/packs/recorder/examples/clip-app-recorder.json';

/** The declared format, compiled the way the panel compiles it. */
const CHECK: TakeSchemaCheck = createDocumentSchemaChecker(takeSchema).check;

/** The pack's own script sample, read as this pack's script. */
const SCRIPT = scriptSample as unknown as Script;
/** The pack's own take sample: a camera take of `SCRIPT`'s first two cards. */
const TAKE = takeSample as unknown as Take;

const TAKE_ID = 'document:take-1';
const LATER_ID = 'document:take-2';
const MEDIA: ScriptRef = { kind: 'media', id: 'sha256:3f1c0b7d' };
const AUDIO: TakeAudio = {
  requested_bits_per_second: 256000,
  reported_bits_per_second: 128000,
  sample_rate: 48000,
};

/** What the engine reports about one finished capture of the whole script. */
const RECORDING = {
  scriptId: 'document:script-1',
  scriptVersion: 7,
  recordedAt: '2026-12-30T12:00:00Z',
  capture: 'camera',
  completion: 'complete',
  media: MEDIA,
  generation: { kind: 'generation', id: 'gen-1', variant: 'var-1' },
  durationSeconds: 11.4,
  audio: AUDIO,
} as const;

function prompt(id: string, cardId: string, pickupId: string | null = null): TakePrompt {
  return freezePrompt(SCRIPT, { id, card_id: cardId, pickup_id: pickupId });
}

function mark(id: string, promptId: string, start: number, end: number): TakeMark {
  return { id, prompt_id: promptId, start, end };
}

/** A record for a take that is not in a surface: what a caller holds after reading one. */
function held(take: Take, documentId = TAKE_ID, version = 3): TakeRecord {
  return { documentId, version, take, updatedAt: '2026-12-30T12:00:01Z' };
}

/** The stored content, as this pack's own take. */
function storedTake(documents: FakeDocuments, documentId = TAKE_ID): Take {
  const document = documents.stored(documentId);
  if (!document) throw new Error(`document ${documentId} is not here`);
  return document.content as Take;
}

/** A project with the sample take already stored, and the record the panel read. */
async function withStoredTake(): Promise<{ documents: FakeDocuments; record: TakeRecord }> {
  const documents = fakeDocuments();
  documents.seed(TAKE_ID, TAKE_KIND, TAKE);
  const read = await readTake(documents, TAKE_ID, CHECK);
  if (read.status !== 'loaded') throw new Error(`the take was refused: ${read.problems.join('; ')}`);
  return { documents, record: read.record };
}

describe('the example take the pack ships', () => {
  it('passes the declared schema and the pack rules', () => {
    expect(takeProblems(TAKE)).toEqual([]);
    expect(takeDocumentProblems(TAKE, CHECK)).toEqual([]);
  });

  it('holds exactly the words freezing those visits shows', () => {
    expect(TAKE.prompts).toEqual([prompt('prompt-1', 'c1'), prompt('prompt-2', 'c4', 'pickup-1')]);
  });
});

describe('freezing the words shown', () => {
  it("copies the card's own lines and points", () => {
    expect(prompt('prompt-1', 'c1')).toEqual({
      id: 'prompt-1',
      card_id: 'c1',
      pickup_id: null,
      lines: [
        { id: 'l1', label: '1a', text: 'This is the room I work in.' },
        { id: 'l2', label: '1b', text: "Everything here is within arm's reach." },
      ],
      points: [],
    });
  });

  it("reads a pickup's replacement words for its own line, and its own points", () => {
    expect(prompt('prompt-2', 'c4', 'pickup-1')).toEqual({
      id: 'prompt-2',
      card_id: 'c4',
      pickup_id: 'pickup-1',
      lines: [
        { id: 'l4', label: '4a', text: 'This is where every scene starts.' },
        { id: 'l5', label: '4b', text: 'One slider changes the entire room.' },
      ],
      // `null` points on the pickup means the card's own, point id and all.
      points: [{ id: 'p1', text: 'One slider changes the room.', emphasis: 'One slider' }],
    });
  });

  it('leaves the frozen words alone when the script is edited afterwards', () => {
    const frozen = prompt('prompt-2', 'c4');
    const edited = editLine(SCRIPT, 'l5', { text: 'One slider changes everything.' });

    expect(freezePrompt(edited, { id: 'prompt-2', card_id: 'c4' }).lines).not.toEqual(frozen.lines);
    expect(frozen.lines.find((line) => line.id === 'l5')!.text).toBe('One slider changes the whole room.');
  });

  it('refuses a card or a pickup the script no longer has', () => {
    expect(() => freezePrompt(SCRIPT, { id: 'prompt-9', card_id: 'c9' })).toThrow(/no longer in the script/);
    expect(() => freezePrompt(SCRIPT, { id: 'prompt-9', card_id: 'c4', pickup_id: 'pickup-9' })).toThrow(
      /no longer in the script/,
    );
  });

  it('refuses a pickup that reads a line of another card', () => {
    expect(() => freezePrompt(SCRIPT, { id: 'prompt-1', card_id: 'c4', pickup_id: 'pickup-2' })).toThrow(
      /another card/,
    );
  });

  it('refuses a card with no lines to show', () => {
    const bare: Script = { ...SCRIPT, cards: [{ ...SCRIPT.cards[0]!, lines: [] }] };

    expect(() => freezePrompt(bare, { id: 'prompt-1', card_id: 'c1' })).toThrow(/no lines/);
  });
});

describe('building and checking a take', () => {
  it('names the script it was read from, and is the same take as the example', () => {
    const take = buildTake(
      RECORDING,
      [prompt('prompt-1', 'c1'), prompt('prompt-2', 'c4', 'pickup-1')],
      TAKE.marks,
    );

    expect(take).toMatchObject({
      schema: TAKE_MARKER,
      subject: { kind: 'record', id: 'document:script-1' },
      script_version: 7,
      capture: 'camera',
      completion: 'complete',
      media: MEDIA,
      generation: { kind: 'generation', id: 'gen-1', variant: 'var-1' },
      duration_seconds: 11.4,
      archived_at: null,
    });
    expect(sameTake(take, TAKE)).toBe(true);
  });

  it('refuses a mark that runs past the take', () => {
    expect(takeProblems({ ...TAKE, marks: [mark('m1', 'prompt-1', 0, 99)] })).toEqual([
      "The mark on card c1 ends at 99 seconds, after the take's own 11.4 seconds",
    ]);
  });

  it('refuses a mark that starts before the take does, and one that ends where it starts', () => {
    expect(takeProblems({ ...TAKE, marks: [mark('m1', 'prompt-1', -1, 6.2)] })).toEqual([
      'The mark on card c1 starts at -1 seconds, before the take does',
    ]);
    expect(takeProblems({ ...TAKE, marks: [mark('m1', 'prompt-1', 6.2, 6.2)] })).toEqual([
      'The mark on card c1 ends at 6.2 seconds, at or before its own start of 6.2',
    ]);
  });

  it('refuses marks that are out of order', () => {
    expect(takeProblems({ ...TAKE, marks: [TAKE.marks[1]!, TAKE.marks[0]!] })).toEqual([
      'The mark on card c1 starts at 0 seconds, before the mark before it ends at 11.4 seconds',
    ]);
  });

  it('refuses a mark that names no prompt of this take, and one id for two items', () => {
    expect(takeProblems({ ...TAKE, marks: [mark('m9', 'prompt-9', 0, 4)] })).toEqual([
      'The mark "m9" names prompt "prompt-9", which the take does not have',
    ]);
    expect(
      takeProblems({ ...TAKE, duration_seconds: 20, marks: [...TAKE.marks, mark('m1', 'prompt-2', 12, 20)] }),
    ).toEqual([
      'The mark on card c4 is recorded as the same item as The mark on card c1, so the take cannot be read safely',
    ]);
  });

  describe('a take of several pickups', () => {
    /** The studio tour with `extra` open pickups added, recorded together as the Record view records them. */
    function pickupTake(extra: readonly { id: string; line: string }[]): Take {
      let script = SCRIPT;
      for (const { id, line } of extra) {
        script = insertPickup(
          script,
          { id, line_id: line, title: id, text_override: `Said again: ${id}`, points: null, direction: null, target_seconds: null, status: 'open' },
          script.pickups.length,
        );
      }
      const run = buildRun(script, { kind: 'pickups', cardId: null }, { documentId: 'document:script-1', version: 7 }, 'camera')!;
      const marks = run.prompts.map((visit, i) => mark(`mark-${i + 1}`, visit.id, i * 2, i * 2 + 2));
      return buildTake({ ...RECORDING, durationSeconds: run.prompts.length * 2 }, run.prompts, marks);
    }

    it('keeps two pickups on different lines of one card, which share the card’s points', () => {
      const take = pickupTake([{ id: 'pickup-a', line: 'l4' }]);
      // The sample's own open pickup is on l5 of the same card: two visits, one set of point ids.
      expect(take.prompts.map((visit) => visit.card_id)).toEqual(['c4', 'c4']);
      expect(take.prompts[0]!.points.map((point) => point.id)).toEqual(take.prompts[1]!.points.map((point) => point.id));
      expect(takeDocumentProblems(take, CHECK)).toEqual([]);
    });

    it('keeps two pickups on one line, which share the line’s id', () => {
      const take = pickupTake([{ id: 'pickup-b', line: 'l5' }]);
      expect(take.prompts.map((visit) => visit.lines[0]!.id)).toEqual(['l5', 'l5']);
      expect(takeDocumentProblems(take, CHECK)).toEqual([]);
    });

    it('still refuses one id for two items inside a single visit, and for two visits or marks', () => {
      const [first] = TAKE.prompts;
      const twice = { ...first!, lines: [...first!.lines, first!.lines[0]!] };
      expect(takeProblems({ ...TAKE, prompts: [twice, TAKE.prompts[1]!] })).toEqual([
        'A line of The visit to card c1 is recorded as the same item as A line of The visit to card c1, so the take cannot be read safely',
      ]);
      expect(takeProblems({ ...TAKE, prompts: [first!, { ...TAKE.prompts[1]!, id: first!.id }] })).toContain(
        'The visit to card c4 is recorded as the same item as The visit to card c1, so the take cannot be read safely',
      );
    });

    it('finds the saved visits to a line that two visits show, one per visit', () => {
      const take = pickupTake([{ id: 'pickup-b', line: 'l5' }]);
      const record: TakeRecord = { documentId: TAKE_ID, version: 1, take, updatedAt: '2026-12-30T12:00:00Z' };
      expect(takesForItem([record], SCRIPT, 'l5').map((use) => use.prompt.id)).toEqual(['prompt-1', 'prompt-2']);
    });
  });

  it('refuses a take that says it lasted no time, and one recorded at no time', () => {
    expect(takeProblems({ ...TAKE, duration_seconds: 0 })).toEqual([
      'The take says it lasted 0 seconds, so nothing can be placed from it',
    ]);
    expect(takeProblems({ ...TAKE, recorded_at: 'yesterday' })).toEqual([
      'The take was recorded at "yesterday", which is not a time takes can be ordered by',
    ]);
  });

  it('refuses a rate that is neither a positive whole number nor unavailable', () => {
    expect(takeProblems({ ...TAKE, audio: { ...AUDIO, sample_rate: 'forty-eight thousand' } })).toEqual([
      'The sample rate the browser reported is "forty-eight thousand"; a rate the browser did not report is recorded as "unavailable"',
    ]);
    expect(takeProblems({ ...TAKE, audio: { ...AUDIO, reported_bits_per_second: 0 } })).toEqual([
      'The audio bit rate the browser reported is 0, which is not a rate',
    ]);
  });

  it('accepts a rate the browser never reported, and a take that asked for none', () => {
    expect(
      takeProblems({
        ...TAKE,
        audio: { requested_bits_per_second: 'unavailable', reported_bits_per_second: 128000, sample_rate: 48000 },
      }),
    ).toEqual([]);
  });

  it('refuses a take with no prompts at all, through the declared schema, and writes nothing', async () => {
    const documents = fakeDocuments();

    const refused = await createTake(documents, { ...TAKE, prompts: [] }, CHECK, TAKE_ID);

    expect(refused.status).toBe('refused');
    if (refused.status !== 'refused') throw new Error('expected a refusal');
    expect(refused.problems.some((problem) => problem.startsWith('prompts: '))).toBe(true);
    expect(documents.stored(TAKE_ID)).toBeUndefined();
  });

  it('refuses a document written as another version before anything else', () => {
    expect(takeDocumentProblems({ ...TAKE, schema: 'recorder.take/v2' }, CHECK)).toEqual([
      'the take says "recorder.take/v2" where this pack writes "recorder.take/v1"',
    ]);
    // The marker is checked before the schema, so a document of another shape is
    // still refused for the reason that matters.
    expect(takeDocumentProblems({ schema: 'recorder.script/v1' }, CHECK)).toEqual([
      'the take says "recorder.script/v1" where this pack writes "recorder.take/v1"',
    ]);
  });
});

describe('storing a take', () => {
  it("creates it under the caller's id and reads it back", async () => {
    const documents = fakeDocuments();

    const created = await createTake(documents, TAKE, CHECK, TAKE_ID);

    expect(created).toMatchObject({
      status: 'saved',
      already: false,
      record: { documentId: TAKE_ID, version: 1, take: TAKE },
    });
    expect(documents.stored(TAKE_ID)!.kind).toBe(TAKE_KIND);
    expect(documents.stored(TAKE_ID)!.content).toEqual(TAKE);
  });

  it('refuses to write a take the check will not accept', async () => {
    const documents = fakeDocuments();

    const refused = await createTake(documents, { ...TAKE, duration_seconds: -1 }, CHECK, TAKE_ID);

    expect(refused).toEqual({
      status: 'refused',
      problems: ['The take says it lasted -1 seconds, so nothing can be placed from it'],
    });
    expect(documents.stored(TAKE_ID)).toBeUndefined();
  });

  it('reports the same take under a taken id as saved, and writes nothing', async () => {
    const { documents, record } = await withStoredTake();

    const again = await createTake(documents, record.take, CHECK, TAKE_ID);

    expect(again).toMatchObject({ status: 'saved', already: true, record: { version: 1 } });
    expect(documents.updates).toEqual([]);
  });

  it('refuses a different take under a taken id, naming what differs, and keeps the stored one', async () => {
    const { documents } = await withStoredTake();
    const other = buildTake(
      { ...RECORDING, durationSeconds: 12, media: { kind: 'media', id: 'sha256:other' } },
      [prompt('prompt-5', 'c1')],
      [mark('m5', 'prompt-5', 0, 12)],
    );

    const refused = await createTake(documents, other, CHECK, TAKE_ID);

    expect(refused).toEqual({
      status: 'refused',
      problems: [
        'duration_seconds: 12 here, 11.4 in the take already stored',
        'marks: 1 here, 2 in the take already stored',
        'media.id: "sha256:other" here, "sha256:3f1c0b7d" in the take already stored',
        'prompts: 1 here, 2 in the take already stored',
      ],
    });
    expect(storedTake(documents)).toEqual(TAKE);
  });

  it('names a changed word by the path a person can find it at', async () => {
    const { documents } = await withStoredTake();
    const other: Take = {
      ...TAKE,
      prompts: TAKE.prompts.map((item, index) =>
        index === 0
          ? { ...item, lines: item.lines.map((line, at) => (at === 0 ? { ...line, text: 'This is the room.' } : line)) }
          : item,
      ),
    };

    const refused = await createTake(documents, other, CHECK, TAKE_ID);

    expect(refused).toEqual({
      status: 'refused',
      problems: [
        'prompts[0].lines[0].text: "This is the room." here, "This is the room I work in." in the take already stored',
      ],
    });
  });

  it('stops naming differences once there are more than a reader will read', async () => {
    const { documents } = await withStoredTake();
    const other = buildTake(
      {
        ...RECORDING,
        scriptVersion: 8,
        recordedAt: '2026-12-30T15:00:00Z',
        capture: 'voice',
        completion: 'partial',
        durationSeconds: 12,
        media: { kind: 'media', id: 'sha256:other' },
        audio: { requested_bits_per_second: 128000, reported_bits_per_second: 64000, sample_rate: 44100 },
      },
      [prompt('prompt-5', 'c1')],
      [mark('m5', 'prompt-5', 0, 12)],
    );

    const refused = await createTake(documents, other, CHECK, TAKE_ID);

    if (refused.status !== 'refused') throw new Error('expected a refusal');
    expect(refused.problems).toHaveLength(MAX_TAKE_DIFFERENCES + 1);
    expect(refused.problems[MAX_TAKE_DIFFERENCES]).toMatch(/^and \d+ more differences$/);
  });

  it('reads one back, and refuses a document of another version or one that is not there', async () => {
    const { documents } = await withStoredTake();
    documents.write(TAKE_ID, { ...TAKE, schema: 'recorder.take/v2' });

    expect(await readTake(documents, TAKE_ID, CHECK)).toEqual({
      status: 'refused',
      problems: ['the take says "recorder.take/v2" where this pack writes "recorder.take/v1"'],
    });
    expect(await readTake(documents, 'document:take-9', CHECK)).toEqual({
      status: 'refused',
      problems: ['take "document:take-9" is not in this project'],
    });
  });
});

describe("listing a script's takes", () => {
  it('follows every page and lists only this script, surviving a broken one', async () => {
    const documents = fakeDocuments();
    for (let index = 0; index <= TAKE_PAGE_LIMIT; index += 1) {
      documents.seed(`document:take-${index}`, TAKE_KIND, TAKE);
    }
    documents.seed('document:other', TAKE_KIND, { ...TAKE, subject: { kind: 'record', id: 'document:script-2' } });
    documents.seed('document:broken', TAKE_KIND, { schema: 'recorder.take/v2' });

    const summaries = await listTakes(documents, 'document:script-1');

    expect(summaries).toHaveLength(TAKE_PAGE_LIMIT + 1);
    expect(summaries[summaries.length - 1]).toMatchObject({
      documentId: `document:take-${TAKE_PAGE_LIMIT}`,
      version: 1,
    });
    expect(documents.listCalls).toEqual([`${TAKE_KIND}@0`, `${TAKE_KIND}@50`]);
  });

  it('reports the archive time and the document time of a take that is put away', async () => {
    const documents = fakeDocuments();
    documents.seed(TAKE_ID, TAKE_KIND, { ...TAKE, archived_at: '2026-12-30T13:00:00Z' });

    const summaries = await listTakes(documents, 'document:script-1');

    expect(summaries).toMatchObject([
      { documentId: TAKE_ID, version: 1, recordedAt: '2026-12-30T12:00:00Z', archivedAt: '2026-12-30T13:00:00Z' },
    ]);
    expect(summaries[0]!.updatedAt).toBe(documents.stored(TAKE_ID)!.updated_at);
  });
});

describe('archiving a take', () => {
  it('writes the archive time given and keeps the rest of the take', async () => {
    const { documents, record } = await withStoredTake();

    const saved = await archiveTake(documents, record, '2026-12-30T13:00:00Z', CHECK);

    expect(saved).toMatchObject({ status: 'saved', record: { version: 2 } });
    expect(storedTake(documents)).toEqual({ ...TAKE, archived_at: '2026-12-30T13:00:00Z' });
    expect(documents.updates).toEqual([
      expect.objectContaining({ documentId: TAKE_ID, expectedVersion: 1, accepted: true }),
    ]);
  });

  it('puts a take back without losing a change somebody else made beside it', async () => {
    const { documents } = await withStoredTake();
    documents.write(TAKE_ID, { ...TAKE, archived_at: '2026-12-30T13:00:00Z' });
    const read = await readTake(documents, TAKE_ID, CHECK);
    if (read.status !== 'loaded') throw new Error('the take was refused');
    documents.write(TAKE_ID, { ...read.record.take, script_version: 8 });

    const saved = await unarchiveTake(documents, read.record, CHECK);

    // The stored take had moved on, so the first write was refused and the one
    // field this call owns was replayed onto what was there.
    expect(saved).toMatchObject({ status: 'saved', record: { version: 4 } });
    expect(storedTake(documents)).toEqual({ ...TAKE, script_version: 8, archived_at: null });
  });

  it('reports a retry as saved when the stored take already says it', async () => {
    const { documents, record } = await withStoredTake();
    documents.write(TAKE_ID, { ...TAKE, archived_at: '2026-12-30T13:00:00Z' });

    const saved = await archiveTake(documents, record, '2026-12-30T13:00:00Z', CHECK);

    expect(saved).toMatchObject({ status: 'saved', record: { version: 2 } });
    expect(documents.updates.map((update) => update.accepted)).toEqual([false]);
  });

  it('keeps both versions when somebody else archived it first', async () => {
    const { documents, record } = await withStoredTake();
    documents.write(TAKE_ID, { ...TAKE, archived_at: '2026-12-30T13:00:00Z' });

    const refused = await archiveTake(documents, record, '2026-12-30T14:00:00Z', CHECK);

    expect(refused).toEqual({
      status: 'conflict',
      theirs: { version: 2, take: { ...TAKE, archived_at: '2026-12-30T13:00:00Z' } },
      problems: ['Somebody archived this take while you were deciding'],
    });
    expect(storedTake(documents).archived_at).toBe('2026-12-30T13:00:00Z');
  });
});

describe('mapping a take back to the script', () => {
  const first = held(TAKE);
  const later = buildTake(
    { ...RECORDING, recordedAt: '2026-12-30T15:00:00Z' },
    [prompt('prompt-3', 'c1')],
    [mark('m3', 'prompt-3', 0, 5)],
  );
  const second = held(later, LATER_ID, 1);

  it('lists a card, a line and a pickup by their visits, newest take first', () => {
    expect(takesForItem([first, second], SCRIPT, 'c1').map((use) => use.record.documentId)).toEqual([
      LATER_ID,
      TAKE_ID,
    ]);
    expect(takesForItem([first, second], SCRIPT, 'l5')).toEqual([
      expect.objectContaining({
        record: first,
        prompt: prompt('prompt-2', 'c4', 'pickup-1'),
        mark: TAKE.marks[1],
        words_changed: false,
      }),
    ]);
    expect(takesForItem([first, second], SCRIPT, 'pickup-1').map((use) => use.prompt.id)).toEqual(['prompt-2']);
  });

  it('lists nothing for an item no take shows', () => {
    expect(takesForItem([first, second], SCRIPT, 'l7')).toEqual([]);
  });

  it('says the words changed when the script moved on since', () => {
    const edited = editLine(SCRIPT, 'l1', { text: 'This is the room we work in.' });

    expect(takesForItem([first], SCRIPT, 'l1')[0]!.words_changed).toBe(false);
    expect(takesForItem([first], edited, 'l1')[0]!.words_changed).toBe(true);
  });

  it("says the words did not change for a line a pickup's own words replaced", () => {
    const edited = editLine(SCRIPT, 'l5', { text: 'One slider changes everything.' });

    // The visit read the pickup, so the card's line underneath it is not what
    // was shown; changing it did not change the words of this attempt.
    expect(takesForItem([first], edited, 'l5')[0]!.words_changed).toBe(false);
  });

  it('says the words changed for a pickup whose replacement words changed', () => {
    const edited: Script = {
      ...SCRIPT,
      pickups: SCRIPT.pickups.map((item) =>
        item.id === 'pickup-1' ? { ...item, text_override: 'One slider changes every single room.' } : item,
      ),
    };

    expect(takesForItem([first], edited, 'pickup-1')[0]!.words_changed).toBe(true);
  });

  it('says the words changed when the script no longer has that card', () => {
    const shorter: Script = { ...SCRIPT, cards: [SCRIPT.cards[1]!] };

    expect(takesForItem([first], shorter, 'c1')[0]!.words_changed).toBe(true);
  });
});

describe('the reference a clip carries', () => {
  it('is the example the pack ships, with and without a mark', () => {
    expect(clipSample.clip.app).toEqual(clipAppRecorder('document:take-1', 'm1'));
    expect(clipAppRecorder('document:take-1')).toEqual({ recorder: { take_id: 'document:take-1' } });
  });

  it('holds nothing but the take and its mark under the app namespace', () => {
    expect(Object.keys(clipSample.clip.app)).toEqual(['recorder']);
    expect(Object.keys(clipSample.clip.app.recorder).sort()).toEqual(['mark_id', 'take_id']);
  });

  it('names a mark of the take the pack ships beside it', () => {
    expect(TAKE.marks.some((takeMark) => takeMark.id === clipSample.clip.app.recorder.mark_id)).toBe(true);
  });
});
