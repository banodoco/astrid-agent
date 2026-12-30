/**
 * Pasting text: cards of several lines, the prototype's writing rules, what is
 * left out, and the schema's limits.
 *
 * `parseScriptText` is pure, so these tests hold it to what a person gets: a
 * staged script becomes cards whose lines are the rows they pasted; blank lines,
 * Windows line endings, a byte order mark, runs of blank lines and Unicode are
 * all read the same way; text no rule claims stays as spoken words; and anything
 * left out is listed with its words. Above one of the schema's limits the paste
 * is refused with the limit named and nothing is returned or shortened.
 *
 * `pasteIntoScript` proves the save path: a paste goes in through the pack's own
 * `insert-card`, so it never replaces a card that is already there, it mints new
 * ids every time, and it cannot take a script past the schema's card limit.
 */
import { describe, expect, it } from 'vitest';
import {
  MAX_ESTIMATE_SECONDS,
  MIN_ESTIMATE_SECONDS,
  PASTE_LIMITS,
  parseScriptText,
  pasteEdits,
  pasteIntoScript,
  readingSeconds,
  type PasteNote,
  type PasteOptions,
} from '../../../astrid/packs/recorder/ui/recorder/paste';
import {
  SCRIPT_KIND,
  applyEdit,
  emptyScript,
  scriptProblems,
  type Script,
  type ScriptCard,
  type ScriptEdit,
  type ScriptRef,
} from '../../../astrid/packs/recorder/ui/recorder/script';
import { getScript, openScriptStore } from '../../../astrid/packs/recorder/ui/recorder/records';
import { fakeDocuments } from './documentsFake';

const SUBJECT: ScriptRef = { kind: 'project', id: 'project-1' };
const SCRIPT_ID = 'document:script-1';
/** K-4's compiled schema check is not what is under test here. */
const noSchemaRules = () => [];

/** Two cards, each with several lines, points, a visual and a direction. */
const STAGED = [
  '# Field notes',
  '',
  '## The greenhouse',
  'The door sticks in winter.',
  'I stop counting at thirty pots.',
  '',
  '- Sanitiser by the door',
  '- Count the pots out loud',
  '> Wide shot of the doorway',
  '> Delivery — Walk in from the left.',
  '',
  '## The potting bench',
  'Every seedling starts here.',
  '- One tray at a time',
].join('\n');

/** The same words with no headings at all, so blank lines do the splitting. */
const BLANK_LINES = ['First thing said.', 'And the second.', '', 'Second stage.'].join('\n');

function parsed(text: string, options: PasteOptions = {}) {
  const result = parseScriptText(text, options);
  if (result.status === 'refused') throw new Error(`refused: ${result.problems.join('; ')}`);
  return result;
}

function refusal(text: string, options: PasteOptions = {}) {
  const result = parseScriptText(text, options);
  if (result.status !== 'refused') throw new Error('the paste should have been refused');
  return result;
}

/** The script these edits make, through the pack's own edit, as a caller would. */
function applied(script: Script, edits: readonly ScriptEdit[]): Script {
  return edits.reduce((current, edit) => applyEdit(current, edit), script);
}

/** Every card's words and labels without its ids, for comparing two pastes. */
function wordsOf(cards: readonly ScriptCard[]) {
  return cards.map((card) => ({
    label: card.label,
    title: card.title,
    lines: card.lines.map((line) => ({ label: line.label, text: line.text })),
    points: card.points.map((point) => ({ text: point.text, emphasis: point.emphasis })),
    direction: card.direction,
    target_seconds: card.target_seconds,
    visual: card.visual,
  }));
}

function cardNamed(id: string, label: string, title: string, lines: readonly string[]): ScriptCard {
  return {
    id,
    label,
    title,
    lines: lines.map((text, index) => ({ id: `${id}-${index}`, label: `${label}a`, text })),
    points: [],
    direction: null,
    target_seconds: null,
    visual: null,
  };
}

