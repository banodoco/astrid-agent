/**
 * The Recorder's storage: listing, reading, creating and the conflict rule.
 *
 * `ctx.creative.documents` is stood in for by `documentsFake`, which enforces
 * versions and pages at 50 the way the Runtime does. The host's schema checker
 * arrives with K-4, so these tests pass their own: what is proved here is that
 * a malformed or unknown-version document is refused and described, never
 * overwritten, and that a save which loses a race either lands both edits or
 * writes nothing at all.
 */
import { describe, expect, it } from 'vitest';
import {
  MAX_SAVE_ATTEMPTS,
  SCRIPT_PAGE_LIMIT,
  createScript,
  getScript,
  listScripts,
  openScriptStore,
  saveScript,
  type ScriptDocuments,
  type ScriptRecord,
  type ScriptSchemaCheck,
} from '../../../astrid/packs/recorder/ui/recorder/records';
import {
  SCRIPT_KIND,
  ScriptEditError,
  applyEdit,
  deleteLine,
  editCard,
  editLine,
  editScript,
  emptyScript,
  moveLine,
  type Script,
  type ScriptCard,
  type ScriptEdit,
  type ScriptRef,
} from '../../../astrid/packs/recorder/ui/recorder/script';
import { fakeDocuments, type FakeDocuments } from './documentsFake';

const SCRIPT_ID = 'document:script-1';
const SUBJECT: ScriptRef = { kind: 'project', id: 'project-1' };

/** Stands in for K-4's compiled check: one rule of the schema, so the plumbing is proved. */
const cardsAreAList: ScriptSchemaCheck = (content) => {
  if (content && typeof content === 'object' && 'cards' in content && Array.isArray(content.cards)) return [];
  return [{ path: 'cards', message: 'should be array' }];
};

const noSchemaRules: ScriptSchemaCheck = () => [];

function card(id: string, lineIds: readonly string[], title = `${id} title`): ScriptCard {
  return {
    id,
    label: id,
    title,
    lines: lineIds.map((lineId) => ({ id: lineId, label: 'a', text: `${lineId} text` })),
    points: [],
    direction: null,
    target_seconds: null,
    visual: null,
  };
}

/** A stored script with card `c1` (lines `l1`, `l2`) and card `c2` (line `l3`). */
function studioTour(): Script {
  return {
    ...emptyScript(SUBJECT, { title: 'Studio tour' }),
    cards: [card('c1', ['l1', 'l2']), card('c2', ['l3'])],
    pickups: [],
  };
}

/** What is stored now, as this pack's own script: the surface keeps content as `unknown`. */
function storedScript(documents: FakeDocuments, documentId = SCRIPT_ID): Script {
  const document = documents.stored(documentId);
  if (!document) throw new Error(`document ${documentId} is not here`);
  return document.content as Script;
}

function textOf(script: Script, cardId: string, lineId: string): string {
  const parent = script.cards.find((item) => item.id === cardId)!;
  return parent.lines.find((line) => line.id === lineId)!.text;
}

async function readRecord(
  documents: FakeDocuments,
  check: ScriptSchemaCheck = noSchemaRules,
): Promise<ScriptRecord> {
  const read = await getScript(documents, SCRIPT_ID, check);
  if (read.status !== 'loaded') throw new Error(`the script was refused: ${read.problems.join('; ')}`);
  return read.record;
}

/** A project with one stored script, and the record the panel read. */
async function openStudioTour(): Promise<{ documents: FakeDocuments; record: ScriptRecord }> {
  const documents = fakeDocuments();
  documents.seed(SCRIPT_ID, SCRIPT_KIND, studioTour());
  return { documents, record: await readRecord(documents) };
}

/**
 * A surface that holds its writes until the test lets them through, so a save can
 * be held in flight while the person keeps typing. Releasing lets every later
 * write through as well.
 */
function gatedUpdates(documents: FakeDocuments): {
  readonly surface: ScriptDocuments;
  readonly waiting: () => number;
  readonly release: () => void;
} {
  const waiting: (() => void)[] = [];
  let open = false;
  return {
    surface: {
      ...documents,
      async update(documentId, content, expectedVersion) {
        if (!open) {
          // The runtime here has no `Promise.withResolvers`, so the gate keeps its own.
          await new Promise<void>((resolve) => waiting.push(resolve));
        }
        return documents.update(documentId, content, expectedVersion);
      },
    },
    waiting: () => waiting.length,
    release: () => {
      open = true;
      for (const resolve of waiting.splice(0)) resolve();
    },
  };
}

const panelEdit: ScriptEdit = { op: 'edit-line', lineId: 'l1', patch: { text: 'l1 by the panel' } };
const agentEdit: ScriptEdit = { op: 'edit-line', lineId: 'l3', patch: { text: 'l3 by the agent' } };
const rename: ScriptEdit = { op: 'edit-script', patch: { title: 'The studio, second take' } };
const laterEdit: ScriptEdit = { op: 'edit-line', lineId: 'l3', patch: { text: 'l3, typed while saving' } };

