/**
 * The Recorder's script model: its shape, its ids, and the rules the pack adds
 * to the schema.
 *
 * The schema itself (`schemas/script.v1.json`) is proved against real documents
 * by `test_script_schema.py`; these tests are about the model the panel edits —
 * which checks it enforces itself, and that an edit either lands whole or
 * changes nothing.
 */
import { describe, expect, it } from 'vitest';
import {
  MAX_TARGET_SECONDS,
  SCRIPT_MARKER,
  ScriptEditError,
  applyEdit,
  deleteCard,
  deleteLine,
  deletePickup,
  editCard,
  editLine,
  editPickup,
  editScript,
  emptyScript,
  insertCard,
  insertLine,
  insertPickup,
  locateItem,
  moveCard,
  moveLine,
  movePickup,
  newId,
  scriptProblems,
  setPickupStatus,
  type Script,
  type ScriptCard,
  type ScriptPickup,
  type ScriptRef,
} from '../../../astrid/packs/recorder/ui/recorder/script';

const SUBJECT: ScriptRef = { kind: 'project', id: 'project-1' };

function card(id: string, lineIds: readonly string[], overrides: Partial<ScriptCard> = {}): ScriptCard {
  return {
    id,
    label: id,
    title: `${id} title`,
    lines: lineIds.map((lineId) => ({ id: lineId, label: 'a', text: `${lineId} text` })),
    points: [],
    direction: null,
    target_seconds: null,
    visual: null,
    ...overrides,
  };
}

function pickup(id: string, lineId: string, overrides: Partial<ScriptPickup> = {}): ScriptPickup {
  return {
    id,
    line_id: lineId,
    title: `${id} title`,
    text_override: null,
    points: null,
    direction: null,
    target_seconds: null,
    status: 'open',
    ...overrides,
  };
}

/** A script with card `c1` (lines `l1`, `l2`) and card `c2` (line `l3`). */
function studioTour(): Script {
  return {
    ...emptyScript(SUBJECT, { title: 'Studio tour' }),
    cards: [card('c1', ['l1', 'l2']), card('c2', ['l3'])],
    pickups: [pickup('pickup-1', 'l2')],
  };
}

/** The problems an edit is refused with, or a failure saying it was allowed. */
function refusal(edit: () => unknown): readonly string[] {
  try {
    edit();
  } catch (error) {
    if (error instanceof ScriptEditError) return error.problems;
    throw error;
  }
  throw new Error('the pack allowed an edit it should have refused');
}

describe('the empty script', () => {
  it('is a valid script of this pack, with nothing in it', () => {
    const script = emptyScript(SUBJECT);
    expect(script).toEqual({
      schema: SCRIPT_MARKER,
      subject: SUBJECT,
      title: '',
      cards: [],
      pickups: [],
      archived_at: null,
    });
    expect(scriptProblems(script)).toEqual([]);
    expect(scriptProblems(emptyScript(SUBJECT, { title: 'Studio tour' }))).toEqual([]);
  });

  it('does not share its lists with another script', () => {
    const first = emptyScript(SUBJECT);
    const second = emptyScript(SUBJECT);
    expect(first.cards).not.toBe(second.cards);
    expect(first.pickups).not.toBe(second.pickups);
  });
});

describe('ids', () => {
  it('mints a new id for every item, in the shape the schema allows', () => {
    const ids = [newId('card'), newId('line'), newId('point'), newId('pickup'), newId('card')];
    expect(new Set(ids).size).toBe(ids.length);
    for (const id of ids) expect(id).toMatch(/^[A-Za-z0-9][A-Za-z0-9_-]{0,63}$/);
  });

  it('is not derived from a position, so inserting and moving leaves every other id alone', () => {
    const before = studioTour();
    const added: ScriptCard = card(newId('card'), ['l9']);
    const inserted = insertCard(before, added, 0);
    expect(inserted.cards.map((item) => item.id)).toEqual([added.id, 'c1', 'c2']);
    expect(inserted.cards[0]!.id).not.toBe(inserted.cards[1]!.id);

    const moved = moveCard(inserted, 'c2', 0);
    expect(moved.cards.map((item) => item.id)).toEqual(['c2', added.id, 'c1']);
    expect(locateItem(moved, 'c2')!.index).toBe(0);
  });
});