describe('a staged script', () => {
  it('becomes cards of several lines, with their points, visual and direction', () => {
    const pasted = parsed(STAGED);

    expect(pasted.title).toBe('Field notes');
    expect(pasted.notes).toEqual([]);
    expect(wordsOf(pasted.cards)).toEqual([
      {
        label: '1',
        title: 'The greenhouse',
        lines: [
          { label: '1a', text: 'The door sticks in winter.' },
          { label: '1b', text: 'I stop counting at thirty pots.' },
        ],
        points: [
          { text: 'Sanitiser by the door', emphasis: null },
          { text: 'Count the pots out loud', emphasis: null },
        ],
        direction: 'Walk in from the left.',
        target_seconds: 4,
        visual: { note: 'Wide shot of the doorway', media: null, from: null, to: null },
      },
      {
        label: '2',
        title: 'The potting bench',
        lines: [{ label: '2a', text: 'Every seedling starts here.' }],
        points: [{ text: 'One tray at a time', emphasis: null }],
        direction: null,
        target_seconds: 3,
        visual: null,
      },
    ]);
  });

  it('reads blank lines as stages when there are no ## headings', () => {
    const pasted = parsed(BLANK_LINES);

    expect(pasted.title).toBe('');
    expect(wordsOf(pasted.cards)).toEqual([
      {
        label: '1',
        title: '',
        lines: [
          { label: '1a', text: 'First thing said.' },
          { label: '1b', text: 'And the second.' },
        ],
        points: [],
        direction: null,
        target_seconds: 3,
        visual: null,
      },
      {
        label: '2',
        title: '',
        lines: [{ label: '2a', text: 'Second stage.' }],
        points: [],
        direction: null,
        target_seconds: 3,
        visual: null,
      },
    ]);
  });

  it('keeps a marker it cannot read as words', () => {
    const pasted = parsed('## One\nSay this.\n##Two\n- \n>\n');

    expect(pasted.cards[0]!.lines.map((line) => line.text)).toEqual(['Say this.', '##Two']);
    expect(pasted.cards[0]!.points).toEqual([]);
    expect(pasted.cards[0]!.visual).toBeNull();
  });

  it('keeps a second heading in a card as a line', () => {
    const pasted = parsed('## One\n### Deeper\nSay this.');

    expect(pasted.cards[0]!.title).toBe('One');
    expect(pasted.cards[0]!.lines.map((line) => line.text)).toEqual(['Deeper', 'Say this.']);
  });
});