describe('listing scripts', () => {
  it('follows every page, not only the first', async () => {
    const documents = fakeDocuments();
    for (let index = 0; index <= SCRIPT_PAGE_LIMIT; index += 1) {
      documents.seed(`document:script-${index}`, SCRIPT_KIND, { ...studioTour(), title: `Script ${index}` });
    }

    const summaries = await listScripts(documents);

    expect(summaries).toHaveLength(SCRIPT_PAGE_LIMIT + 1);
    expect(summaries.map((summary) => summary.documentId)).toContain(`document:script-${SCRIPT_PAGE_LIMIT}`);
    expect(summaries[summaries.length - 1]).toMatchObject({ title: `Script ${SCRIPT_PAGE_LIMIT}`, version: 1 });
    expect(documents.listCalls).toEqual([`${SCRIPT_KIND}@0`, `${SCRIPT_KIND}@50`]);
  });

  it("lists this pack's scripts and nothing else, and survives a broken one", async () => {
    const documents = fakeDocuments();
    documents.seed(SCRIPT_ID, SCRIPT_KIND, studioTour());
    documents.seed('document:take-1', 'recorder.take', { schema: 'recorder.take/v1' });
    documents.seed('document:broken', SCRIPT_KIND, { schema: 'recorder.script/v2', title: 7 });

    const summaries = await listScripts(documents);

    expect(summaries.map((summary) => summary.documentId)).toEqual([SCRIPT_ID, 'document:broken']);
    expect(summaries[1]).toMatchObject({ title: '', archivedAt: null });
  });
});

describe('reading a script', () => {
  it('refuses a script from another version, and leaves it exactly as it was', async () => {
    const documents = fakeDocuments();
    const stored = { ...studioTour(), schema: 'recorder.script/v2' };
    documents.seed(SCRIPT_ID, SCRIPT_KIND, stored);

    const read = await getScript(documents, SCRIPT_ID, noSchemaRules);

    expect(read).toEqual({
      status: 'refused',
      problems: ['the script says "recorder.script/v2" where this pack writes "recorder.script/v1"'],
    });
    expect(documents.stored(SCRIPT_ID)!.content).toEqual(stored);
    expect(documents.updates).toEqual([]);
  });

  it('refuses a document the schema check rejects, naming the field', async () => {
    const documents = fakeDocuments();
    documents.seed(SCRIPT_ID, SCRIPT_KIND, { ...studioTour(), cards: 'three' });

    expect(await getScript(documents, SCRIPT_ID, cardsAreAList)).toEqual({
      status: 'refused',
      problems: ['cards: should be array'],
    });
  });

  it('refuses a script that is not in the project, without inventing one', async () => {
    const documents = fakeDocuments();

    expect(await getScript(documents, SCRIPT_ID, noSchemaRules)).toEqual({
      status: 'refused',
      problems: [`script "${SCRIPT_ID}" is not in this project`],
    });
    expect(documents.stored(SCRIPT_ID)).toBeUndefined();
  });
});

describe('creating a script', () => {
  it('stores an empty script of this kind and reads it back', async () => {
    const documents = fakeDocuments();

    const created = await createScript(documents, SUBJECT, noSchemaRules, {
      documentId: SCRIPT_ID,
      title: 'Studio tour',
    });

    expect(created).toMatchObject({ status: 'loaded', record: { documentId: SCRIPT_ID, version: 1 } });
    expect(documents.stored(SCRIPT_ID)!.kind).toBe(SCRIPT_KIND);
    expect(storedScript(documents)).toEqual(emptyScript(SUBJECT, { title: 'Studio tour' }));
  });

  it('refuses an id that is already taken rather than overwriting it', async () => {
    const { documents } = await openStudioTour();

    const refused = await createScript(documents, SUBJECT, noSchemaRules, { documentId: SCRIPT_ID });

    expect(refused).toEqual({
      status: 'refused',
      problems: ['a script with that id is already there; open it instead'],
    });
    expect(storedScript(documents)).toEqual(studioTour());
  });
});

