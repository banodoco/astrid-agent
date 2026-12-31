/**
 * Turning pasted text into cards and lines.
 *
 * The prototype recorder kept a writing format a person already knows, and this
 * module keeps it, as far as the plan's own records go:
 *
 * - `# Title` on the first line titles the document, but only when the text also
 *   uses `## ` headings; without them the line stays in the text;
 * - `## ` starts a card; with no `## ` headings, a blank line does;
 * - a card's heading numbers it when the numbering is unmistakable — `## 4b. The
 *   vice`, or a bare `## 4` where four is the place the card would take anyway —
 *   and then the number becomes the card's label instead of being read twice;
 * - a heading inside a card titles that card, and a second heading in the same
 *   card is kept as a line rather than dropped;
 * - `- `, `* ` or `• ` starts a speaking point;
 * - `> ` is the card's visual note; `> Delivery — ` is its direction, and several
 *   of each are joined rather than overwritten;
 * - one row is one line: several rows in a card become several lines, where the
 *   prototype joined them into one. The words themselves are only tidied, never
 *   rewritten;
 * - `target_seconds` is {@link readingSeconds} of the card's words.
 *
 * Left behind, with the reason:
 *
 * - the prototype's 1,600-character line and its ceiling of three points are its
 *   own UI limits; this pack's schema allows 2,000 characters and 50 points, and
 *   the schema's numbers are the ones {@link PASTE_LIMITS} names;
 * - no default direction, visual or emphasis is invented: `null` means "as the
 *   card says", and a pasted point has no emphasis because the text does not name
 *   one;
 * - the prototype's `draft` flag and its `A1`/`A19–A20` cue keys are not part of
 *   the plan's script: a card is labelled by its place here, and RP-4's own
 *   importer is where cue keys arrive.
 *
 * Text no rule claims stays as spoken words. Text that is left out is listed in
 * `notes` with the words, so nothing is lost silently. A paste above one of the
 * schema's limits is refused with the limit named, and nothing is ever shortened.
 *
 * Nothing here reads or writes a document: the result is cards with new ids, and
 * {@link pasteEdits} turns them into the pack's own `insert-card` edits, so a
 * paste is saved by `records.ts` exactly like any other change, and never
 * replaces a card that is already in the script.
 */

import { newId, type Script, type ScriptCard, type ScriptEdit } from './script';

/** The schema's own limits, so a paste that will not fit is refused by name. */
export const PASTE_LIMITS = {
  /** `title.maxLength` */
  titleChars: 200,
  /** `cards.maxItems` */
  cards: 200,
  /** `cards[].title.maxLength` */
  cardTitleChars: 200,
  /** `cards[].lines.maxItems` */
  linesPerCard: 200,
  /** `cards[].lines[].text.maxLength` */
  lineChars: 2000,
  /** `cards[].points.maxItems` */
  pointsPerCard: 50,
  /** `cards[].points[].text.maxLength` */
  pointChars: 500,
  /** `cards[].direction.maxLength` */
  directionChars: 1000,
  /** `cards[].visual.note.maxLength` */
  visualNoteChars: 2000,
} as const;

/** The shortest and longest reading estimate a card is given, in seconds. */
export const MIN_ESTIMATE_SECONDS = 3;
export const MAX_ESTIMATE_SECONDS = 600;

/** Words a second the estimate assumes, as the prototype did. */
const WORDS_PER_SECOND = 2.5;

/**
 * How long these words take to read aloud at a steady pace: a rehearsal aid, not
 * a measurement, kept between {@link MIN_ESTIMATE_SECONDS} and
 * {@link MAX_ESTIMATE_SECONDS}.
 */
export function readingSeconds(text: string): number {
  const words = text.split(/\s+/).filter((word) => word !== '').length;
  const seconds = Math.round(words / WORDS_PER_SECOND);
  return Math.min(MAX_ESTIMATE_SECONDS, Math.max(MIN_ESTIMATE_SECONDS, seconds));
}

/** What a paste did with text it could not put in the script. */
export type PasteNoteKind = 'title-not-used' | 'rule-dropped' | 'no-words';

/** One thing a person should know about a paste, with the words it concerns. */
export interface PasteNote {
  /** The line of the pasted text this is about, counting from 1. */
  readonly line: number;
  readonly kind: PasteNoteKind;
  /** The words left out, exactly as pasted; empty when nothing was left out. */
  readonly text: string;
  /** Why, in words for the person reading it. */
  readonly reason: string;
}

