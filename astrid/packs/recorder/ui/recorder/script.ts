/**
 * The Recorder's script: its shape, its ids, the checks JSON Schema cannot
 * express, and the pack's own edits.
 *
 * Nothing here reads or writes a document. `records.ts` is the only module that
 * touches `ctx.creative.documents`; every operation below is pure and returns a
 * new script.
 *
 * `schemas/script.v1.json` carries the types, the required fields, the list
 * sizes and the string lengths. It cannot express the rules this pack insists
 * on beside them, so `scriptProblems` checks those here:
 *
 * - every id names one item in the whole script, so an id is never ambiguous;
 * - every pickup's `line_id` names a line that is in the script;
 * - a card's visual has either no media range at all or a complete one, starting
 *   before it ends.
 *
 * The published subset has no numeric keyword (`minimum`, `maximum`), so the
 * ranges of `target_seconds` and of a visual's `from`/`to` live in the same
 * check. An edit that would break one of these is refused rather than written,
 * so the panel can never save a script the pack itself would refuse.
 */

/** The format key is `script`, so the kind is `recorder.script`. */
export const SCRIPT_KIND = 'recorder.script';
export const SCRIPT_FORMAT_VERSION = 1;
/** Content marker: `<pack_id>.<format>/v<format_version>`, exactly as pack.yaml declares it. */
export const SCRIPT_MARKER = 'recorder.script/v1';

/** The longest a card or a pickup may ask to be, in seconds. */
export const MAX_TARGET_SECONDS = 36000;
/** The longest a card's visual range may be, in seconds (one day). */
export const MAX_VISUAL_SECONDS = 86400;

/** What a record refers to, by identity: never a path and never a copy. */
export type ScriptRefKind = 'project' | 'record' | 'media' | 'clip' | 'shot';
export interface ScriptRef {
  readonly kind: ScriptRefKind;
  readonly id: string;
}

/** One spoken line of a card. */
export interface ScriptLine {
  readonly id: string;
  /** How the line is named on screen, e.g. `4b`. */
  readonly label: string;
  readonly text: string;
}

/** One point a card or a pickup asks the creator to land. */
export interface ScriptPoint {
  readonly id: string;
  readonly text: string;
  /** The words to stress, when the point names them. */
  readonly emphasis: string | null;
}

/** A card's visual: a note, or a note plus a fixed range of one video. */
export interface ScriptVisual {
  readonly note: string;
  readonly media: ScriptRef | null;
  readonly from: number | null;
  readonly to: number | null;
}

/** One card: what is said, what to land, how to play it, and what is on screen. */
export interface ScriptCard {
  readonly id: string;
  readonly label: string;
  readonly title: string;
  readonly lines: readonly ScriptLine[];
  readonly points: readonly ScriptPoint[];
  readonly direction: string | null;
  readonly target_seconds: number | null;
  readonly visual: ScriptVisual | null;
}

/** A pickup is open until the creator records it or dismisses it. */
export type PickupStatus = 'open' | 'recorded' | 'dismissed';

/** One alternative read of a single line. `null` means "as the card says". */
export interface ScriptPickup {
  readonly id: string;
  /** The line this pickup replaces. */
  readonly line_id: string;
  readonly title: string;
  readonly text_override: string | null;
  readonly points: readonly ScriptPoint[] | null;
  readonly direction: string | null;
  readonly target_seconds: number | null;
  readonly status: PickupStatus;
}

/** One script, whole: the stored document's content. */
export interface Script {
  readonly schema: typeof SCRIPT_MARKER;
  readonly subject: ScriptRef;
  readonly title: string;
  readonly cards: readonly ScriptCard[];
  readonly pickups: readonly ScriptPickup[];
  readonly archived_at: string | null;
}

/** The three ordered lists a script has. A point is edited with the card or pickup that holds it. */
export type ScriptItemKind = 'card' | 'line' | 'pickup';
export type ScriptIdPrefix = ScriptItemKind | 'point';

/** The script's own fields, which belong to no card and no pickup. */
export type ScriptPatch = Partial<Pick<Script, 'title'>>;
export type CardPatch = Partial<
  Pick<ScriptCard, 'label' | 'title' | 'points' | 'direction' | 'target_seconds' | 'visual'>
>;
export type LinePatch = Partial<Pick<ScriptLine, 'label' | 'text'>>;
export type PickupPatch = Partial<
  Pick<ScriptPickup, 'title' | 'text_override' | 'points' | 'direction' | 'target_seconds'>
>;

