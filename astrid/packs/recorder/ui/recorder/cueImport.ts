/**
 * Reading the prototype recorder's cue files into this pack's script, once.
 *
 * The prototype kept one cue document per project — sections of stages, cue keys
 * on a letter and a number, points and their emphasis, a screen note and a
 * suggested length — beside a list of pickups, each replacing one cue. This
 * module reads those two values, as they are, and gives back a title and the
 * pack's own `insert-card` and `insert-pickup` edits for a new, empty script, so
 * an import is created and saved by `records.ts` exactly like any other change.
 * Nothing here reads a file, touches a document, or writes to what it is given.
 *
 * What comes across, a stage at a time:
 *
 * | the cue file        | the script                                      |
 * | ---                 | ---                                             |
 * | `project`           | the script's title                              |
 * | a stage             | one card, in the file's order                   |
 * | `cues` (`D1–D3`)    | the card's label: the range itself              |
 * | `title`             | the card's title                                |
 * | `script` (`D1`…)    | one line per cue key, labelled with that key    |
 * | `points`, `focus`   | the card's points, with the focus as emphasis   |
 * | `direction`         | the card's direction                            |
 * | `screen`            | the card's visual note                          |
 * | `seconds`           | the card's target seconds, fraction and all     |
 * | a pickup's `cue`    | the line of the card whose label holds that key |
 * | a pickup's `script` | its replacement words                           |
 * | a pickup's `status` | `open` or `recorded`, or this pack's `dismissed`|
 *
 * A cue range is the prototype's own shorthand for the cues a stage covers: the
 * keys run from the first to the last, in order, so `D1–D3` is three lines,
 * `D1` is one, and a range that ends before it starts or that names more cues
 * than a card holds is refused. The stage's script map must give exactly those
 * keys, one line each, which is the rule the prototype itself keeps.
 *
 * Left behind, and listed in `dropped` with the place and the reason, so a person
 * can read what did not come across: cuts and the long and short versions the
 * new format has no room for (the owner's decision: out of this version), the
 * section order and everything else about a section, the stage details a card
 * has no field for (`heading`, `leadIn`, `part` and the prototype's own writing
 * flags), the destination cuts a pickup was written for, its source id, and any
 * field neither format knows. Repeats are grouped: thirteen stages with a
 * `heading` are one row with a count of thirteen.
 *
 * Refused, naming the place, and never shortened: a document that is not the
 * shape above, a stage's script map that does not give one line per cue, and
 * anything over one of the schema's own limits — which are the numbers
 * {@link CUE_IMPORT_LIMITS} names, not the prototype's older UI limits, exactly
 * as `paste.ts` keeps them. Every id is minted here and never derived from the
 * file, so importing cannot collide with what a script already holds.
 */

import {
  MAX_TARGET_SECONDS,
  newId,
  type PickupStatus,
  type ScriptCard,
  type ScriptEdit,
  type ScriptLine,
  type ScriptPickup,
  type ScriptPoint,
} from './script';

/** The schema's own limits, named so a refusal can say which one was passed. */
export const CUE_IMPORT_LIMITS = {
  /** `title.maxLength` */
  titleChars: 200,
  /** `cards[].title.maxLength` */
  cardTitleChars: 200,
  /** `cards[].lines.maxItems`: one line per cue key */
  linesPerCard: 200,
  /** `cards[].lines[].text.maxLength` */
  lineChars: 2000,
  /** `cards[].points.maxItems` */
  pointsPerCard: 50,
  /** `cards[].points[].text.maxLength` */
  pointChars: 500,
  /** `cards[].points[].emphasis.maxLength` */
  emphasisChars: 200,
  /** `cards[].direction.maxLength` */
  directionChars: 1000,
  /** `cards[].visual.note.maxLength` */
  visualNoteChars: 2000,
  /** `pickups.maxItems` */
  pickups: 200,
  /** `pickups[].title.maxLength` */
  pickupTitleChars: 200,
} as const;

/** One cue key, exactly as the prototype wrote it: a capital letter and a number. */
const CUE_KEY = /^([A-Z])([1-9][0-9]{0,5})$/;
/** A cue range, in the prototype's en dash: `D1–D3`, one letter at both ends. */
const CUE_RANGE = /^([A-Z])([1-9][0-9]{0,5})–\1([1-9][0-9]{0,5})$/;