export interface PasteOptions {
  /** The title to use. A document `# heading` is then reported as a note instead. */
  readonly title?: string;
  /** The number the first card is labelled with; the next is one more. Default 1. */
  readonly firstCard?: number;
  /**
   * The labels the script being pasted into already uses. A heading whose number one
   * of them has taken is left whole, so a paste never lands on a label that is there,
   * and pasted cards are numbered from `firstCard` as usual.
   */
  readonly takenLabels?: readonly string[];
}

export type PasteResult =
  | {
      readonly status: 'parsed';
      /** The title the text names, or the one given. */
      readonly title: string;
      /** New cards, in the text's order, each with new ids. */
      readonly cards: readonly ScriptCard[];
      readonly notes: readonly PasteNote[];
    }
  | { readonly status: 'refused'; readonly problems: readonly string[] };

export type PasteIntoResult =
  | {
      readonly status: 'pasted';
      /**
       * The edits a paste makes, in order: one `insert-card` per new card, then
       * the `edit-script` that names the script, when it has no title yet. Apply
       * them through the open script (`store.apply`) or write them in one
       * `saveScript`, so a paste is stored like any other change.
       */
      readonly edits: readonly ScriptEdit[];
      readonly notes: readonly PasteNote[];
    }
  | { readonly status: 'refused'; readonly problems: readonly string[] };

/**
 * Read pasted text into cards, lines and points, each with a new id. Text the
 * rules do not claim stays as spoken words; what is left out is listed in
 * `notes`. Above one of the schema's limits the whole paste is refused, with the
 * limit named in `problems`.
 */
export function parseScriptText(text: string, options: PasteOptions = {}): PasteResult {
  const firstCard = options.firstCard ?? 1;
  if (!Number.isSafeInteger(firstCard) || firstCard < 1) {
    return { status: 'refused', problems: ['firstCard must be a whole number of 1 or more'] };
  }
  const draft = readDraft(text, options, firstCard);
  if (draft.cards.length === 0) {
    return { status: 'refused', problems: ['there is nothing to paste: no words'] };
  }
  const problems = limitProblems(draft);
  if (problems.length > 0) return { status: 'refused', problems };
  return {
    status: 'parsed',
    title: draft.title,
    cards: draft.cards.map(toCard),
    notes: draft.notes,
  };
}

/**
 * The edits that add `cards` in order at `at`, where `0` is before the first card
 * and `cards.length` is after the last. Handing these to `saveScript`, or folding
 * them with `applyEdit`, stores a paste exactly as any other change is stored.
 */
export function pasteEdits(cards: readonly ScriptCard[], at: number): readonly ScriptEdit[] {
  return cards.map((card, index): ScriptEdit => ({ op: 'insert-card', card, at: at + index }));
}

/**
 * Paste `text` into `script` at `at` (the end by default), as the edits that do
 * it: the new cards, and the title the text names when the script has none. The
 * caller applies them through the open script or writes them in one `saveScript`,
 * so a paste is stored like any other change and never replaces a card that is
 * there.
 *
 * Nothing here shortens a paste: a text that would take the script past the
 * schema's card limit is refused, with the limit named, and no edits come back.
 */
export function pasteIntoScript(
  script: Script,
  text: string,
  options: { readonly at?: number } = {},
): PasteIntoResult {
  const at = options.at ?? script.cards.length;
  const parsed = parseScriptText(text, {
    title: script.title,
    firstCard: at + 1,
    takenLabels: script.cards.map((card) => card.label),
  });
  if (parsed.status === 'refused') return parsed;
  const room = PASTE_LIMITS.cards - script.cards.length;
  if (parsed.cards.length > room) {
    return {
      status: 'refused',
      problems: [
        `the script holds ${script.cards.length} cards and this paste adds ${parsed.cards.length}; a script holds at most ${PASTE_LIMITS.cards}`,
      ],
    };
  }
  return {
    status: 'pasted',
    edits:
      script.title === '' && parsed.title !== ''
        ? [...pasteEdits(parsed.cards, at), { op: 'edit-script', patch: { title: parsed.title } }]
        : pasteEdits(parsed.cards, at),
    notes: parsed.notes,
  };
}