/**
 * One edit, as a value. `records.ts` replays these onto a freshly read script
 * when a save conflicts, so an edit has to say what it touches.
 */
export type ScriptEdit =
  | { readonly op: 'edit-script'; readonly patch: ScriptPatch }
  | { readonly op: 'edit-card'; readonly cardId: string; readonly patch: CardPatch }
  | { readonly op: 'edit-line'; readonly lineId: string; readonly patch: LinePatch }
  | { readonly op: 'edit-pickup'; readonly pickupId: string; readonly patch: PickupPatch }
  | { readonly op: 'insert-card'; readonly card: ScriptCard; readonly at: number }
  | { readonly op: 'insert-line'; readonly cardId: string; readonly line: ScriptLine; readonly at: number }
  | { readonly op: 'insert-pickup'; readonly pickup: ScriptPickup; readonly at: number }
  | { readonly op: 'move-card'; readonly cardId: string; readonly to: number }
  | { readonly op: 'move-line'; readonly lineId: string; readonly to: number }
  | { readonly op: 'move-pickup'; readonly pickupId: string; readonly to: number }
  | { readonly op: 'delete-card'; readonly cardId: string }
  | { readonly op: 'delete-line'; readonly lineId: string }
  | { readonly op: 'delete-pickup'; readonly pickupId: string }
  | { readonly op: 'set-pickup-status'; readonly pickupId: string; readonly status: PickupStatus };

/** An edit this pack will not make, with the reasons, in field-path form. */
export class ScriptEditError extends Error {
  readonly problems: readonly string[];

  constructor(problems: readonly string[]) {
    super(problems.join('; '));
    this.name = 'ScriptEditError';
    this.problems = problems;
  }
}

/** Where an item sits, and what it is. */
export interface ItemLocation {
  readonly kind: ScriptItemKind;
  /** The card holding a line; `null` for a card or a pickup, which sit at the top. */
  readonly parentId: string | null;
  /** The item's index in its own list. */
  readonly index: number;
  readonly value: ScriptCard | ScriptLine | ScriptPickup;
}

/**
 * What an edit acts on: the script itself, an item that is there, or an item an
 * insertion adds. A script-level edit names no item, so the conflict rule reads it
 * against the script as a whole.
 */
export type EditTarget =
  | { readonly kind: 'script' }
  | {
      readonly kind: ScriptItemKind;
      readonly id: string;
      /** `true` when the edit adds this item, `false` when it changes one that exists. */
      readonly insert: boolean;
    };

let minted = 0;
const SESSION = Math.random().toString(36).slice(2, 6).padEnd(4, '0');

/**
 * A new id for one item. Ids are minted once, never derived from a position and
 * never reused, so inserting or moving an item cannot change what an id means.
 * `scriptProblems` refuses a script in which one id stands for two items.
 */
export function newId(prefix: ScriptIdPrefix): string {
  minted += 1;
  return `${prefix}-${SESSION}${minted.toString(36)}`;
}

/** A script with nothing in it yet: the state a new script is created in. */
export function emptyScript(subject: ScriptRef, options: { title?: string } = {}): Script {
  return {
    schema: SCRIPT_MARKER,
    subject,
    title: options.title ?? '',
    cards: [],
    pickups: [],
    archived_at: null,
  };
}

/**
 * The rules the schema cannot express. Empty means the script keeps the pack's
 * own promises; the schema check runs beside this one.
 *
 * Every reason is a sentence about items by the names a person sees — "Card 4",
 * "Line 4b", the card's title — never an id or a field path: these are read in
 * the panel, where an id means nothing.
 */
export function scriptProblems(script: Script): string[] {
  const problems: string[] = [];
  const named = new Map<string, string>();
  const claim = (id: string, name: string): void => {
    const first = named.get(id);
    if (first) problems.push(`${name} is recorded as the same item as ${first}, so the script cannot be read safely`);
    else named.set(id, name);
  };

  script.cards.forEach((card) => {
    const name = cardName(card);
    claim(card.id, name);
    card.lines.forEach((line) => claim(line.id, lineName(line)));
    card.points.forEach((point) => claim(point.id, `A point on ${name}`));
    const seconds = secondsProblem(card.target_seconds, `The target on ${name}`, MAX_TARGET_SECONDS);
    if (seconds) problems.push(seconds);
    if (card.visual) problems.push(...visualProblems(card.visual, `The media on ${name}`));
  });

  script.pickups.forEach((pickup) => {
    const name = pickupName(pickup);
    claim(pickup.id, name);
    if (!script.cards.some((card) => card.lines.some((line) => line.id === pickup.line_id))) {
      problems.push(`${name} reads a line that is not in the script`);
    }
    (pickup.points ?? []).forEach((point) => claim(point.id, `A point on ${name}`));
    const seconds = secondsProblem(pickup.target_seconds, `The target on ${name}`, MAX_TARGET_SECONDS);
    if (seconds) problems.push(seconds);
  });

  return problems;
}

