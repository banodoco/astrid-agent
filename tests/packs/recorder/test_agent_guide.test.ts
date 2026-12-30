/**
 * The steps `docs/SKILL.md` gives an agent for removing a line or a card, run on the sample
 * script the pack ships, ending at the panel's own check of whether it can open the result.
 *
 * The guide says: list the pickups whose `line_id` names a line you would remove, whatever
 * their status; if there are none, leave it out; if there are some, change nothing until the
 * person answers, then make exactly the answer in the same write.
 */
import { describe, expect, it } from 'vitest';
import { scriptProblems, type Script } from '../../../astrid/packs/recorder/ui/recorder/script';
import sample from '../../../astrid/packs/recorder/samples/script-studio-tour.json';

const SAMPLE = sample as unknown as Script;

function fresh(): Script {
  return structuredClone(SAMPLE);
}

/** The guide's check: the pickups that point at any of these lines, with the facts it tells the person. */
function pickupsOn(script: Script, lineIds: readonly string[]) {
  return script.pickups
    .filter((pickup) => lineIds.includes(pickup.line_id))
    .map(({ id, status, title }) => ({ id, status, title }));
}

/** "Leave it out" as an agent writes it: filter the whole document, keep the rest in order. */
function withoutLines(script: Script, lineIds: readonly string[]): Script {
  return {
    ...script,
    cards: script.cards.map((card) => ({ ...card, lines: card.lines.filter((line) => !lineIds.includes(line.id)) })),
  };
}

describe('the sample is a script the panel opens', () => {
  it('has pickups on lines of more than one status', () => {
    expect(scriptProblems(fresh())).toEqual([]);
    expect(SAMPLE.pickups.map((pickup) => pickup.status).sort()).toEqual(['open', 'recorded']);
  });
});

describe('removing a line the guide’s way', () => {
  it('leaving out a line that a pickup reads, as the old guide said to, gives a script the panel refuses', () => {
    const naive = withoutLines(fresh(), ['l2']);

    expect(scriptProblems(naive)).toEqual(['Pickup “Quieter” reads a line that is not in the script']);
  });

  it('the check finds the pickup, whatever its status, before anything is removed', () => {
    expect(pickupsOn(fresh(), ['l2'])).toEqual([{ id: 'pickup-2', status: 'recorded', title: 'Quieter' }]);
    expect(pickupsOn(fresh(), ['l5'])).toEqual([{ id: 'pickup-1', status: 'open', title: 'Slower read' }]);
    expect(pickupsOn(fresh(), ['l1', 'l4'])).toEqual([]);
  });

  it('a line no pickup reads is left out and the script still opens', () => {
    const script = fresh();
    expect(pickupsOn(script, ['l4'])).toEqual([]);

    expect(scriptProblems(withoutLines(script, ['l4']))).toEqual([]);
  });

  it('a whole card is checked through every line it holds', () => {
    const script = fresh();
    const lines = script.cards.find((card) => card.id === 'c4')!.lines.map((line) => line.id);

    expect(pickupsOn(script, lines).map((pickup) => pickup.id)).toEqual(['pickup-1']);
    const naive = { ...script, cards: script.cards.filter((card) => card.id !== 'c4') };
    expect(scriptProblems(naive)).toEqual(['Pickup “Slower read” reads a line that is not in the script']);
  });

  it('once the person chooses, the choice goes in the same write and the script opens, history intact', () => {
    // "Retarget pickup-2 to l1": the pickup keeps its status and its words.
    const retargeted = withoutLines(fresh(), ['l2']);
    retargeted.pickups = retargeted.pickups.map((pickup) => (pickup.id === 'pickup-2' ? { ...pickup, line_id: 'l1' } : pickup));
    expect(scriptProblems(retargeted)).toEqual([]);
    expect(retargeted.pickups.find((pickup) => pickup.id === 'pickup-2')?.status).toBe('recorded');

    // "Delete pickup-2 with the line": only that pickup goes; the other keeps its record.
    const deleted = withoutLines(fresh(), ['l2']);
    deleted.pickups = deleted.pickups.filter((pickup) => pickup.id !== 'pickup-2');
    expect(scriptProblems(deleted)).toEqual([]);
    expect(deleted.pickups.map((pickup) => pickup.id)).toEqual(['pickup-1']);
  });

  it('dismissing a pickup does not free its line', () => {
    const dismissed = withoutLines(fresh(), ['l2']);
    dismissed.pickups = dismissed.pickups.map((pickup) => (pickup.id === 'pickup-2' ? { ...pickup, status: 'dismissed' } : pickup));

    expect(scriptProblems(dismissed)).toEqual(['Pickup “Quieter” reads a line that is not in the script']);
  });
});