/** Why something in the file is not in the script. */
export type CueDropKind =
  /** A cut, or the long and short versions the new format has no room for. */
  | 'cuts'
  /** The order the sections are read in. */
  | 'order'
  /** A section detail: the new format has no sections. */
  | 'section'
  /** A stage detail a card has no field for. */
  | 'stage'
  /** A pickup detail this pack has no field for, or a pickup with no line to replace. */
  | 'pickup'
  /** A field neither format knows. */
  | 'unknown';

/** One thing that did not come across, at one place in the file. */
export interface CueDrop {
  /** Where it is; `[]` stands for every item of a list, as in `sections[].stages[].heading`. */
  readonly path: string;
  readonly kind: CueDropKind;
  /** Why, in words for the person reading the list. */
  readonly reason: string;
  /** How many places share this path, kind and reason: thirteen stages with a `heading` are one row. */
  readonly count: number;
}

/** A cue file that came across: the title, the edits, and what was left behind. */
export interface CueImport {
  readonly status: 'imported';
  /** What the file calls the project: the title to create the script with. */
  readonly title: string;
  /** The cards and pickups to add, in the file's order, for a script with nothing in it. */
  readonly edits: readonly ScriptEdit[];
  readonly dropped: readonly CueDrop[];
}

/** A cue file this pack will not read, and every reason why. */
export interface CueRefusal {
  readonly status: 'refused';
  readonly problems: readonly string[];
}

export type CueImportResult = CueImport | CueRefusal;

/**
 * Read the prototype's cue document, and its pickups when they are given, into a
 * title and the edits that put them in a new script. `cues` and `pickups` are
 * the parsed files: `null` or nothing at all reads as an empty pickup list. The
 * caller creates the script with `title` and applies `edits` in order, so the
 * import is saved by the pack's own rules and nothing is ever written here.
 */
export function parseCueFiles(cues: unknown, pickups: unknown = []): CueImportResult {
  const draft: Draft = { problems: [], drops: [] };
  if (!isObject(cues)) {
    return {
      status: 'refused',
      problems: ['the cue document must be an object with the project name, its sections and their stages'],
    };
  }
  const title = readTitle(cues.project, draft);
  const cards = readSections(cues, draft);
  const imported = readPickups(pickups, lineIdsOf(cards, draft), draft);
  if (draft.problems.length > 0) return { status: 'refused', problems: draft.problems };
  return {
    status: 'imported',
    title,
    edits: [
      ...cards.map((card, at): ScriptEdit => ({ op: 'insert-card', card, at })),
      ...imported.map((pickup, at): ScriptEdit => ({ op: 'insert-pickup', pickup, at })),
    ],
    dropped: groupDrops(draft.drops),
  };
}

/** What a reading has found so far: what to refuse, and what did not come across. */
interface Draft {
  readonly problems: string[];
  readonly drops: RawDrop[];
}

/** One drop before repeats of it are counted together. */
interface RawDrop {
  readonly path: string;
  readonly kind: CueDropKind;
  readonly reason: string;
  readonly count: number;
}

/** The cue document's own fields. */
const DOCUMENT_FIELDS: readonly string[] = ['project', 'sections', 'cuts', 'order'];
/** A section's own details, which the new format has no place to keep. */
const SECTION_DETAILS: readonly string[] = [
  'id',
  'name',
  'project',
  'audience',
  'length',
  'role',
  'purpose',
  'order',
  'after',
  'scriptLabel',
  'source',
];
/** A stage's fields, carried or not: anything else is a field this format does not know. */
const STAGE_FIELDS: readonly string[] = [
  'cues',
  'title',
  'heading',
  'leadIn',
  'points',
  'focus',
  'direction',
  'screen',
  'seconds',
  'part',
  'script',
  'draft',
  'edited',
  'phrase',
];
/** The stage fields a card has no field for. */
const STAGE_LEFT: readonly string[] = ['heading', 'leadIn', 'part', 'draft', 'edited', 'phrase'];
/** A pickup's fields, carried or not. */
const PICKUP_FIELDS: readonly string[] = [
  'id',
  'cue',
  'cuts',
  'status',
  'title',
  'seconds',
  'points',
  'focus',
  'phrase',
  'direction',
  'script',
];