describe('the writing a person already uses', () => {
  it('reads Windows line endings, a byte order mark and runs of blank lines as the same text', () => {
    const unix = parsed(STAGED);
    expect(wordsOf(parsed(STAGED.replace(/\n/g, '\r\n')).cards)).toEqual(wordsOf(unix.cards));
    expect(wordsOf(parsed(`\uFEFF${STAGED}`).cards)).toEqual(wordsOf(unix.cards));
    expect(wordsOf(parsed(BLANK_LINES.replace('\n\n', '\n\n\n\n')).cards)).toEqual(
      wordsOf(parsed(BLANK_LINES).cards),
    );
  });

  it('keeps Unicode words and tidies only the spaces around them', () => {
    const pasted = parsed('## Café “Mons”\nTouché — the crème brûlée\u00a0\u00a0is ready. 🙂\n');

    expect(pasted.cards[0]!.title).toBe('Café “Mons”');
    expect(pasted.cards[0]!.lines[0]!.text).toBe('Touché — the crème brûlée is ready. 🙂');
  });

  it('uses a document title once, and reports it when a title was already given', () => {
    const named = parsed('# My script\n\n## One\nSay this.');
    expect(named.title).toBe('My script');
    expect(named.cards[0]!.title).toBe('One');

    const given = parsed('# My script\n\n## One\nSay this.', { title: 'Kept' });
    expect(given.title).toBe('Kept');
    expect(given.notes).toEqual<PasteNote[]>([
      {
        line: 1,
        kind: 'title-not-used',
        text: 'My script',
        reason: expect.any(String),
      },
    ]);

    const stagedTitle = parsed('# One\nSay this.');
    expect(stagedTitle.title).toBe('');
    expect(stagedTitle.cards[0]!.title).toBe('One');
    expect(stagedTitle.notes).toEqual([]);

    const later = parsed('Intro words.\n\n# A later heading\n## One\nSay this.');
    expect(later.title).toBe('');
    expect(later.cards.map((card) => card.title)).toEqual(['A later heading', 'One']);
  });

  it('leaves a rule out, and says so', () => {
    const pasted = parsed('## One\nSay this.\n---\nAnd this.\n##\nLast thing.');

    expect(pasted.cards[0]!.lines.map((line) => line.text)).toEqual([
      'Say this.',
      'And this.',
      'Last thing.',
    ]);
    expect(pasted.notes).toEqual<PasteNote[]>([
      { line: 3, kind: 'rule-dropped', text: '---', reason: expect.any(String) },
      { line: 5, kind: 'rule-dropped', text: '##', reason: expect.any(String) },
    ]);
  });

  it('takes a number off a heading only when it is numbering the script', () => {
    const named = (text: string, options: PasteOptions = {}) =>
      parsed(text, options).cards.map((card) => [card.label, card.title]);

    // Punctuation after the number is somebody numbering their cards — at the front
    // of the script and later in it. Without it the heading would be read twice:
    // `4b 4b The vice`.
    expect(named(['# Field notes', '', '## 4b. The vice', 'It holds the bench.', '', '## 5: Opening', 'Say this.'].join('\n'))).toEqual([
      ['4b', 'The vice'],
      ['5', 'Opening'],
    ]);
    expect(parsed('## 4b. The vice\n\nSay this.').cards[0]!.lines[0]!.label).toBe('4ba');
    expect(named('## 5 - Opening\n\nSay this.', { firstCard: 9 })).toEqual([['5', 'Opening']]);

    // A bare number is numbering only when it is the place the card is going to take,
    // or that place with a letter after it.
    expect(named('## 1 Opening\n\nSay this.')).toEqual([['1', 'Opening']]);
    expect(named('## 2b Opening\n\nSay this.', { firstCard: 2 })).toEqual([['2b', 'Opening']]);
    expect(named('## 2 Opening\n\nSay this.')).toEqual([['1', '2 Opening']]);
    expect(named('## 4b Opening\n\nSay this.')).toEqual([['1', '4b Opening']]);
    expect(named('## 4) Bar\n\nSay this.')).toEqual([['4', 'Bar']]);

    // A number that opens a sentence is a word, not a label: these keep their words
    // as the first card and as a later one.
    expect(named('## 15 seconds just to queue\n\nA line.')).toEqual([['1', '15 seconds just to queue']]);
    expect(
      named(['## 3 reasons packs break', 'A line.', '', '## 15 seconds just to queue', 'Another line.'].join('\n')),
    ).toEqual([
      ['1', '3 reasons packs break'],
      ['2', '15 seconds just to queue'],
    ]);

    // Nothing is lost to make a label: a number with no words after it keeps its
    // heading, and so does one this paste has already used.
    expect(named('## 7\n\nA line.')).toEqual([['1', '7']]);
    expect(named(['## 3a. The bench', 'A line.', '', '## 3a. Again', 'Another line.'].join('\n'))).toEqual([
      ['3a', 'The bench'],
      ['2', '3a. Again'],
    ]);

    // A label the script being pasted into already has is not taken again: the
    // heading keeps its words, and the pasted card is numbered after the script.
    const existing: Script = {
      ...emptyScript(SUBJECT, { title: 'Field notes' }),
      cards: [cardNamed('card:1', '1', 'The bench', ['A line.'])],
    };
    const into = pasteIntoScript(existing, '## 1. Opening\n\nSay this first.');
    if (into.status === 'refused') throw new Error(into.problems.join('; '));
    const next = applied(existing, into.edits);
    expect(next.cards.map((card) => [card.label, card.title])).toEqual([
      ['1', 'The bench'],
      ['2', '1. Opening'],
    ]);
    expect(scriptProblems(next)).toEqual([]);
  });

  it('says when a card has nothing under its title', () => {
    const pasted = parsed('## One\n## Two\nSay this.');

    expect(pasted.cards.map((card) => card.title)).toEqual(['One', 'Two']);
    expect(pasted.notes).toEqual<PasteNote[]>([
      { line: 1, kind: 'no-words', text: '', reason: expect.stringContaining('card 1') },
    ]);
  });

  it('estimates a card\u2019s reading time, within the pack\u2019s own bounds', () => {
    expect(readingSeconds('')).toBe(MIN_ESTIMATE_SECONDS);
    expect(readingSeconds('one two three four five')).toBe(MIN_ESTIMATE_SECONDS);
    expect(readingSeconds(Array.from({ length: 15 }, () => 'word').join(' '))).toBe(6);
    expect(readingSeconds(Array.from({ length: 2000 }, () => 'word').join(' '))).toBe(
      MAX_ESTIMATE_SECONDS,
    );
    expect(parsed('Just four words here.').cards[0]!.target_seconds).toBe(3);
  });
});