describe('saving', () => {
  it('sends the version it read, and writes the edit', async () => {
    const { documents, record } = await openStudioTour();

    const saved = await saveScript(documents, record, [panelEdit], noSchemaRules);

    expect(saved).toMatchObject({ status: 'saved', record: { version: 2 } });
    expect(documents.updates).toEqual([expect.objectContaining({ expectedVersion: 1, accepted: true })]);
    expect(textOf(storedScript(documents), 'c1', 'l1')).toBe('l1 by the panel');
  });

  it('writes nothing when there is nothing to write', async () => {
    const { documents, record } = await openStudioTour();

    expect(await saveScript(documents, record, [], noSchemaRules)).toEqual({ status: 'saved', record });
    expect(documents.updates).toEqual([]);
  });

  it('keeps both edits when the panel writes first and the agent second', async () => {
    const { documents, record } = await openStudioTour();

    const first = await saveScript(documents, record, [panelEdit], noSchemaRules);
    const second = await saveScript(documents, record, [agentEdit], noSchemaRules);

    expect(first.status).toBe('saved');
    expect(second.status).toBe('saved');
    expect(documents.updates.map((update) => update.expectedVersion)).toEqual([1, 1, 2]);
    expect(storedScript(documents)).toEqual(applyEdit(applyEdit(record.script, panelEdit), agentEdit));
  });

  it('keeps both edits when the agent writes first and the panel second', async () => {
    const { documents, record } = await openStudioTour();

    const first = await saveScript(documents, record, [agentEdit], noSchemaRules);
    const second = await saveScript(documents, record, [panelEdit], noSchemaRules);

    expect(first.status).toBe('saved');
    expect(second.status).toBe('saved');
    expect(documents.updates.map((update) => update.expectedVersion)).toEqual([1, 1, 2]);
    // The same script either way round: neither order can lose the other's edit.
    expect(storedScript(documents)).toEqual(applyEdit(applyEdit(record.script, panelEdit), agentEdit));
  });

  it('reapplies a line the panel edited twice, next to an unrelated agent edit', async () => {
    const { documents, record } = await openStudioTour();
    documents.write(SCRIPT_ID, applyEdit(record.script, agentEdit));

    const result = await saveScript(
      documents,
      record,
      [{ op: 'edit-line', lineId: 'l1', patch: { text: 'l1, first pass' } }, panelEdit],
      noSchemaRules,
    );

    // Both edits are the panel's own: the earlier one is not a second writer of `l1`.
    expect(result).toMatchObject({ status: 'saved', record: { version: 3 } });
    expect(textOf(storedScript(documents), 'c1', 'l1')).toBe('l1 by the panel');
    expect(textOf(storedScript(documents), 'c2', 'l3')).toBe('l3 by the agent');
  });

  it('reapplies an inserted card followed by an edit to a later card', async () => {
    const { documents, record } = await openStudioTour();
    documents.write(SCRIPT_ID, editCard(record.script, 'c1', { title: 'c1 by the agent' }));

    const result = await saveScript(
      documents,
      record,
      [
        { op: 'insert-card', card: card('c9', ['l9']), at: 0 },
        { op: 'edit-card', cardId: 'c2', patch: { title: 'c2 by the panel' } },
      ],
      noSchemaRules,
    );

    // The insert is the panel's own, and it moves `c2` along by one; that is not
    // the agent moving it.
    expect(result).toMatchObject({ status: 'saved', record: { version: 3 } });
    expect(storedScript(documents).cards.map((item) => item.id)).toEqual(['c9', 'c1', 'c2']);
    expect(storedScript(documents).cards[1]!.title).toBe('c1 by the agent');
    expect(storedScript(documents).cards[2]!.title).toBe('c2 by the panel');
  });

  it('reapplies a rename beside an unrelated agent edit', async () => {
    const { documents, record } = await openStudioTour();
    documents.write(SCRIPT_ID, applyEdit(record.script, agentEdit));

    const result = await saveScript(documents, record, [rename], noSchemaRules);

    // The title is the one the rename was made on, so the agent's line is no
    // reason to stop: the rename lands beside it.
    expect(result).toMatchObject({ status: 'saved', record: { version: 3 } });
    expect(storedScript(documents).title).toBe('The studio, second take');
    expect(textOf(storedScript(documents), 'c2', 'l3')).toBe('l3 by the agent');
  });

  it('shows both versions when both sides renamed the script, and writes neither', async () => {
    const { documents, record } = await openStudioTour();
    documents.write(SCRIPT_ID, editScript(record.script, { title: 'Studio tour, by the agent' }));

    const result = await saveScript(documents, record, [rename], noSchemaRules);

    expect(result).toMatchObject({ status: 'conflict', mine: { version: 1 }, theirs: { version: 2 } });
    if (result.status !== 'conflict') throw new Error('expected a conflict');
    expect(result.problems).toEqual([
      'The script was renamed to “Studio tour, by the agent” by someone else',
    ]);
    expect(result.mine.script.title).toBe('The studio, second take');
    expect(result.theirs.script.title).toBe('Studio tour, by the agent');
    expect(storedScript(documents).title).toBe('Studio tour, by the agent');
    expect(documents.updates.every((update) => !update.accepted)).toBe(true);
  });

  it('reads an answer that was lost as saved, not as a conflict with its own text', async () => {
    const { documents, record } = await openStudioTour();
    // The write lands, but its answer never gets back to the caller.
    const lossy: ScriptDocuments = {
      ...documents,
      async update(documentId, content) {
        documents.write(documentId, content);
        throw new Error('the connection dropped before the answer arrived');
      },
    };

    await expect(saveScript(lossy, record, [panelEdit], noSchemaRules)).rejects.toThrow(/connection dropped/);
    expect(textOf(storedScript(documents), 'c1', 'l1')).toBe('l1 by the panel');

    const retried = await saveScript(documents, record, [panelEdit], noSchemaRules);

    // The retry is stale, but what is stored is what it sent: saved, and no
    // second write landed.
    expect(retried).toMatchObject({ status: 'saved', record: { version: 2 } });
    expect(documents.updates).toHaveLength(1);
    expect(documents.updates.every((update) => !update.accepted)).toBe(true);
    expect(textOf(storedScript(documents), 'c1', 'l1')).toBe('l1 by the panel');
  });

  it('shows both versions when the same line was edited on both sides, and writes neither', async () => {
    const { documents, record } = await openStudioTour();
    documents.write(SCRIPT_ID, editLine(record.script, 'l1', { text: 'l1 by the agent' }));

    const result = await saveScript(documents, record, [panelEdit], noSchemaRules);

    expect(result).toMatchObject({ status: 'conflict', mine: { version: 1 }, theirs: { version: 2 } });
    if (result.status !== 'conflict') throw new Error('expected a conflict');
    expect(result.problems).toEqual(['Line a was changed by someone else']);
    expect(textOf(result.mine.script, 'c1', 'l1')).toBe('l1 by the panel');
    expect(textOf(result.theirs.script, 'c1', 'l1')).toBe('l1 by the agent');
    expect(textOf(storedScript(documents), 'c1', 'l1')).toBe('l1 by the agent');
    expect(documents.updates.every((update) => !update.accepted)).toBe(true);
  });

  it('treats a line the agent moved as a conflict, not as the same place', async () => {
    const { documents, record } = await openStudioTour();
    documents.write(SCRIPT_ID, moveLine(record.script, 'l1', 1));

    const result = await saveScript(documents, record, [panelEdit], noSchemaRules);

    expect(result).toMatchObject({ status: 'conflict' });
    if (result.status !== 'conflict') throw new Error('expected a conflict');
    expect(result.problems).toEqual(['Line a was moved in the stored script']);
    expect(documents.updates.every((update) => !update.accepted)).toBe(true);
  });

  it('treats a line the agent deleted as a conflict', async () => {
    const { documents, record } = await openStudioTour();
    documents.write(SCRIPT_ID, deleteLine(record.script, 'l2'));

    const result = await saveScript(
      documents,
      record,
      [{ op: 'edit-line', lineId: 'l2', patch: { text: 'l2 by the panel' } }],
      noSchemaRules,
    );

    expect(result).toMatchObject({ status: 'conflict' });
    if (result.status !== 'conflict') throw new Error('expected a conflict');
    expect(result.problems).toEqual(['Line a was taken out of the stored script']);
  });

  it('treats deleting or moving an item the agent edited as a conflict', async () => {
    const { documents, record } = await openStudioTour();
    documents.write(SCRIPT_ID, editCard(record.script, 'c2', { title: 'The desk' }));

    const deleted = await saveScript(documents, record, [{ op: 'delete-card', cardId: 'c2' }], noSchemaRules);
    const moved = await saveScript(documents, record, [{ op: 'move-card', cardId: 'c2', to: 0 }], noSchemaRules);

    expect(deleted).toMatchObject({ status: 'conflict' });
    expect(moved).toMatchObject({ status: 'conflict' });
    if (deleted.status !== 'conflict' || moved.status !== 'conflict') throw new Error('expected conflicts');
    expect(deleted.problems).toEqual(['Card c2 was changed by someone else']);
    expect(moved.problems).toEqual(['Card c2 was changed by someone else']);
    expect(documents.updates.every((update) => !update.accepted)).toBe(true);
  });

  it('refuses, and writes nothing, when the stored script became one this pack cannot read', async () => {
    const { documents, record } = await openStudioTour();
    documents.write(SCRIPT_ID, { ...studioTour(), schema: 'recorder.script/v2' });

    const result = await saveScript(documents, record, [panelEdit], noSchemaRules);

    expect(result).toMatchObject({ status: 'refused' });
    if (result.status !== 'refused') throw new Error('expected a refusal');
    expect(result.problems[0]).toMatch(/recorder\.script\/v2/);
    // The one attempt was made and refused; the unreadable script is still there.
    expect(documents.updates.every((update) => !update.accepted)).toBe(true);
    expect(storedScript(documents).schema).toBe('recorder.script/v2');
  });

  it('refuses an edit the pack itself would not make, before writing anything', async () => {
    const { documents, record } = await openStudioTour();

    await expect(
      saveScript(documents, record, [{ op: 'edit-line', lineId: 'l9', patch: { text: 'x' } }], noSchemaRules),
    ).rejects.toThrow(ScriptEditError);
    expect(documents.updates).toEqual([]);
  });

  it('gives up after a bounded number of attempts instead of following a moving script for ever', async () => {
    const { documents, record } = await openStudioTour();

    // Another writer lands an edit elsewhere just before every attempt, so each
    // one is stale yet still replayable: the retry bound is what stops it.
    let raced = 0;
    const racing: ScriptDocuments = {
      ...documents,
      async update(documentId, content, expectedVersion) {
        raced += 1;
        documents.write(documentId, editLine(storedScript(documents), 'l3', { text: `l3 by the agent, ${raced}` }));
        return documents.update(documentId, content, expectedVersion);
      },
    };

    const result = await saveScript(racing, record, [panelEdit], noSchemaRules);

    expect(result).toMatchObject({ status: 'refused' });
    if (result.status !== 'refused') throw new Error('expected a refusal');
    expect(result.problems).toEqual([
      `the stored script changed ${MAX_SAVE_ATTEMPTS} times while saving; nothing was written`,
    ]);
    expect(documents.updates).toHaveLength(MAX_SAVE_ATTEMPTS);
    expect(documents.updates.every((update) => !update.accepted)).toBe(true);
    expect(textOf(storedScript(documents), 'c1', 'l1')).toBe('l1 text');
  });
});