const REASONS = {
  cuts: 'the new format has no cuts and no long or short versions, so a cut, and everything it routes, is not carried over',
  pickupCuts: 'the new format has no cuts, so which cuts a pickup was written for is not carried over',
  order: "cards come out in the file's own order, so the order the sections are read in is not carried over",
  section: 'the new format has no sections: a stage is a card, so this section detail is not carried over',
  stage: 'a card has no field for this stage detail, so it is not carried over',
  pickupId: 'every imported pickup gets a new id, so the id in the file is not carried over',
  pickupPhrase: "a pickup's own words are the line it reads, so a phrase has no field here",
  unknown: 'this field is not part of the cue format, so nothing here can read it',
} as const;

function drop(draft: Draft, path: string, kind: CueDropKind, reason: string, count = 1): void {
  draft.drops.push({ path, kind, reason, count });
}

/** The same place and reason seen several times is one row, with the number of places. */
function groupDrops(drops: readonly RawDrop[]): CueDrop[] {
  const grouped = new Map<string, CueDrop>();
  for (const entry of drops) {
    const key = `${entry.kind}\u0000${entry.path}\u0000${entry.reason}`;
    const seen = grouped.get(key);
    grouped.set(key, seen ? { ...seen, count: seen.count + entry.count } : { ...entry });
  }
  return [...grouped.values()];
}

function readTitle(value: unknown, draft: Draft): string {
  if (typeof value !== 'string' || value.trim() === '') {
    draft.problems.push('project must name the recording, as text');
    return '';
  }
  if (value.length > CUE_IMPORT_LIMITS.titleChars) {
    draft.problems.push(
      `project is ${value.length} characters; a script title holds at most ${CUE_IMPORT_LIMITS.titleChars}`,
    );
  }
  return value;
}

function readSections(cues: Record<string, unknown>, draft: Draft): readonly ScriptCard[] {
  for (const key of Object.keys(cues)) {
    if (!DOCUMENT_FIELDS.includes(key)) drop(draft, key, 'unknown', REASONS.unknown);
  }
  if (cues.cuts !== undefined) {
    drop(draft, 'cuts', 'cuts', REASONS.cuts, Array.isArray(cues.cuts) ? Math.max(1, cues.cuts.length) : 1);
  }
  if (cues.order !== undefined) drop(draft, 'order', 'order', REASONS.order);

  const sections = cues.sections;
  if (!Array.isArray(sections) || sections.length === 0) {
    draft.problems.push('sections must be a list of at least one section');
    return [];
  }
  const cards: ScriptCard[] = [];
  sections.forEach((section, index) => {
    const path = `sections[${index}]`;
    if (!isObject(section)) {
      draft.problems.push(`${path} must be an object with its stages`);
      return;
    }
    for (const key of Object.keys(section)) {
      if (key !== 'stages' && !SECTION_DETAILS.includes(key)) {
        drop(draft, `sections[].${key}`, 'unknown', REASONS.unknown);
      }
    }
    for (const key of SECTION_DETAILS) {
      if (key in section) drop(draft, `sections[].${key}`, 'section', REASONS.section);
    }
    cards.push(...readStages(section.stages, path, draft));
  });
  return cards;
}

function readStages(stages: unknown, sectionPath: string, draft: Draft): readonly ScriptCard[] {
  if (!Array.isArray(stages) || stages.length === 0) {
    draft.problems.push(`${sectionPath}.stages must be a list of at least one stage`);
    return [];
  }
  const cards: ScriptCard[] = [];
  stages.forEach((stage, index) => {
    const card = readStage(stage, `${sectionPath}.stages[${index}]`, draft);
    if (card) cards.push(card);
  });
  return cards;
}