describe('editing', () => {
  it('edits a line, a card and a pickup without touching the script it was given', () => {
    const before = studioTour();
    const snapshot = structuredClone(before);

    const editedLine = editLine(before, 'l1', { text: 'This is the room I work in.' });
    const editedCard = editCard(editedLine, 'c2', {
      title: 'The desk',
      visual: { note: 'Wide', media: null, from: null, to: null },
    });
    const editedPickup = editPickup(editedCard, 'pickup-1', {
      points: [{ id: 'p1', text: 'Land here', emphasis: null }],
    });

    expect(editedPickup.cards[0]!.lines[0]!.text).toBe('This is the room I work in.');
    expect(editedPickup.cards[1]!.title).toBe('The desk');
    expect(editedPickup.cards[1]!.visual!.note).toBe('Wide');
    expect(editedPickup.pickups[0]!.points).toEqual([{ id: 'p1', text: 'Land here', emphasis: null }]);
    expect(before).toEqual(snapshot);
    expect(scriptProblems(editedPickup)).toEqual([]);
  });

  it('leaves the fields a patch does not mention alone', () => {
    const withDirection = editCard(studioTour(), 'c1', { direction: 'Pause here' });
    const withTitle = editCard(withDirection, 'c1', { title: 'The door' });
    expect(withTitle.cards[0]!.direction).toBe('Pause here');
    expect(withTitle.cards[0]!.title).toBe('The door');
  });

  it('renames the script itself, and leaves the cards and pickups alone', () => {
    const before = studioTour();
    const renamed = editScript(before, { title: 'Field notes' });

    expect(renamed.title).toBe('Field notes');
    expect(renamed.cards).toEqual(before.cards);
    expect(renamed.pickups).toEqual(before.pickups);
    expect(before.title).toBe('Studio tour');
    expect(applyEdit(before, { op: 'edit-script', patch: {} }).title).toBe('Studio tour');
    expect(applyEdit(before, { op: 'edit-script', patch: { title: undefined } }).title).toBe('Studio tour');
    expect(scriptProblems(renamed)).toEqual([]);
  });

  it('inserts, moves and deletes cards, lines and pickups in their own lists', () => {
    const insertedLine = insertLine(studioTour(), 'c1', { id: 'l4', label: 'c', text: 'and this' }, 1);
    expect(insertedLine.cards[0]!.lines.map((line) => line.id)).toEqual(['l1', 'l4', 'l2']);

    const insertedPickup = insertPickup(insertedLine, pickup('pickup-2', 'l1'), 0);
    expect(insertedPickup.pickups.map((item) => item.id)).toEqual(['pickup-2', 'pickup-1']);

    const movedLine = moveLine(insertedPickup, 'l4', 0);
    expect(movedLine.cards[0]!.lines.map((line) => line.id)).toEqual(['l4', 'l1', 'l2']);

    const movedPickup = movePickup(movedLine, 'pickup-2', 1);
    expect(movedPickup.pickups.map((item) => item.id)).toEqual(['pickup-1', 'pickup-2']);

    const withoutPickup = deletePickup(movedPickup, 'pickup-1');
    expect(withoutPickup.pickups.map((item) => item.id)).toEqual(['pickup-2']);

    const withoutLine = deleteLine(withoutPickup, 'l4');
    expect(withoutLine.cards[0]!.lines.map((line) => line.id)).toEqual(['l1', 'l2']);

    const withoutCard = deleteCard(withoutLine, 'c2');
    expect(withoutCard.cards.map((item) => item.id)).toEqual(['c1']);
    expect(scriptProblems(withoutCard)).toEqual([]);
  });

  it('sets a pickup open, recorded and dismissed, and never closes one by itself', () => {
    const recorded = setPickupStatus(studioTour(), 'pickup-1', 'recorded');
    expect(recorded.pickups[0]!.status).toBe('recorded');
    expect(setPickupStatus(recorded, 'pickup-1', 'open').pickups[0]!.status).toBe('open');
    expect(setPickupStatus(recorded, 'pickup-1', 'dismissed').pickups[0]!.status).toBe('dismissed');
  });

  it('applies an edit given as a value, as the conflict rule replays them', () => {
    const next = applyEdit(studioTour(), { op: 'edit-line', lineId: 'l2', patch: { text: 'One slider.' } });
    expect(next.cards[0]!.lines[1]!.text).toBe('One slider.');
  });
});