describe('the open script', () => {
  it('reports a refresh with nothing to do, then adopts a script it has not seen', async () => {
    const { documents, record } = await openStudioTour();
    const store = openScriptStore(documents, record, noSchemaRules);

    expect(await store.refresh()).toMatchObject({ status: 'unchanged' });
    documents.write(SCRIPT_ID, editCard(record.script, 'c2', { title: 'The desk' }));

    const reloaded = await store.refresh();

    expect(reloaded).toMatchObject({ status: 'reloaded', record: { version: 2 } });
    expect(store.script().cards[1]!.title).toBe('The desk');
    expect(store.hasDraft()).toBe(false);
  });

  it('never replaces an unsaved draft, and keeps both edits when it is saved', async () => {
    const { documents, record } = await openStudioTour();
    const store = openScriptStore(documents, record, noSchemaRules);
    store.apply(panelEdit);
    documents.write(SCRIPT_ID, applyEdit(record.script, agentEdit));

    const refreshed = await store.refresh();

    expect(refreshed).toMatchObject({ status: 'kept-draft', record: { version: 2 } });
    if (refreshed.status !== 'kept-draft') throw new Error('expected the draft to be kept');
    expect(refreshed.problems).toEqual(['the stored script changed (version 1 to 2); your unsaved draft is kept']);
    expect(textOf(store.script(), 'c1', 'l1')).toBe('l1 by the panel');

    expect(await store.save()).toMatchObject({ status: 'saved', record: { version: 3 } });
    expect(storedScript(documents)).toEqual(applyEdit(applyEdit(record.script, panelEdit), agentEdit));
    expect(store.hasDraft()).toBe(false);
  });

  it('keeps the draft when a person has to choose between two edits of one line', async () => {
    const { documents, record } = await openStudioTour();
    const store = openScriptStore(documents, record, noSchemaRules);
    store.apply(panelEdit);
    documents.write(SCRIPT_ID, editLine(record.script, 'l1', { text: 'l1 by the agent' }));

    const conflict = await store.save();
    if (conflict.status !== 'conflict') throw new Error('expected a conflict');
    expect(store.hasDraft()).toBe(true);
    expect(textOf(store.script(), 'c1', 'l1')).toBe('l1 by the panel');
    expect(textOf(storedScript(documents), 'c1', 'l1')).toBe('l1 by the agent');

    // Choosing theirs takes the stored script and drops the draft that clashed with it.
    expect(await store.useTheirs(conflict)).toMatchObject({ status: 'reloaded', record: { version: 2 } });
    expect(store.hasDraft()).toBe(false);
    expect(textOf(store.script(), 'c1', 'l1')).toBe('l1 by the agent');
  });

  it('refuses to write when the stored script cannot be read, and says why', async () => {
    const { documents, record } = await openStudioTour();
    const store = openScriptStore(documents, record, noSchemaRules);
    store.apply(panelEdit);
    documents.write(SCRIPT_ID, { ...studioTour(), schema: 'recorder.script/v2' });

    expect(await store.refresh()).toMatchObject({ status: 'refused' });
    const saved = await store.save();

    expect(saved).toMatchObject({ status: 'refused' });
    if (saved.status !== 'refused') throw new Error('expected a refusal');
    expect(saved.problems[0]).toMatch(/recorder\.script\/v2/);
    expect(store.hasDraft()).toBe(true);
    expect(documents.updates.every((update) => !update.accepted)).toBe(true);
    expect(storedScript(documents).schema).toBe('recorder.script/v2');
  });

  it('keeps an edit made while a save is in flight, and joins a second save to the first', async () => {
    const { documents, record } = await openStudioTour();
    const gate = gatedUpdates(documents);
    const store = openScriptStore(gate.surface, record, noSchemaRules);
    store.apply(panelEdit);

    const inFlight = store.save();
    expect(gate.waiting()).toBe(1);
    store.apply(laterEdit);
    const joined = store.save();

    gate.release();
    expect(await inFlight).toMatchObject({ status: 'saved', record: { version: 2 } });
    // One draft means one write: the second call joined the one in flight.
    expect(documents.updates).toHaveLength(1);
    expect(joined).toBe(inFlight);
    expect(textOf(storedScript(documents), 'c1', 'l1')).toBe('l1 by the panel');
    // The later edit is the draft now, not something the saved one carried away.
    expect(store.hasDraft()).toBe(true);
    expect(textOf(store.script(), 'c2', 'l3')).toBe('l3, typed while saving');

    expect(await store.save()).toMatchObject({ status: 'saved', record: { version: 3 } });
    expect(store.hasDraft()).toBe(false);
    expect(textOf(storedScript(documents), 'c1', 'l1')).toBe('l1 by the panel');
    expect(textOf(storedScript(documents), 'c2', 'l3')).toBe('l3, typed while saving');
  });

  it('does not drop words typed after the conflict was shown when theirs is chosen', async () => {
    const { documents, record } = await openStudioTour();
    const store = openScriptStore(documents, record, noSchemaRules);
    store.apply(panelEdit);
    documents.write(SCRIPT_ID, editLine(record.script, 'l1', { text: 'l1 by the agent' }));
    const conflict = await store.save();
    if (conflict.status !== 'conflict') throw new Error('expected a conflict');

    store.apply(laterEdit);
    const answer = await store.useTheirs(conflict);

    // The choice was about the draft as it stood: it has moved, so it is asked again.
    expect(answer).toMatchObject({ status: 'conflict', through: 2 });
    expect(store.hasDraft()).toBe(true);
    expect(textOf(store.script(), 'c1', 'l1')).toBe('l1 by the panel');
    expect(textOf(store.script(), 'c2', 'l3')).toBe('l3, typed while saving');
  });

  it('lets a refused edit leave the draft exactly as it was', async () => {
    const { documents, record } = await openStudioTour();
    const store = openScriptStore(documents, record, noSchemaRules);
    store.apply(panelEdit);

    expect(() => store.apply({ op: 'edit-line', lineId: 'l9', patch: { text: 'x' } })).toThrow(ScriptEditError);
    expect(textOf(store.script(), 'c1', 'l1')).toBe('l1 by the panel');
  });
});

