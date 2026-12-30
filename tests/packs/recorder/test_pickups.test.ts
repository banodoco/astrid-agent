/**
 * Pickups: making one from a card or a line, what to read for it, the order they
 * are read in, and marking them done.
 *
 * The promises these tests hold the module to: a pickup's replacement words,
 * points, direction and seconds are its own and never touch the line it replaces;
 * `null` means "as the card says", resolved at read time, so editing the card
 * afterwards is what a pickup without an override reads; a pickup whose line is
 * gone is reported plainly instead of showing nothing; the open pickups come in
 * the order the script is read; and an id never changes when the words around it
 * do.
 */
import { describe, expect, it } from 'vitest';
import {
  dismissPickup,
  markPickupRecorded,
  openPickups,
  pickupFromCard,
  pickupFromLine,
  pickupsInScriptOrder,
  readPickup,
  reopenPickup,
  type PickupRead,
  type PickupReady,
} from '../../../astrid/packs/recorder/ui/recorder/pickups';
import {
  MAX_TARGET_SECONDS,
  ScriptEditError,
  deleteCard,
  deleteLine,
  editCard,
  editLine,
  emptyScript,
  insertPickup,
  scriptProblems,
  type Script,
  type ScriptCard,
  type ScriptRef,
} from '../../../astrid/packs/recorder/ui/recorder/script';

const SUBJECT: ScriptRef = { kind: 'project', id: 'project-1' };

function card(
  id: string,
  lines: ReadonlyArray<readonly [string, string]>,
  overrides: Partial<ScriptCard> = {},
): ScriptCard {
  return {
    id,
    label: id,
    title: `${id} title`,
    lines: lines.map(([lineId, text]) => ({ id: lineId, label: `${id}a`, text })),
    points: [],
    direction: null,
    target_seconds: null,
    visual: null,
    ...overrides,
  };
}

/** Card `c1` (lines `l1`, `l2`) and card `c2` (line `l3`, with a point and a direction). */
function greenhouse(): Script {
  return {
    ...emptyScript(SUBJECT, { title: 'Field notes' }),
    cards: [
      card('c1', [
        ['l1', 'The door sticks in winter.'],
        ['l2', 'I stop counting at thirty pots.'],
      ]),
      card('c2', [['l3', 'Every seedling starts here.']], {
        points: [{ id: 'p1', text: 'One tray at a time.', emphasis: 'One tray' }],
        direction: 'Pause after the first line.',
        target_seconds: 8,
      }),
    ],
    pickups: [],
  };
}

/** A pickup that can be read, or a failure saying its line is not in the script. */
function ready(read: PickupRead | undefined): PickupReady {
  if (!read || !read.ready) throw new Error('this pickup has no line to read');
  return read;
}

describe('making a pickup', () => {
  it('uses the card\u2019s title, starts open, and changes nothing in the script', () => {
    const script = greenhouse();
    const pickup = pickupFromLine(script, 'l3', {
      text_override: 'Every seedling begins here.',
      direction: 'Slower.',
      target_seconds: 4,
    });

    expect(pickup).toEqual({
      id: expect.stringMatching(/^pickup-/),
      line_id: 'l3',
      title: 'c2 title',
      text_override: 'Every seedling begins here.',
      points: null,
      direction: 'Slower.',
      target_seconds: 4,
      status: 'open',
    });
    expect(pickup.id).not.toBe(pickupFromLine(script, 'l3').id);

    const withPickup = insertPickup(script, pickup, script.pickups.length);
    expect(withPickup.cards).toEqual(script.cards);
    expect(script.cards[1]!.lines[0]!.text).toBe('Every seedling starts here.');
    expect(scriptProblems(withPickup)).toEqual([]);
    expect(ready(readPickup(withPickup, pickup.id)).line.text).toBe('Every seedling starts here.');
  });

  it('replaces a card\u2019s first line, and refuses a card or line that is not there', () => {
    const script = greenhouse();

    expect(pickupFromCard(script, 'c1')).toMatchObject({ line_id: 'l1', title: 'c1 title' });

    const lineless = { ...script, cards: [card('c9', [])] };
    expect(() => pickupFromCard(lineless, 'c9')).toThrow(ScriptEditError);
    expect(() => pickupFromCard(lineless, 'nope')).toThrow(ScriptEditError);
    expect(() => pickupFromLine(lineless, 'l1')).toThrow(ScriptEditError);
  });

  it('refuses a length the pack itself would refuse', () => {
    const script = greenhouse();

    expect(() => pickupFromLine(script, 'l1', { target_seconds: -1 })).toThrow(ScriptEditError);
    expect(() => pickupFromLine(script, 'l1', { target_seconds: MAX_TARGET_SECONDS + 1 })).toThrow(
      ScriptEditError,
    );
  });
});