describe('nothing is lost', () => {
  it('refuses an empty or wordless paste', () => {
    expect(refusal('').problems).toEqual(['there is nothing to paste: no words']);
    expect(refusal('   \n\n\t \n').problems).toHaveLength(1);
    expect(refusal('---').problems).toHaveLength(1);
  });

  it('refuses a paste above a limit, names the limit, and shortens nothing', () => {
    const rows = (count: number, row: (index: number) => string): string =>
      Array.from({ length: count }, (_, index) => row(index)).join('\n');
    const long = (length: number): string => 'w'.repeat(length);

    const tooManyCards = refusal(
      Array.from({ length: PASTE_LIMITS.cards + 1 }, (_, index) => `Line ${index}.`).join('\n\n'),
    );
    expect(tooManyCards.problems).toEqual([
      `the text makes ${PASTE_LIMITS.cards + 1} cards; a script holds at most ${PASTE_LIMITS.cards}`,
    ]);
    expect('cards' in tooManyCards).toBe(false);

    const cases: ReadonlyArray<readonly [string, string]> = [
      [
        `a line holds at most ${PASTE_LIMITS.lineChars}`,
        long(PASTE_LIMITS.lineChars + 1),
      ],
      [
        `a card holds at most ${PASTE_LIMITS.linesPerCard} lines`,
        rows(PASTE_LIMITS.linesPerCard + 1, (index) => `Line ${index}.`),
      ],
      [
        `a card holds at most ${PASTE_LIMITS.pointsPerCard} points`,
        rows(PASTE_LIMITS.pointsPerCard + 1, (index) => `- Point ${index}`),
      ],
      [`a point holds at most ${PASTE_LIMITS.pointChars}`, `- ${long(PASTE_LIMITS.pointChars + 1)}`],
      [
        `a direction holds at most ${PASTE_LIMITS.directionChars}`,
        `> Delivery — ${long(PASTE_LIMITS.directionChars + 1)}`,
      ],
      [
        `a note holds at most ${PASTE_LIMITS.visualNoteChars}`,
        `> ${long(PASTE_LIMITS.visualNoteChars + 1)}`,
      ],
      [
        `a card title holds at most ${PASTE_LIMITS.cardTitleChars}`,
        `## ${long(PASTE_LIMITS.cardTitleChars + 1)}\nSay this.`,
      ],
      [
        `a title holds at most ${PASTE_LIMITS.titleChars}`,
        `# ${long(PASTE_LIMITS.titleChars + 1)}\n\n## One\nSay this.`,
      ],
    ];

    for (const [limit, text] of cases) {
      expect(refusal(text).problems.join('; '), limit).toContain(limit);
    }

    expect(refusal(STAGED, { firstCard: 0 }).problems).toEqual([
      'firstCard must be a whole number of 1 or more',
    ]);
  });

  it('gives every card, line and point a new id, and never replaces a card', () => {
    const first = parsed(STAGED);
    const second = parsed(STAGED);
    const ids = first.cards.flatMap((card) => [
      card.id,
      ...card.lines.map((line) => line.id),
      ...card.points.map((point) => point.id),
    ]);

    expect(new Set(ids).size).toBe(ids.length);
    expect(second.cards.map((card) => card.id)).not.toEqual(first.cards.map((card) => card.id));

    const before = emptyScript(SUBJECT, { title: 'Field notes' });
    const once = pasteIntoScript(before, STAGED);
    if (once.status === 'refused') throw new Error(once.problems.join('; '));
    const pastedOnce = applied(before, once.edits);
    expect(scriptProblems(pastedOnce)).toEqual([]);

    const twice = pasteIntoScript(pastedOnce, STAGED);
    if (twice.status === 'refused') throw new Error(twice.problems.join('; '));
    const pastedTwice = applied(pastedOnce, twice.edits);
    expect(pastedTwice.cards.slice(0, 2)).toEqual(pastedOnce.cards);
    expect(pastedTwice.cards.map((card) => card.label)).toEqual(['1', '2', '3', '4']);
    expect(pastedTwice.cards[2]!.lines[0]!.label).toBe('3a');
    expect(scriptProblems(pastedTwice)).toEqual([]);
  });
});