/** One row of the pasted text, and the line it came from. */
interface Row {
  readonly number: number;
  readonly text: string;
}

/** A point or a line before an id is minted for it. */
interface DraftPoint {
  readonly text: string;
  readonly source: number;
}

interface DraftLine {
  readonly label: string;
  readonly text: string;
  readonly source: number;
}

interface DraftCard {
  readonly label: string;
  readonly title: string;
  readonly lines: readonly DraftLine[];
  readonly points: readonly DraftPoint[];
  readonly direction: string | null;
  readonly visual: string | null;
  readonly target_seconds: number | null;
  readonly source: number;
}

interface Draft {
  readonly title: string;
  readonly cards: readonly DraftCard[];
  readonly notes: readonly PasteNote[];
}

/** A card as it is read, before it has a label. */
interface ReadCard {
  readonly title: string;
  readonly lines: readonly { readonly text: string; readonly source: number }[];
  readonly points: readonly DraftPoint[];
  readonly direction: string | null;
  readonly visual: string | null;
  readonly source: number;
}

/** A stage heading: two hashes and a space, exactly as the prototype wrote them. */
const STAGE_HEADING = /^##\s/;
/** A document title: one hash and a space, with something after it. */
const DOCUMENT_TITLE = /^#\s+\S/;
// Every rule below is read from the row as pasted, so a line a person indented is
// still read as what it looks like.
/** Any heading inside a card. */
const CARD_HEADING = /^\s*#{1,4}\s+(.*)$/;
/** A speaking point. */
const POINT = /^\s*[-*•]\s+(.*)$/;
/** A visual or a delivery line. */
const QUOTE = /^\s*>\s?(.*)$/;
/** Everything after `Delivery`, separated by a dash of any kind. */
const DELIVERY = /^delivery\s*[—–-]\s*(.*)$/i;
/** A markdown rule, or hashes standing on their own: a marker, not words. */
const RULE = /^\s*(?:#{1,6}|-{3,}|\*{3,}|_{3,}|={3,}|~{3,})\s*$/;

function readDraft(text: string, options: PasteOptions, firstCard: number): Draft {
  const rows = rowsOf(text);
  const notes: PasteNote[] = [];
  const staged = rows.some((row) => STAGE_HEADING.test(row.text.trim()));
  const first = staged ? rows.find((row) => row.text.trim() !== '') : undefined;
  const naming = first && DOCUMENT_TITLE.test(first.text.trim()) ? first : undefined;
  const named = naming ? collapse(naming.text.trim().replace(/^#\s+/, '')) : '';
  const given = options.title ?? '';
  if (naming && given !== '' && named !== '') {
    notes.push({
      line: naming.number,
      kind: 'title-not-used',
      text: named,
      reason: 'this text names its own title, and a title was already given, so its words are kept here',
    });
  }
  const body = naming ? rows.filter((row) => row !== naming) : rows;
  const cards: DraftCard[] = [];
  const used = new Set<string>(options.takenLabels ?? []);
  for (const block of blocksOf(body, staged)) {
    const card = readCard(block, notes);
    if (card === null) continue;
    const numbered = labelFrom(card.title, used, String(firstCard + cards.length));
    const labelled = withLabel({ ...card, title: numbered.title }, numbered.label);
    used.add(labelled.label);
    if (
      labelled.lines.length === 0 &&
      labelled.points.length === 0 &&
      labelled.visual === null &&
      labelled.direction === null
    ) {
      notes.push({
        line: card.source,
        kind: 'no-words',
        text: '',
        reason: `card ${labelled.label} has nothing under its title`,
      });
    }
    cards.push(labelled);
  }
  return { title: given !== '' ? given : named, cards, notes };
}

/** The pasted text as rows: no byte order mark, one line ending, counted from 1. */
function rowsOf(text: string): readonly Row[] {
  return text
    .replace(/^\uFEFF/, '')
    .replace(/\r\n?/g, '\n')
    .split('\n')
    .map((line, index) => ({ number: index + 1, text: line }));
}

/**
 * The text as blocks: with `## ` headings, one block per heading; without them,
 * one block per run of rows between blank lines.
 */
function blocksOf(rows: readonly Row[], staged: boolean): readonly (readonly Row[])[] {
  const blocks: Row[][] = [];
  if (staged) {
    for (const row of rows) {
      if (STAGE_HEADING.test(row.text.trim()) || blocks.length === 0) blocks.push([]);
      blocks[blocks.length - 1]!.push(row);
    }
    return blocks;
  }
  let current: Row[] = [];
  for (const row of rows) {
    if (row.text.trim() === '') {
      if (current.length > 0) blocks.push(current);
      current = [];
    } else {
      current.push(row);
    }
  }
  if (current.length > 0) blocks.push(current);
  return blocks;
}

/** One block as a card, or `null` when it holds no title, words, points or visual. */
function readCard(block: readonly Row[], notes: PasteNote[]): ReadCard | null {
  let title = '';
  const lines: { text: string; source: number }[] = [];
  const points: DraftPoint[] = [];
  const visual: string[] = [];
  let direction: string | null = null;

  for (const row of block) {
    if (row.text.trim() === '') continue;

    const heading = CARD_HEADING.exec(row.text);
    if (heading) {
      const words = collapse(heading[1]!);
      if (words === '') continue;
      if (title === '') title = words;
      else lines.push({ text: words, source: row.number });
      continue;
    }

    const point = POINT.exec(row.text);
    if (point) {
      const words = collapse(point[1]!);
      if (words !== '') points.push({ text: words, source: row.number });
      continue;
    }

    const quote = QUOTE.exec(row.text);
    if (quote) {
      const words = collapse(quote[1]!);
      if (words === '') continue;
      const delivered = DELIVERY.exec(words);
      if (!delivered) visual.push(words);
      else {
        const said = collapse(delivered[1]!);
        if (said !== '') direction = direction === null ? said : `${direction} ${said}`;
      }
      continue;
    }

    if (RULE.test(row.text)) {
      notes.push({
        line: row.number,
        kind: 'rule-dropped',
        text: row.text.trim(),
        reason: 'a rule or a bare hash is not words, so it is not in the script',
      });
      continue;
    }

    lines.push({ text: collapse(row.text), source: row.number });
  }

  if (title === '' && lines.length === 0 && points.length === 0 && visual.length === 0 && direction === null) {
    return null;
  }
  const source = block.find((row) => row.text.trim() !== '')?.number ?? block[0]!.number;
  return {
    title,
    lines,
    points,
    direction,
    visual: visual.length > 0 ? visual.join('\n') : null,
    source,
  };
}

/**
 * The label a card is stored with, and the title that goes with it.
 *
 * A heading that numbers itself carries the card's label, and the panel shows a
 * card's label beside its title, so a heading left as it was is read twice: `4b 4b
 * The vice`. The number is taken out and used as the label instead — but only when
 * the numbering is unmistakable, because most numbers at the front of a heading are
 * the first words of a sentence:
 *
 * - punctuation after the number is a writer numbering their script: `4b. The vice`,
 *   `4) Bar`, `4: Opening`, `4 - Opening`;
 * - a bare number is one only when it is the place this card would take anyway, or
 *   that place with a letter after it: `## 1 Opening` as the first card, `## 2b`
 *   as the second, and not `## 15 seconds just to queue` or `## 3 reasons packs
 *   break`, whose numbers are left in the title;
 * - a number another card has taken is not a label either — neither a card in the
 *   script being pasted into, nor one this same paste already made.
 *
 * Nothing is lost to make a label: a number with no words after it, an ambiguous
 * one and a taken one all keep their heading exactly as pasted, and the card keeps
 * the place in the script it would have had.
 *
 * One case is genuinely ambiguous and is read as numbering: a first card heading
 * `## 1 reason packs break` gives label `1` and title `reason packs break`, because
 * `1` is the place that card is going to take. A writer who means "one reason"
 * writes it without a heading, and the words are not lost either way.
 */
function labelFrom(
  title: string,
  used: ReadonlySet<string>,
  place: string,
): { readonly label: string; readonly title: string } {
  // A number, or a number and a letter, then the words it numbers, separated either
  // by punctuation or by a space alone.
  const numbered = /^(\d{1,3}[a-z]?)(\s*[.):\-—–]\s*|\s+)(\S.*)$/i.exec(title);
  if (numbered === null) return { label: place, title };
  const label = numbered[1]!;
  const rest = collapse(numbered[3]!);
  if (rest === '' || used.has(label)) return { label: place, title };
  const punctuated = /[.):\-—–]/.test(numbered[2]!);
  const withoutLetter = label.replace(/[a-z]$/i, '');
  if (!punctuated && label !== place && withoutLetter !== place) return { label: place, title };
  return { label, title: rest };
}

/** The card with its label, its line labels and its reading estimate. */
function withLabel(card: ReadCard, label: string): DraftCard {
  const lines = card.lines.map((line, index) => ({
    label: `${label}${letters(index)}`,
    text: line.text,
    source: line.source,
  }));
  return {
    label,
    title: card.title,
    lines,
    points: card.points,
    direction: card.direction,
    visual: card.visual,
    target_seconds: lines.length > 0 ? readingSeconds(lines.map((line) => line.text).join(' ')) : null,
    source: card.source,
  };
}

/** Everything the schema would refuse about this paste, named. */
function limitProblems(draft: Draft): string[] {
  const problems: string[] = [];
  if (draft.title.length > PASTE_LIMITS.titleChars) {
    problems.push(
      `the title is ${draft.title.length} characters; a title holds at most ${PASTE_LIMITS.titleChars}`,
    );
  }
  if (draft.cards.length > PASTE_LIMITS.cards) {
    problems.push(
      `the text makes ${draft.cards.length} cards; a script holds at most ${PASTE_LIMITS.cards}`,
    );
  }
  for (const card of draft.cards) {
    const where = `card ${card.label}`;
    if (card.title.length > PASTE_LIMITS.cardTitleChars) {
      problems.push(
        `${where}'s title is ${card.title.length} characters; a card title holds at most ${PASTE_LIMITS.cardTitleChars}`,
      );
    }
    if (card.lines.length > PASTE_LIMITS.linesPerCard) {
      problems.push(
        `${where} holds ${card.lines.length} lines; a card holds at most ${PASTE_LIMITS.linesPerCard} lines`,
      );
    }
    for (const line of card.lines) {
      if (line.text.length > PASTE_LIMITS.lineChars) {
        problems.push(
          `line ${line.label} (pasted line ${line.source}) is ${line.text.length} characters; a line holds at most ${PASTE_LIMITS.lineChars}`,
        );
      }
    }
    if (card.points.length > PASTE_LIMITS.pointsPerCard) {
      problems.push(
        `${where} holds ${card.points.length} points; a card holds at most ${PASTE_LIMITS.pointsPerCard} points`,
      );
    }
    for (const point of card.points) {
      if (point.text.length > PASTE_LIMITS.pointChars) {
        problems.push(
          `a point of ${where} (pasted line ${point.source}) is ${point.text.length} characters; a point holds at most ${PASTE_LIMITS.pointChars}`,
        );
      }
    }
    if (card.direction !== null && card.direction.length > PASTE_LIMITS.directionChars) {
      problems.push(
        `${where}'s direction is ${card.direction.length} characters; a direction holds at most ${PASTE_LIMITS.directionChars}`,
      );
    }
    if (card.visual !== null && card.visual.length > PASTE_LIMITS.visualNoteChars) {
      problems.push(
        `${where}'s visual note is ${card.visual.length} characters; a note holds at most ${PASTE_LIMITS.visualNoteChars}`,
      );
    }
  }
  return problems;
}

/** The card as the pack stores it, with a new id on the card and on every item in it. */
function toCard(card: DraftCard): ScriptCard {
  return {
    id: newId('card'),
    label: card.label,
    title: card.title,
    lines: card.lines.map((line) => ({ id: newId('line'), label: line.label, text: line.text })),
    points: card.points.map((point) => ({ id: newId('point'), text: point.text, emphasis: null })),
    direction: card.direction,
    target_seconds: card.target_seconds,
    visual: card.visual === null ? null : { note: card.visual, media: null, from: null, to: null },
  };
}

/** One row's words: no leading or trailing space, and no run of spaces inside. */
function collapse(text: string): string {
  return text.replace(/\s+/g, ' ').trim();
}

/** `a`, `b`, … `z`, `aa`: a line's place in its card, as letters. */
function letters(index: number): string {
  let value = index + 1;
  let out = '';
  while (value > 0) {
    out = String.fromCharCode(97 + ((value - 1) % 26)) + out;
    value = Math.floor((value - 1) / 26);
  }
  return out;
}