describe('reading a pickup', () => {
  it('shows the line\u2019s own words, or the pickup\u2019s', () => {
    const script = greenhouse();
    const bare = pickupFromLine(script, 'l1');
    const over = pickupFromLine(script, 'l1', { text_override: 'The door sticks in the cold.' });
    const both = insertPickup(insertPickup(script, bare, 0), over, 1);

    const bareRead = ready(readPickup(both, bare.id));
    expect(bareRead.text).toBe('The door sticks in winter.');
    expect(bareRead.overridden).toBe(false);

    const overRead = ready(readPickup(both, over.id));
    expect(overRead.text).toBe('The door sticks in the cold.');
    expect(overRead.overridden).toBe(true);
    expect(overRead.line.text).toBe('The door sticks in winter.');
    expect(both.cards).toEqual(script.cards);
  });

  it('falls back to the card for the points, direction and seconds, and uses its own when it has them', () => {
    const script = greenhouse();
    const bare = pickupFromLine(script, 'l3');
    const own = pickupFromLine(script, 'l3', {
      points: ['Count the pots.'],
      direction: 'Quieter.',
      target_seconds: 4,
    });
    const none = pickupFromLine(script, 'l3', { points: [] });
    const unnamed = pickupFromLine(script, 'l3', { title: '' });
    const withPickups = [bare, own, none, unnamed].reduce(
      (current, pickup) => insertPickup(current, pickup, current.pickups.length),
      script,
    );

    const bareRead = ready(readPickup(withPickups, bare.id));
    expect(bareRead.title).toBe('c2 title');
    expect(bareRead.points).toEqual(script.cards[1]!.points);
    expect(bareRead.direction).toBe('Pause after the first line.');
    expect(bareRead.target_seconds).toBe(8);

    const ownRead = ready(readPickup(withPickups, own.id));
    expect(ownRead.points.map((point) => point.text)).toEqual(['Count the pots.']);
    expect(ownRead.points[0]!.emphasis).toBeNull();
    expect(ownRead.direction).toBe('Quieter.');
    expect(ownRead.target_seconds).toBe(4);

    expect(ready(readPickup(withPickups, none.id)).points).toEqual([]);
    expect(ready(readPickup(withPickups, unnamed.id)).title).toBe('c2 title');
    expect(readPickup(withPickups, 'pickup-nope')).toBeUndefined();
  });

  it('says plainly when the line it replaces is gone', () => {
    const script = greenhouse();
    const pickup = {
      ...pickupFromLine(script, 'l3', { text_override: 'Every seedling begins here.' }),
      line_id: 'l9',
    };
    const orphaned: Script = { ...script, pickups: [pickup] };

    const read = readPickup(orphaned, pickup.id);
    if (!read || read.ready) throw new Error('this pickup should have no line');
    expect(read.text).toBe('Every seedling begins here.');
    expect(read.status).toBe('open');
    expect(read.reason).toContain('l9');

    // The pack refuses the edit that would lose a line out from under a pickup.
    const withPickup = insertPickup(script, pickupFromLine(script, 'l3'), script.pickups.length);
    expect(() => deleteLine(withPickup, 'l3')).toThrow(ScriptEditError);
    expect(() => deleteCard(withPickup, 'c2')).toThrow(ScriptEditError);
  });
});

describe('listing and marking pickups', () => {
  it('lists them in the order the script is read, and a lost one last', () => {
    const script = greenhouse();
    const last = pickupFromLine(script, 'l3');
    const first = pickupFromLine(script, 'l1');
    const lost = { ...pickupFromLine(script, 'l2'), line_id: 'l9' };
    const done = pickupFromLine(script, 'l2');
    // `insertPickup` refuses a pickup whose line is not there, so a lost one is
    // put in by hand, as an agent writing the document directly would.
    const inserted = [last, first, done].reduce(
      (current, pickup) => insertPickup(current, pickup, current.pickups.length),
      script,
    );
    const dismissed = dismissPickup(inserted, done.id);
    const withStatuses: Script = { ...dismissed, pickups: [...dismissed.pickups, lost] };

    expect(pickupsInScriptOrder(withStatuses).map((pickup) => pickup.id)).toEqual([
      first.id,
      done.id,
      last.id,
      lost.id,
    ]);
    expect(openPickups(withStatuses).map((pickup) => pickup.id)).toEqual([
      first.id,
      last.id,
      lost.id,
    ]);
  });

  it('marks, reopens and dismisses on request, and an id survives edits to the words', () => {
    const script = greenhouse();
    const first = pickupFromLine(script, 'l1');
    const second = pickupFromLine(script, 'l3', { text_override: 'Every seedling begins here.' });
    const both = insertPickup(insertPickup(script, first, 0), second, 1);
    expect(openPickups(both)).toHaveLength(2);

    const recorded = markPickupRecorded(both, first.id);
    expect(readPickup(recorded, first.id)!.status).toBe('recorded');
    expect(openPickups(recorded).map((pickup) => pickup.id)).toEqual([second.id]);

    const reopened = reopenPickup(recorded, first.id);
    expect(openPickups(reopened).map((pickup) => pickup.id)).toEqual([first.id, second.id]);

    const dismissed = dismissPickup(reopened, second.id);
    expect(readPickup(dismissed, second.id)!.status).toBe('dismissed');
    expect(openPickups(dismissed).map((pickup) => pickup.id)).toEqual([first.id]);
    expect(both.pickups[1]!.status).toBe('open');

    const edited = editCard(editLine(dismissed, 'l3', { text: 'Every seedling starts right here.' }), 'c2', {
      title: 'The potting bench',
    });
    const read = ready(readPickup(edited, second.id));
    expect(read.line.text).toBe('Every seedling starts right here.');
    expect(read.pickup.line_id).toBe('l3');
    expect(read.text).toBe('Every seedling begins here.');
    expect(scriptProblems(edited)).toEqual([]);
    expect(both.cards).toEqual(script.cards);
  });
});