function readStage(stage: unknown, path: string, draft: Draft): ScriptCard | null {
  if (!isObject(stage)) {
    draft.problems.push(`${path} must be an object with its cues and its words`);
    return null;
  }
  for (const key of Object.keys(stage)) {
    if (!STAGE_FIELDS.includes(key)) drop(draft, `sections[].stages[].${key}`, 'unknown', REASONS.unknown);
  }
  for (const key of STAGE_LEFT) {
    if (key in stage) drop(draft, `sections[].stages[].${key}`, 'stage', REASONS.stage);
  }
  const cues = readCues(stage.cues, `${path}.cues`, draft);
  if (cues === null) return null;
  const note = readText(stage.screen, `${path}.screen`, CUE_IMPORT_LIMITS.visualNoteChars, draft);
  return {
    id: newId('card'),
    label: cues.label,
    title: readCardTitle(stage.title, `${path}.title`, draft),
    lines: readLines(stage.script, cues.keys, `${path}.script`, draft),
    // A card's points are a list; only a pickup may leave them to the card.
    points: readPoints(stage, path, draft) ?? [],
    direction: readText(stage.direction, `${path}.direction`, CUE_IMPORT_LIMITS.directionChars, draft),
    target_seconds: readSeconds(stage.seconds, `${path}.seconds`, draft),
    visual: note === null ? null : { note, media: null, from: null, to: null },
  };
}

/** A stage's cue key, or the range of keys its line labels run over. */
function readCues(value: unknown, path: string, draft: Draft): { label: string; keys: readonly string[] } | null {
  if (typeof value !== 'string') {
    draft.problems.push(`${path} must be a cue key or a cue range, like "D1" or "D1–D3"`);
    return null;
  }
  const match = CUE_RANGE.exec(value) ?? CUE_KEY.exec(value);
  if (!match) {
    draft.problems.push(`${path} "${value}" is not cue keys of one letter, in order`);
    return null;
  }
  const first = Number(match[2]);
  const last = match[3] === undefined ? first : Number(match[3]);
  if (last < first) {
    draft.problems.push(`${path} "${value}" ends before it starts`);
    return null;
  }
  const keys = last - first + 1;
  if (keys > CUE_IMPORT_LIMITS.linesPerCard) {
    draft.problems.push(
      `${path} "${value}" names ${keys} cues; a card holds at most ${CUE_IMPORT_LIMITS.linesPerCard} lines`,
    );
    return null;
  }
  return {
    label: value,
    keys: Array.from({ length: keys }, (_, index) => `${match[1]}${first + index}`),
  };
}

function readCardTitle(value: unknown, path: string, draft: Draft): string {
  if (typeof value !== 'string' || value.trim() === '') {
    draft.problems.push(`${path} must name the card, as text`);
    return '';
  }
  if (value.length > CUE_IMPORT_LIMITS.cardTitleChars) {
    draft.problems.push(
      `${path} is ${value.length} characters; a card title holds at most ${CUE_IMPORT_LIMITS.cardTitleChars}`,
    );
  }
  return value;
}

/** One line per cue key, in the order the keys run, each labelled with its key. */
function readLines(value: unknown, keys: readonly string[], path: string, draft: Draft): readonly ScriptLine[] {
  if (value === undefined || value === null) return [];
  if (!isObject(value)) {
    draft.problems.push(`${path} must give one line per cue, or be left out`);
    return [];
  }
  const given = Object.keys(value);
  const missing = keys.filter((key) => !given.includes(key));
  const extra = given.filter((key) => !keys.includes(key));
  if (missing.length > 0) {
    draft.problems.push(`${path} gives no line for ${missing.join(', ')}; a card needs one line per cue`);
  }
  if (extra.length > 0) {
    draft.problems.push(`${path} gives a line for ${extra.join(', ')}, which is not one of this stage's cues`);
  }
  const lines: ScriptLine[] = [];
  for (const key of keys) {
    const text = value[key];
    if (typeof text !== 'string' || text.trim() === '') {
      draft.problems.push(`${path}.${key} must be the words for cue ${key}`);
      continue;
    }
    if (text.length > CUE_IMPORT_LIMITS.lineChars) {
      draft.problems.push(
        `${path}.${key} is ${text.length} characters; a line holds at most ${CUE_IMPORT_LIMITS.lineChars}`,
      );
      continue;
    }
    lines.push({ id: newId('line'), label: key, text });
  }
  return lines;
}

/** The line each cue key names, so a pickup can find the line it replaces. */
function lineIdsOf(cards: readonly ScriptCard[], draft: Draft): ReadonlyMap<string, string> {
  const byCue = new Map<string, string>();
  for (const card of cards) {
    for (const line of card.lines) {
      if (byCue.has(line.label)) {
        draft.problems.push(`cue ${line.label} is given a line by two stages; a cue key names one line`);
        continue;
      }
      byCue.set(line.label, line.id);
    }
  }
  return byCue;
}