/** What a card is called in a sentence a person reads: never its id. */
function cardName(card: ScriptCard): string {
  return card.label === '' ? 'The card with no label' : `Card ${card.label}`;
}

/** What a line is called, with its card only when the line itself has no label. */
function lineName(line: ScriptLine): string {
  return line.label === '' ? 'A line with no label' : `Line ${line.label}`;
}

/** What a pickup is called, by the title the panel shows it under. */
function pickupName(pickup: ScriptPickup): string {
  return pickup.title === '' ? 'A pickup with no title' : `Pickup “${pickup.title}”`;
}

/**
 * What to call one item by id, for a sentence a person reads: "Line 4b", "Card 4",
 * "The pickup “Softer read”". `That item` when the script has no such id.
 */
export function nameOfItem(script: Script, id: string): string {
  for (const card of script.cards) {
    if (card.id === id) return cardName(card);
    for (const line of card.lines) if (line.id === id) return lineName(line);
    for (const point of card.points) if (point.id === id) return `A point on ${cardName(card)}`;
  }
  for (const pickup of script.pickups) if (pickup.id === id) return pickupName(pickup);
  return 'That item';
}

/** Where an item sits and what it is, or `undefined` when the script has no such id. */
export function locateItem(script: Script, id: string): ItemLocation | undefined {
  const cardIndex = script.cards.findIndex((card) => card.id === id);
  if (cardIndex >= 0) {
    return { kind: 'card', parentId: null, index: cardIndex, value: script.cards[cardIndex]! };
  }
  for (const card of script.cards) {
    const lineIndex = card.lines.findIndex((line) => line.id === id);
    if (lineIndex >= 0) {
      return { kind: 'line', parentId: card.id, index: lineIndex, value: card.lines[lineIndex]! };
    }
  }
  const pickupIndex = script.pickups.findIndex((pickup) => pickup.id === id);
  if (pickupIndex >= 0) {
    return { kind: 'pickup', parentId: null, index: pickupIndex, value: script.pickups[pickupIndex]! };
  }
  return undefined;
}

/** The item an edit acts on, and whether it is being added. */
export function editTarget(edit: ScriptEdit): EditTarget {
  switch (edit.op) {
    case 'edit-script':
      return { kind: 'script' };
    case 'edit-card':
    case 'move-card':
    case 'delete-card':
      return { kind: 'card', id: edit.cardId, insert: false };
    case 'edit-line':
    case 'move-line':
    case 'delete-line':
      return { kind: 'line', id: edit.lineId, insert: false };
    case 'edit-pickup':
    case 'move-pickup':
    case 'delete-pickup':
    case 'set-pickup-status':
      return { kind: 'pickup', id: edit.pickupId, insert: false };
    case 'insert-card':
      return { kind: 'card', id: edit.card.id, insert: true };
    case 'insert-line':
      return { kind: 'line', id: edit.line.id, insert: true };
    case 'insert-pickup':
      return { kind: 'pickup', id: edit.pickup.id, insert: true };
  }
}

/**
 * One edit, applied. The result passes `scriptProblems`; an edit that would
 * break one of those rules throws {@link ScriptEditError} and changes nothing.
 */
export function applyEdit(script: Script, edit: ScriptEdit): Script {
  const next = runEdit(script, edit);
  const problems = scriptProblems(next);
  if (problems.length > 0) throw new ScriptEditError(problems);
  return next;
}