/** A store holding the panel's edit of `l1`, and the conflict the agent's own edit of it caused. */
async function conflictOverL1(otherEdits: readonly ScriptEdit[] = []) {
  const { documents, record } = await openStudioTour();
  const store = openScriptStore(documents, record, noSchemaRules);
  store.apply(panelEdit);
  documents.write(
    SCRIPT_ID,
    [{ op: 'edit-line', lineId: 'l1', patch: { text: 'l1 by the agent' } } as ScriptEdit, ...otherEdits].reduce(
      (script, edit) => applyEdit(script, edit),
      storedScript(documents),
    ),
  );
  const shown = await store.save();
  if (shown.status !== 'conflict') throw new Error('expected a conflict');
  return { documents, store, shown };
}

describe('keeping my words', () => {
  it("writes the draft over the stored script, keeping what the draft never touched", async () => {
    const { documents, store, shown } = await conflictOverL1([agentEdit]);

    expect(await store.keepMine(shown)).toMatchObject({ status: 'saved' });

    expect(textOf(storedScript(documents), 'c1', 'l1')).toBe('l1 by the panel');
    expect(textOf(storedScript(documents), 'c2', 'l3')).toBe('l3 by the agent');
    expect(store.hasDraft()).toBe(false);
  });

  it("writes over the other writer's version of the very line the person changed", async () => {
    const { documents, store, shown } = await conflictOverL1();

    expect(await store.keepMine(shown)).toMatchObject({ status: 'saved' });

    expect(textOf(storedScript(documents), 'c1', 'l1')).toBe('l1 by the panel');
    // The rest of the agent's version is left as it stands.
    expect(textOf(storedScript(documents), 'c1', 'l2')).toBe('l2 text');
  });

  it('refuses when the item the person changed has gone, and keeps their words to copy', async () => {
    const { documents, record } = await openStudioTour();
    const store = openScriptStore(documents, record, noSchemaRules);
    documents.write(SCRIPT_ID, applyEdit(storedScript(documents), { op: 'delete-card', cardId: 'c1' }));
    store.apply(panelEdit);
    const shown = await store.save();
    if (shown.status !== 'conflict') throw new Error('expected a conflict');

    const result = await store.keepMine(shown);

    expect(result.status).toBe('conflict');
    if (result.status !== 'conflict') throw new Error('expected a conflict');
    expect(result.problems.join('; ')).toEqual('Line a was taken out of the stored script');
    expect(textOf(result.mine.script, 'c1', 'l1')).toBe('l1 by the panel');
    expect(textOf(store.script(), 'c1', 'l1')).toBe('l1 by the panel');
    expect(store.hasDraft()).toBe(true);
    // Nothing was written: the card the agent took away is still gone, and the
    // line the person changed is not in the stored script at all.
    expect(storedScript(documents).cards.map((item) => item.id)).toEqual(['c2']);
  });

  it('refuses a script the format will not take, before writing anything', async () => {
    const { documents, record } = await openStudioTour();
    const store = openScriptStore(documents, record, () => [{ path: 'cards', message: 'is not accepted' }]);
    store.apply(panelEdit);

    const result = await store.save();

    expect(result).toMatchObject({ status: 'refused' });
    expect(documents.updates).toHaveLength(0);
    expect(textOf(storedScript(documents), 'c1', 'l1')).toBe('l1 text');
  });

  it('does not overwrite a version it was never shown: the choice is asked again', async () => {
    const { documents, store, shown } = await conflictOverL1();
    // Another change to the same line lands after the conflict was shown.
    documents.write(SCRIPT_ID, editLine(storedScript(documents), 'l1', { text: 'l1 by a third writer' }));
    const accepted = documents.updates.filter((update) => update.accepted).length;

    const answer = await store.keepMine(shown);

    expect(answer).toMatchObject({ status: 'conflict', theirs: { version: 3 } });
    expect(documents.updates.filter((update) => update.accepted)).toHaveLength(accepted);
    expect(textOf(storedScript(documents), 'c1', 'l1')).toBe('l1 by a third writer');
    expect(store.hasDraft()).toBe(true);

    // Choosing again, now about version 3, is what writes.
    if (answer.status !== 'conflict') throw new Error('expected a conflict');
    expect(await store.keepMine(answer)).toMatchObject({ status: 'saved' });
    expect(textOf(storedScript(documents), 'c1', 'l1')).toBe('l1 by the panel');
  });

  it('does not repeat an overriding write that meets a newer version while it is sent', async () => {
    const { documents, record } = await openStudioTour();
    const surface: ScriptDocuments = {
      ...documents,
      async update(documentId, content, expectedVersion) {
        // A third writer gets in just before the override reaches the store.
        documents.write(documentId, editLine(storedScript(documents), 'l1', { text: 'l1 by a third writer' }));
        return documents.update(documentId, content, expectedVersion);
      },
    };
    const store = openScriptStore(documents, record, noSchemaRules);
    store.apply(panelEdit);
    documents.write(SCRIPT_ID, editLine(record.script, 'l1', { text: 'l1 by the agent' }));
    const shown = await store.save();
    if (shown.status !== 'conflict') throw new Error('expected a conflict');
    const raced = openScriptStore(surface, await readRecord(documents), noSchemaRules);
    raced.apply(panelEdit);

    const answer = await raced.keepMine({ ...shown, theirs: { ...shown.theirs, version: 2 } });

    expect(answer.status).toBe('conflict');
    expect(documents.updates.filter((update) => update.accepted)).toHaveLength(0);
    expect(textOf(storedScript(documents), 'c1', 'l1')).toBe('l1 by a third writer');
  });
});