/** What to land on a stage or a pickup, with the words its `focus` asks to stress. */
function readPoints(source: Record<string, unknown>, path: string, draft: Draft): readonly ScriptPoint[] | null {
  const points = source.points;
  if (points === undefined || points === null) {
    if (source.focus !== undefined && source.focus !== null) {
      draft.problems.push(`${path}.focus stresses points the file does not give`);
    }
    return null;
  }
  if (!Array.isArray(points) || points.length === 0) {
    draft.problems.push(`${path}.points must be a list of what to land`);
    return null;
  }
  if (points.length > CUE_IMPORT_LIMITS.pointsPerCard) {
    draft.problems.push(
      `${path}.points holds ${points.length} points; a card holds at most ${CUE_IMPORT_LIMITS.pointsPerCard}`,
    );
    return null;
  }
  const emphasis = readFocus(source.focus, points.length, path, draft);
  const read: ScriptPoint[] = [];
  points.forEach((point, index) => {
    if (typeof point !== 'string' || point.trim() === '') {
      draft.problems.push(`${path}.points[${index}] must be a point, as text`);
      return;
    }
    if (point.length > CUE_IMPORT_LIMITS.pointChars) {
      draft.problems.push(
        `${path}.points[${index}] is ${point.length} characters; a point holds at most ${CUE_IMPORT_LIMITS.pointChars}`,
      );
      return;
    }
    const words = emphasis?.[index] ?? null;
    if (words !== null && !point.includes(words)) {
      draft.problems.push(`${path}.focus[${index}] "${words}" is not part of points[${index}]`);
      return;
    }
    read.push({ id: newId('point'), text: point, emphasis: words });
  });
  return read;
}

/** The words each point asks to stress, or `null` when the file names none. */
function readFocus(
  value: unknown,
  count: number,
  path: string,
  draft: Draft,
): readonly (string | null)[] | null {
  if (value === undefined || value === null) return null;
  if (!Array.isArray(value)) {
    draft.problems.push(`${path}.focus must name the words to stress, one for each point, or be left out`);
    return null;
  }
  if (value.length !== count) {
    draft.problems.push(
      `${path}.focus stresses ${value.length} points and points holds ${count}; they must line up`,
    );
    return null;
  }
  return value.map((entry, index) => {
    if (typeof entry !== 'string' || entry.trim() === '') {
      draft.problems.push(`${path}.focus[${index}] must be the words to stress, as text`);
      return null;
    }
    if (entry.length > CUE_IMPORT_LIMITS.emphasisChars) {
      draft.problems.push(
        `${path}.focus[${index}] is ${entry.length} characters; an emphasis holds at most ${CUE_IMPORT_LIMITS.emphasisChars}`,
      );
    }
    return entry;
  });
}

/** A suggested length: kept as it is written, fraction and all, inside the schema's range. */
function readSeconds(value: unknown, path: string, draft: Draft): number | null {
  if (value === undefined || value === null) return null;
  if (typeof value !== 'number' || !Number.isFinite(value) || value <= 0 || value > MAX_TARGET_SECONDS) {
    draft.problems.push(`${path} must be a number of seconds above 0 and at most ${MAX_TARGET_SECONDS}`);
    return null;
  }
  return value;
}

/** Free text. Nothing at all, and an empty string, both read as "the file says nothing". */
function readText(value: unknown, path: string, limit: number, draft: Draft): string | null {
  if (value === undefined || value === null || value === '') return null;
  if (typeof value !== 'string') {
    draft.problems.push(`${path} must be text`);
    return null;
  }
  if (value.length > limit) {
    draft.problems.push(`${path} is ${value.length} characters; this field holds at most ${limit}`);
  }
  return value;
}

function readPickups(
  pickups: unknown,
  lines: ReadonlyMap<string, string>,
  draft: Draft,
): readonly ScriptPickup[] {
  if (pickups === undefined || pickups === null) return [];
  if (!Array.isArray(pickups)) {
    draft.problems.push('pickups must be a list of pickups, or left out');
    return [];
  }
  if (pickups.length > CUE_IMPORT_LIMITS.pickups) {
    draft.problems.push(
      `there are ${pickups.length} pickups; a script holds at most ${CUE_IMPORT_LIMITS.pickups}`,
    );
  }
  const read: ScriptPickup[] = [];
  pickups.forEach((pickup, index) => {
    const one = readPickup(pickup, `pickups[${index}]`, lines, draft);
    if (one) read.push(one);
  });
  return read;
}