function runEdit(script: Script, edit: ScriptEdit): Script {
  switch (edit.op) {
    case 'edit-script':
      return merge<Script>(script, edit.patch);
    case 'edit-card': {
      const { card, cardIndex } = requireCard(script, edit.cardId);
      return withCards(script, replaceAt(script.cards, cardIndex, merge<ScriptCard>(card, edit.patch)));
    }
    case 'edit-line': {
      const { card, cardIndex, lineIndex } = requireLine(script, edit.lineId);
      const lines = replaceAt(card.lines, lineIndex, merge<ScriptLine>(card.lines[lineIndex]!, edit.patch));
      return withCards(script, replaceAt(script.cards, cardIndex, { ...card, lines }));
    }
    case 'edit-pickup': {
      const { index } = requirePickup(script, edit.pickupId);
      return {
        ...script,
        pickups: replaceAt(script.pickups, index, merge<ScriptPickup>(script.pickups[index]!, edit.patch)),
      };
    }
    case 'insert-card': {
      if (locateItem(script, edit.card.id)) throw new ScriptEditError([`${cardName(edit.card)} is already in the script, so this one cannot be added`]);
      return withCards(script, insertAt(script.cards, edit.at, edit.card, 'card'));
    }
    case 'insert-line': {
      if (locateItem(script, edit.line.id)) throw new ScriptEditError([`${lineName(edit.line)} is already in the script, so this one cannot be added`]);
      const { card, cardIndex } = requireCard(script, edit.cardId);
      const lines = insertAt(card.lines, edit.at, edit.line, 'line');
      return withCards(script, replaceAt(script.cards, cardIndex, { ...card, lines }));
    }
    case 'insert-pickup': {
      if (locateItem(script, edit.pickup.id)) throw new ScriptEditError([`${pickupName(edit.pickup)} is already in the script, so this one cannot be added`]);
      return { ...script, pickups: insertAt(script.pickups, edit.at, edit.pickup, 'pickup') };
    }
    case 'move-card':
      return withCards(script, moveTo(script.cards, requireCard(script, edit.cardId).cardIndex, edit.to, 'card'));
    case 'move-line': {
      const { card, cardIndex, lineIndex } = requireLine(script, edit.lineId);
      const lines = moveTo(card.lines, lineIndex, edit.to, 'line');
      return withCards(script, replaceAt(script.cards, cardIndex, { ...card, lines }));
    }
    case 'move-pickup':
      return { ...script, pickups: moveTo(script.pickups, requirePickup(script, edit.pickupId).index, edit.to, 'pickup') };
    case 'delete-card':
      return withCards(script, removeAt(script.cards, requireCard(script, edit.cardId).cardIndex));
    case 'delete-line': {
      const { card, cardIndex, lineIndex } = requireLine(script, edit.lineId);
      const lines = removeAt(card.lines, lineIndex);
      return withCards(script, replaceAt(script.cards, cardIndex, { ...card, lines }));
    }
    case 'delete-pickup':
      return { ...script, pickups: removeAt(script.pickups, requirePickup(script, edit.pickupId).index) };
    case 'set-pickup-status': {
      const { index } = requirePickup(script, edit.pickupId);
      return {
        ...script,
        pickups: replaceAt(script.pickups, index, { ...script.pickups[index]!, status: edit.status }),
      };
    }
  }
}

/** Change the script's own fields: today, its title. */
export function editScript(script: Script, patch: ScriptPatch): Script {
  return applyEdit(script, { op: 'edit-script', patch });
}

export function editCard(script: Script, cardId: string, patch: CardPatch): Script {
  return applyEdit(script, { op: 'edit-card', cardId, patch });
}

export function editLine(script: Script, lineId: string, patch: LinePatch): Script {
  return applyEdit(script, { op: 'edit-line', lineId, patch });
}

export function editPickup(script: Script, pickupId: string, patch: PickupPatch): Script {
  return applyEdit(script, { op: 'edit-pickup', pickupId, patch });
}

/** Insert a card at `at`, where `0` is before the first card and `cards.length` is after the last. */
export function insertCard(script: Script, card: ScriptCard, at: number): Script {
  return applyEdit(script, { op: 'insert-card', card, at });
}

export function insertLine(script: Script, cardId: string, line: ScriptLine, at: number): Script {
  return applyEdit(script, { op: 'insert-line', cardId, line, at });
}

export function insertPickup(script: Script, pickup: ScriptPickup, at: number): Script {
  return applyEdit(script, { op: 'insert-pickup', pickup, at });
}

/** Move an item so that it ends up at index `to` of its own list. */
export function moveCard(script: Script, cardId: string, to: number): Script {
  return applyEdit(script, { op: 'move-card', cardId, to });
}

export function moveLine(script: Script, lineId: string, to: number): Script {
  return applyEdit(script, { op: 'move-line', lineId, to });
}

export function movePickup(script: Script, pickupId: string, to: number): Script {
  return applyEdit(script, { op: 'move-pickup', pickupId, to });
}

/**
 * Remove a card. A line a pickup still replaces cannot be deleted on its own:
 * delete or dismiss that pickup first, so no pickup is left without its line.
 */