describe('what was typed after another writer changed an item', () => {
  /** The panel edits `l1`; the agent edits `l3` while that save waits; then the person edits `l3`. */
  async function typedWhileSaving(later: ScriptEdit) {
    const { documents, record } = await openStudioTour();
    const gate = gatedUpdates(documents);
    const store = openScriptStore(gate.surface, record, noSchemaRules);
    store.apply(panelEdit);
    const inFlight = store.save();
    documents.write(SCRIPT_ID, applyEdit(storedScript(documents), agentEdit));
    store.apply(later);
    gate.release();
    return { documents, store, first: await inFlight };
  }

  it('never writes a later edit of an item over the version the agent stored meanwhile', async () => {
    const { documents, store, first } = await typedWhileSaving(laterEdit);

    expect(first).toMatchObject({ status: 'saved' });
    const second = await store.save();

    expect(second.status).toBe('conflict');
    if (second.status !== 'conflict') throw new Error('expected a conflict');
    expect(second.problems).toEqual(['Line a was changed by someone else']);
    expect(textOf(second.mine.script, 'c2', 'l3')).toBe('l3, typed while saving');
    expect(textOf(second.theirs.script, 'c2', 'l3')).toBe('l3 by the agent');
    // Only the first write was made; the agent's words are what is stored.
    expect(documents.updates.filter((update) => update.accepted)).toHaveLength(1);
    expect(textOf(storedScript(documents), 'c2', 'l3')).toBe('l3 by the agent');
    expect(textOf(storedScript(documents), 'c1', 'l1')).toBe('l1 by the panel');
  });

  it('treats an item deleted after the agent changed it as a conflict, not a failure', async () => {
    const { documents, store } = await typedWhileSaving({ op: 'delete-line', lineId: 'l3' });

    const second = await store.save();

    expect(second.status).toBe('conflict');
    expect(documents.updates.filter((update) => update.accepted)).toHaveLength(1);
    expect(textOf(storedScript(documents), 'c2', 'l3')).toBe('l3 by the agent');
  });

  it('treats an item moved after the agent changed it as a conflict', async () => {
    const { documents, store } = await typedWhileSaving({ op: 'move-line', lineId: 'l3', to: 0 });

    expect((await store.save()).status).toBe('conflict');
    expect(documents.updates.filter((update) => update.accepted)).toHaveLength(1);
  });

  it('still saves an edit of an item nobody else touched', async () => {
    const { documents, store } = await typedWhileSaving({ op: 'edit-line', lineId: 'l2', patch: { text: 'l2 by the panel' } });

    expect(await store.save()).toMatchObject({ status: 'saved' });

    const stored = storedScript(documents);
    expect(textOf(stored, 'c1', 'l1')).toBe('l1 by the panel');
    expect(textOf(stored, 'c1', 'l2')).toBe('l2 by the panel');
    expect(textOf(stored, 'c2', 'l3')).toBe('l3 by the agent');
  });
});