describe('what the pack refuses', () => {
  it('refuses an id that is already used in the script', () => {
    expect(refusal(() => insertCard(studioTour(), card('c1', ['l9']), 0))).toEqual([
      'Card c1 is already in the script, so this one cannot be added',
    ]);
  });

  it('refuses a pickup whose line is not in the script', () => {
    expect(refusal(() => insertPickup(studioTour(), pickup('pickup-2', 'l9'), 0))).toEqual([
      'Pickup “pickup-2 title” reads a line that is not in the script',
    ]);
  });

  it('refuses to delete a line a pickup still replaces, and names the pickup', () => {
    expect(refusal(() => deleteLine(studioTour(), 'l2'))).toEqual([
      'Pickup “pickup-1 title” replaces Line a; take it out or dismiss it first',
    ]);
    expect(refusal(() => deleteCard(studioTour(), 'c1'))).toEqual([
      'Pickup “pickup-1 title” replaces a line of Card c1; take it out or dismiss it first',
    ]);
  });

  it('refuses a visual range that does not start before it ends, or is half given', () => {
    const still = { kind: 'media' as const, id: 'sha256:abc' };
    expect(
      refusal(() => editCard(studioTour(), 'c1', { visual: { note: 'Wide', media: still, from: 15, to: 12 } })),
    ).toEqual(['The media on Card c1 starts at 15 and ends at 12, so it shows nothing']);
    expect(
      refusal(() => editCard(studioTour(), 'c1', { visual: { note: 'Wide', media: still, from: 1, to: null } })),
    ).toEqual(['The media on Card c1 must give a file, a start and an end together, or none of them']);
    expect(
      editCard(studioTour(), 'c1', { visual: { note: 'Wide', media: still, from: 12.4, to: 15 } }).cards[0]!.visual!.to,
    ).toBe(15);
  });

  it('refuses seconds outside the range the schema cannot state', () => {
    expect(refusal(() => editCard(studioTour(), 'c1', { target_seconds: -1 }))).toEqual([
      `The target on Card c1 is -1 seconds, outside the 0 to ${MAX_TARGET_SECONDS} a card allows`,
    ]);
    expect(refusal(() => editPickup(studioTour(), 'pickup-1', { target_seconds: 40000 }))).toEqual([
      `The target on Pickup “pickup-1 title” is 40000 seconds, outside the 0 to ${MAX_TARGET_SECONDS} a card allows`,
    ]);
    expect(editCard(studioTour(), 'c1', { target_seconds: 8 }).cards[0]!.target_seconds).toBe(8);
  });

  it('refuses an item that is not there, or an index outside the list', () => {
    expect(refusal(() => editLine(studioTour(), 'l9', { text: 'x' }))).toEqual(['That line is no longer in the script']);
    expect(refusal(() => moveCard(studioTour(), 'c1', 7))).toEqual(['There is nothing at position 8 for a card']);
    expect(refusal(() => insertLine(studioTour(), 'c1', { id: 'l9', label: 'c', text: 'x' }, 5))).toEqual([
      'There is nothing at position 6 for a line',
    ]);
  });
});

describe('the pack checks a stored document too', () => {
  it('finds an id used twice, a reversed range and a pickup with no line', () => {
    const broken: Script = {
      ...studioTour(),
      cards: [
        card('c1', ['l1']),
        card('c1', ['l2'], {
          visual: { note: 'Wide', media: { kind: 'media', id: 'sha256:abc' }, from: 15, to: 12 },
        }),
      ],
      pickups: [pickup('pickup-1', 'l9')],
    };
    expect(scriptProblems(broken)).toEqual([
      'Card c1 is recorded as the same item as Card c1, so the script cannot be read safely',
      'The media on Card c1 starts at 15 and ends at 12, so it shows nothing',
      'Pickup “pickup-1 title” reads a line that is not in the script',
    ]);
  });
});