describe('saving a paste', () => {
  it('adds the same cards through the pack\u2019s own insert', () => {
    const script = emptyScript(SUBJECT, { title: 'Field notes' });
    const cards = parsed(STAGED).cards;
    const folded = applied(script, pasteEdits(cards, 0));
    const pasted = pasteIntoScript(script, STAGED);

    if (pasted.status === 'refused') throw new Error(pasted.problems.join('; '));
    expect(wordsOf(folded.cards)).toEqual(wordsOf(applied(script, pasted.edits).cards));
    expect(folded.cards.map((card) => card.id)).toEqual(cards.map((card) => card.id));
  });

  it('takes the title a script does not have, and keeps the one it does', () => {
    const before = emptyScript(SUBJECT);
    const untitled = pasteIntoScript(before, STAGED);
    if (untitled.status === 'refused') throw new Error(untitled.problems.join('; '));

    expect(untitled.edits[untitled.edits.length - 1]).toEqual({
      op: 'edit-script',
      patch: { title: 'Field notes' },
    });
    expect(applied(before, untitled.edits).title).toBe('Field notes');

    const titled = pasteIntoScript(emptyScript(SUBJECT, { title: 'Kept' }), STAGED);
    if (titled.status === 'refused') throw new Error(titled.problems.join('; '));
    expect(titled.edits).toHaveLength(untitled.edits.length - 1);
    expect(titled.edits.every((edit) => edit.op !== 'edit-script')).toBe(true);
    expect(titled.notes.map((note) => note.kind)).toEqual(['title-not-used']);
  });

  it('saves a pasted title and its cards through the open script', async () => {
    const documents = fakeDocuments();
    documents.seed(SCRIPT_ID, SCRIPT_KIND, emptyScript(SUBJECT));
    const read = await getScript(documents, SCRIPT_ID, noSchemaRules);
    if (read.status !== 'loaded') throw new Error(read.problems.join('; '));
    const store = openScriptStore(documents, read.record, noSchemaRules);

    const pasted = pasteIntoScript(store.script(), STAGED);
    if (pasted.status === 'refused') throw new Error(pasted.problems.join('; '));
    for (const edit of pasted.edits) store.apply(edit);
    expect(store.hasDraft()).toBe(true);

    expect((await store.save()).status).toBe('saved');
    const stored = documents.stored(SCRIPT_ID)!.content as Script;
    expect(stored.title).toBe('Field notes');
    expect(stored.cards.map((card) => card.title)).toEqual(['The greenhouse', 'The potting bench']);
    expect(stored.cards[0]!.lines.map((line) => line.text)).toEqual([
      'The door sticks in winter.',
      'I stop counting at thirty pots.',
    ]);
    expect(stored.cards[0]!.points.map((point) => point.text)).toEqual([
      'Sanitiser by the door',
      'Count the pots out loud',
    ]);
  });

  it('inserts where it is asked to, and refuses to go past the card limit', () => {
    const script: Script = {
      ...emptyScript(SUBJECT, { title: 'A long script' }),
      cards: Array.from({ length: PASTE_LIMITS.cards }, (_, index) =>
        cardNamed(`c${index}`, String(index + 1), `Card ${index}`, [`Line ${index}.`]),
      ),
    };

    const full = pasteIntoScript(script, 'One more thing.');
    expect(full).toEqual({
      status: 'refused',
      problems: [
        `the script holds ${PASTE_LIMITS.cards} cards and this paste adds 1; a script holds at most ${PASTE_LIMITS.cards}`,
      ],
    });

    const room = { ...script, cards: script.cards.slice(0, PASTE_LIMITS.cards - 1) };
    const pasted = pasteIntoScript(room, 'One more thing.', { at: 0 });
    if (pasted.status === 'refused') throw new Error(pasted.problems.join('; '));
    const next = applied(room, pasted.edits);
    expect(next.cards.map((card) => card.label)[0]).toBe('1');
    expect(next.cards[1]!.id).toBe(room.cards[0]!.id);
    expect(scriptProblems(next)).toEqual([]);
  });
});