/** Stands in for the schema's own `maxItems`: the shape both writers passed on their own. */
const atMostThreeCards: ScriptSchemaCheck = (content) =>
  (content as Script).cards.length > 3 ? [{ path: 'cards', message: 'must have at most 3 items' }] : [];

describe('two valid scripts that are not valid together', () => {
  const addCard = (id: string): ScriptEdit => ({ op: 'insert-card', at: 2, card: card(id, [`${id}-l`]) });

  it('issues no write for a retry the schema would refuse, and keeps both versions', async () => {
    const { documents, record } = await openStudioTour();

    expect(await saveScript(documents, record, [addCard('c3')], atMostThreeCards)).toMatchObject({ status: 'saved' });
    const second = await saveScript(documents, record, [addCard('c4')], atMostThreeCards);

    expect(second.status).toBe('conflict');
    if (second.status !== 'conflict') throw new Error('expected a conflict');
    expect(second.problems[0]).toMatch(/cannot be saved together.*at most 3/);
    expect(second.mine.script.cards.map((item) => item.id)).toEqual(['c1', 'c2', 'c4']);
    expect(second.theirs.script.cards.map((item) => item.id)).toEqual(['c1', 'c2', 'c3']);
    expect(documents.updates.filter((update) => update.accepted)).toHaveLength(1);
    expect(storedScript(documents).cards.map((item) => item.id)).toEqual(['c1', 'c2', 'c3']);
  });

  it('refuses "keep mine" for it too, rather than storing four cards', async () => {
    const { documents, record } = await openStudioTour();
    const store = openScriptStore(documents, record, atMostThreeCards);
    store.apply(addCard('c4'));
    await saveScript(documents, record, [addCard('c3')], atMostThreeCards);
    const shown = await store.save();
    if (shown.status !== 'conflict') throw new Error('expected a conflict');

    expect((await store.keepMine(shown)).status).toBe('conflict');

    expect(documents.updates.filter((update) => update.accepted)).toHaveLength(1);
    expect(storedScript(documents).cards).toHaveLength(3);
    expect(store.hasDraft()).toBe(true);
  });
});