export function deleteCard(script: Script, cardId: string): Script {
  const { card } = requireCard(script, cardId);
  const named = script.pickups.filter((pickup) => card.lines.some((line) => line.id === pickup.line_id));
  if (named.length > 0) {
    throw new ScriptEditError(
      named.map((pickup) => `${pickupName(pickup)} replaces a line of ${cardName(card)}; take it out or dismiss it first`),
    );
  }
  return applyEdit(script, { op: 'delete-card', cardId });
}

export function deleteLine(script: Script, lineId: string): Script {
  const { card: holder, lineIndex } = requireLine(script, lineId);
  const line = holder.lines[lineIndex]!;
  const named = script.pickups.filter((pickup) => pickup.line_id === lineId);
  if (named.length > 0) {
    throw new ScriptEditError(
      named.map((pickup) => `${pickupName(pickup)} replaces ${lineName(line)}; take it out or dismiss it first`),
    );
  }
  return applyEdit(script, { op: 'delete-line', lineId });
}

export function deletePickup(script: Script, pickupId: string): Script {
  return applyEdit(script, { op: 'delete-pickup', pickupId });
}

export function setPickupStatus(script: Script, pickupId: string, status: PickupStatus): Script {
  return applyEdit(script, { op: 'set-pickup-status', pickupId, status });
}

function withCards(script: Script, cards: readonly ScriptCard[]): Script {
  return { ...script, cards };
}

function merge<T extends object>(value: T, patch: Partial<T>): T {
  const next = { ...value };
  for (const [key, item] of Object.entries(patch)) {
    if (item !== undefined) (next as Record<string, unknown>)[key] = item;
  }
  return next;
}

function replaceAt<T>(list: readonly T[], index: number, value: T): T[] {
  const next = list.slice();
  next[index] = value;
  return next;
}

function insertAt<T>(list: readonly T[], index: number, value: T, what: string): T[] {
  requireIndex(index, list.length, what);
  return [...list.slice(0, index), value, ...list.slice(index)];
}

function moveTo<T>(list: readonly T[], from: number, to: number, what: string): T[] {
  const next = list.slice();
  const [value] = next.splice(from, 1);
  requireIndex(to, next.length, what);
  next.splice(to, 0, value!);
  return next;
}

function removeAt<T>(list: readonly T[], index: number): T[] {
  return [...list.slice(0, index), ...list.slice(index + 1)];
}

function requireIndex(index: number, length: number, what: string): void {
  if (!Number.isInteger(index) || index < 0 || index > length) {
    throw new ScriptEditError([`There is nothing at position ${index + 1} for a ${what}`]);
  }
}

function requireCard(script: Script, cardId: string): { card: ScriptCard; cardIndex: number } {
  const cardIndex = script.cards.findIndex((card) => card.id === cardId);
  if (cardIndex < 0) throw new ScriptEditError(['That card is no longer in the script']);
  return { card: script.cards[cardIndex]!, cardIndex };
}

function requireLine(script: Script, lineId: string): { card: ScriptCard; cardIndex: number; lineIndex: number } {
  for (const [cardIndex, card] of script.cards.entries()) {
    const lineIndex = card.lines.findIndex((line) => line.id === lineId);
    if (lineIndex >= 0) return { card, cardIndex, lineIndex };
  }
  throw new ScriptEditError(['That line is no longer in the script']);
}

function requirePickup(script: Script, pickupId: string): { pickup: ScriptPickup; index: number } {
  const index = script.pickups.findIndex((pickup) => pickup.id === pickupId);
  if (index < 0) throw new ScriptEditError(['That pickup is no longer in the script']);
  return { pickup: script.pickups[index]!, index };
}

function secondsProblem(value: number | null, what: string, max: number): string | null {
  if (value === null) return null;
  if (!Number.isFinite(value) || value < 0 || value > max) {
    return `${what} is ${value} seconds, outside the 0 to ${max} a card allows`;
  }
  return null;
}

function visualProblems(visual: ScriptVisual, what: string): string[] {
  const given = [visual.media, visual.from, visual.to].filter((part) => part !== null && part !== undefined);
  if (given.length === 0) return [];
  if (given.length < 3) return [`${what} must give a file, a start and an end together, or none of them`];
  const problems: string[] = [];
  if (!(visual.from! < visual.to!)) problems.push(`${what} starts at ${visual.from} and ends at ${visual.to}, so it shows nothing`);
  if (visual.from! < 0 || visual.to! > MAX_VISUAL_SECONDS) {
    problems.push(`${what} sits outside the 0 to ${MAX_VISUAL_SECONDS} seconds a card can hold`);
  }
  return problems;
}