function readPickup(
  value: unknown,
  path: string,
  lines: ReadonlyMap<string, string>,
  draft: Draft,
): ScriptPickup | null {
  if (!isObject(value)) {
    draft.problems.push(`${path} must be an object with the cue it replaces and its own words`);
    return null;
  }
  for (const key of Object.keys(value)) {
    if (!PICKUP_FIELDS.includes(key)) drop(draft, `${path}.${key}`, 'unknown', REASONS.unknown);
  }
  if ('id' in value) drop(draft, 'pickups[].id', 'pickup', REASONS.pickupId);
  if ('phrase' in value) drop(draft, 'pickups[].phrase', 'pickup', REASONS.pickupPhrase);
  if (value.cuts !== undefined) drop(draft, 'pickups[].cuts', 'cuts', REASONS.pickupCuts);

  const cue = value.cue;
  if (typeof cue !== 'string') {
    draft.problems.push(`${path}.cue must name the cue this pickup replaces`);
    return null;
  }
  const lineId = lines.get(cue);
  if (lineId === undefined) {
    drop(draft, 'pickups[].cue', 'pickup', `cue ${cue} is not in this cue document, so this pickup is left out`);
    return null;
  }
  const status = readStatus(value.status, `${path}.status`, draft);
  return {
    id: newId('pickup'),
    line_id: lineId,
    title: readPickupTitle(value.title, `${path}.title`, draft),
    text_override: readOverride(value.script, cue, `${path}.script`, draft),
    points: readPoints(value, path, draft),
    direction: readText(value.direction, `${path}.direction`, CUE_IMPORT_LIMITS.directionChars, draft),
    target_seconds: readSeconds(value.seconds, `${path}.seconds`, draft),
    status,
  };
}

function readPickupTitle(value: unknown, path: string, draft: Draft): string {
  if (typeof value !== 'string' || value.trim() === '') {
    draft.problems.push(`${path} must name the pickup, as text`);
    return '';
  }
  if (value.length > CUE_IMPORT_LIMITS.pickupTitleChars) {
    draft.problems.push(
      `${path} is ${value.length} characters; a pickup title holds at most ${CUE_IMPORT_LIMITS.pickupTitleChars}`,
    );
  }
  return value;
}

/** A pickup's own words for its cue, or `null` for the line's own. */
function readOverride(value: unknown, cue: string, path: string, draft: Draft): string | null {
  if (value === undefined || value === null) return null;
  if (!isObject(value)) {
    draft.problems.push(`${path} must give the pickup's own words for cue ${cue}, or be left out`);
    return null;
  }
  const extra = Object.keys(value).filter((key) => key !== cue);
  if (extra.length > 0) {
    draft.problems.push(`${path} gives words for ${extra.join(', ')}, not for cue ${cue} alone`);
  }
  const words = value[cue];
  if (typeof words !== 'string' || words.trim() === '') {
    draft.problems.push(`${path}.${cue} must be the words to read instead`);
    return null;
  }
  if (words.length > CUE_IMPORT_LIMITS.lineChars) {
    draft.problems.push(
      `${path}.${cue} is ${words.length} characters; a line holds at most ${CUE_IMPORT_LIMITS.lineChars}`,
    );
    return null;
  }
  return words;
}

/**
 * The status a pickup arrives with. The prototype's `open` is a pickup still to
 * read and its `recorded` is one the creator has already read; this pack adds
 * `dismissed`, a decision not to read it, which is kept as it stands.
 */
function readStatus(value: unknown, path: string, draft: Draft): PickupStatus {
  if (value === 'open' || value === 'recorded' || value === 'dismissed') return value;
  draft.problems.push(`${path} "${String(value)}" is not a pickup status: open, recorded or dismissed`);
  return 'open';
}

function isObject(value: unknown): value is Record<string, unknown> {
  return typeof value === 'object' && value !== null && !Array.isArray(value);
}