describe('creating a script once', () => {
  const content = (): Script => ({ ...studioTour(), title: 'Made once' });

  it('stores the whole script in one write, not an empty one filled in after', async () => {
    const documents = fakeDocuments();

    const made = await createScript(documents, SUBJECT, noSchemaRules, { documentId: 'document:new', content: content() });

    expect(made).toMatchObject({ status: 'loaded', record: { version: 1 } });
    expect(storedScript(documents, 'document:new')).toEqual(content());
    expect(documents.updates).toEqual([]);
  });

  it('recognises its own create when the answer was lost, and makes no second script', async () => {
    const documents = fakeDocuments();
    documents.seed('document:new', SCRIPT_KIND, content());

    const retried = await createScript(documents, SUBJECT, noSchemaRules, { documentId: 'document:new', content: content() });

    expect(retried).toMatchObject({ status: 'loaded', record: { documentId: 'document:new', version: 1 } });
    expect((await documents.list(SCRIPT_KIND, {})).items).toHaveLength(1);
  });

  it('brings its own earlier create up to date when the retry carries other words', async () => {
    const documents = fakeDocuments();
    documents.seed('document:new', SCRIPT_KIND, content());
    const changed = { ...content(), title: 'Changed before retrying' };

    const retried = await createScript(documents, SUBJECT, noSchemaRules, {
      documentId: 'document:new',
      content: changed,
      earlier: content(),
    });

    expect(retried).toMatchObject({ status: 'loaded', record: { version: 2 } });
    expect(storedScript(documents, 'document:new')).toEqual(changed);
    expect((await documents.list(SCRIPT_KIND, {})).items).toHaveLength(1);
  });

  it('never takes over a script that is somebody else’s', async () => {
    const documents = fakeDocuments();
    documents.seed('document:new', SCRIPT_KIND, { ...content(), title: 'Not ours' });

    const refused = await createScript(documents, SUBJECT, noSchemaRules, {
      documentId: 'document:new',
      content: content(),
      earlier: content(),
    });

    expect(refused).toMatchObject({ status: 'refused' });
    expect(storedScript(documents, 'document:new').title).toBe('Not ours');
  });
});

describe('the schema check this pack is given', () => {
  it('sees the document content, not the stored envelope', async () => {
    const { documents } = await openStudioTour();
    const seen: unknown[] = [];
    const checker: ScriptSchemaCheck = (content) => {
      seen.push(content);
      return [];
    };

    expect(await getScript(documents, SCRIPT_ID, checker)).toMatchObject({ status: 'loaded' });
    expect(seen).toEqual([studioTour()]);
    expect(seen[0]).not.toHaveProperty('document_id');
  });
});
