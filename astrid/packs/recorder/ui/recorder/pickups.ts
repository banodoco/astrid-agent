/**
 * Pickups: one alternative read of one line, and what to show for it.
 *
 * A pickup is made from a line, or from a card (which anchors the card's first
 * line, because a pickup replaces one line and never a card). Its replacement
 * words, points, direction and seconds are its own: `null` means "as the card
 * says", so the line and the card are never touched and later edits to them are
 * what a pickup without an override reads. That is also why a pickup keeps its
 * own copy of the card's title when it is made: renaming the card afterwards
 * changes the script, not what the creator already asked to re-record.
 *
 * Ids are minted once and never derived from a position, so editing, moving or
 * re-saving a script cannot change which line a pickup replaces. The one path
 * that could leave a pickup behind — deleting its line — is refused by
 * `script.ts`; {@link readPickup} still reads such a pickup (a document written
 * by hand, or one that failed the pack's own rules) and says plainly that its
 * line is gone, keeping whatever words the pickup does have.
 */

import {
  MAX_TARGET_SECONDS,
  ScriptEditError,
  newId,
  setPickupStatus,
  type PickupStatus,
  type Script,
  type ScriptCard,
  type ScriptLine,
  type ScriptPickup,
  type ScriptPoint,
} from './script';

/**
 * What a new pickup says. Everything but the title is optional: what is left out
 * is `null`, which reads as the card's own words, points, direction and seconds.
 * Points arrive as words, because a pasted or typed point has no emphasis.
 */
export interface PickupDraft {
  readonly title?: string;
  /** The words to read instead of the line's own. */
  readonly text_override?: string | null;
  /** The points to land instead of the card's; `[]` means none at all. */
  readonly points?: readonly string[] | null;
  readonly direction?: string | null;
  readonly target_seconds?: number | null;
}

/** A pickup and everything a reader needs to know about it. */
export type PickupRead = PickupReady | PickupGone;

/** A pickup whose line is in the script: what to read and what to land. */
export interface PickupReady {
  readonly ready: true;
  readonly pickup: ScriptPickup;
  readonly status: PickupStatus;
  /** The pickup's own title, or the card's when it has none. */
  readonly title: string;
  readonly card: ScriptCard;
  readonly line: ScriptLine;
  /** The words to read: the pickup's override, or the line's own. */
  readonly text: string;
  /** `true` when `text` is the pickup's own words rather than the line's. */
  readonly overridden: boolean;
  /** The pickup's own points, or the card's. */
  readonly points: readonly ScriptPoint[];
  readonly direction: string | null;
  readonly target_seconds: number | null;
}

/** A pickup whose line, and so its card, is no longer in the script. */
export interface PickupGone {
  readonly ready: false;
  readonly pickup: ScriptPickup;
  readonly status: PickupStatus;
  readonly title: string;
  /** The pickup's own words, when it has any; there is no line left to fall back to. */
  readonly text: string;
  /** What is missing, in words for the person reading it. */
  readonly reason: string;
}

/**
 * A new pickup replacing `lineId`. Its title is the card's unless one is given,
 * and it starts `open`: recording an attempt never closes a pickup, only
 * {@link markPickupRecorded} or {@link dismissPickup} do, and {@link reopenPickup}
 * reverses either.
 *
 * Throws {@link ScriptEditError} when the script has no such line.
 */
export function pickupFromLine(script: Script, lineId: string, draft: PickupDraft = {}): ScriptPickup {
  for (const card of script.cards) {
    if (card.lines.some((line) => line.id === lineId)) return newPickup(card, lineId, draft);
  }
  throw new ScriptEditError([`line "${lineId}" is not in this script`]);
}

/**
 * A new pickup for `cardId`, anchored on the card's first line. Throws
 * {@link ScriptEditError} when the script has no such card, or when the card has
 * no line for a pickup to replace.
 */
export function pickupFromCard(script: Script, cardId: string, draft: PickupDraft = {}): ScriptPickup {
  const card = script.cards.find((candidate) => candidate.id === cardId);
  if (!card) throw new ScriptEditError([`card "${cardId}" is not in this script`]);
  const line = card.lines[0];
  if (!line) throw new ScriptEditError([`card "${cardId}" has no line for a pickup to replace`]);
  return newPickup(card, line.id, draft);
}

/**
 * What to show for a pickup: its own words or the line's, the points and
 * direction it asks for or the card's, and a plain statement when the line it
 * replaces is not in this script. `undefined` means there is no such pickup.
 */
export function readPickup(script: Script, pickupId: string): PickupRead | undefined {
  const pickup = script.pickups.find((candidate) => candidate.id === pickupId);
  if (!pickup) return undefined;
  const card = script.cards.find((candidate) =>
    candidate.lines.some((line) => line.id === pickup.line_id),
  );
  const line = card?.lines.find((candidate) => candidate.id === pickup.line_id);
  if (!card || !line) {
    return {
      ready: false,
      pickup,
      status: pickup.status,
      title: pickup.title,
      text: pickup.text_override ?? '',
      reason: `line "${pickup.line_id}" is not in this script, so this pickup has nothing to replace`,
    };
  }
  return {
    ready: true,
    pickup,
    status: pickup.status,
    title: pickup.title === '' ? card.title : pickup.title,
    card,
    line,
    text: pickup.text_override ?? line.text,
    overridden: pickup.text_override !== null,
    points: pickup.points ?? card.points,
    direction: pickup.direction ?? card.direction,
    target_seconds: pickup.target_seconds ?? card.target_seconds,
  };
}

/**
 * Every pickup, in the order its line is read: card by card, line by line, and in
 * the pickup list's own order where several replace the same line. A pickup whose
 * line is gone has no place in that order and comes last.
 */
export function pickupsInScriptOrder(script: Script): readonly ScriptPickup[] {
  const position = new Map<string, number>();
  for (const card of script.cards) {
    for (const line of card.lines) position.set(line.id, position.size);
  }
  return script.pickups
    .map((pickup, index) => ({
      pickup,
      index,
      at: position.get(pickup.line_id) ?? Number.MAX_SAFE_INTEGER,
    }))
    .sort((left, right) => left.at - right.at || left.index - right.index)
    .map((entry) => entry.pickup);
}

/** The open pickups, in the order their lines are read. */
export function openPickups(script: Script): readonly ScriptPickup[] {
  return pickupsInScriptOrder(script).filter((pickup) => pickup.status === 'open');
}

/** A pickup read and done, whether or not the attempt in between worked. */
export function markPickupRecorded(script: Script, pickupId: string): Script {
  return setPickupStatus(script, pickupId, 'recorded');
}

/** A pickup to read again, whatever it was before. */
export function reopenPickup(script: Script, pickupId: string): Script {
  return setPickupStatus(script, pickupId, 'open');
}

/** A pickup not to read, kept rather than deleted so the decision can be undone. */
export function dismissPickup(script: Script, pickupId: string): Script {
  return setPickupStatus(script, pickupId, 'dismissed');
}

function newPickup(card: ScriptCard, lineId: string, draft: PickupDraft): ScriptPickup {
  const seconds = draft.target_seconds ?? null;
  if (seconds !== null && (!Number.isFinite(seconds) || seconds < 0 || seconds > MAX_TARGET_SECONDS)) {
    throw new ScriptEditError([`target_seconds must be between 0 and ${MAX_TARGET_SECONDS} seconds`]);
  }
  const points = draft.points ?? null;
  return {
    id: newId('pickup'),
    line_id: lineId,
    title: draft.title ?? card.title,
    text_override: draft.text_override ?? null,
    points: points === null ? null : points.map((text) => ({ id: newId('point'), text, emphasis: null })),
    direction: draft.direction ?? null,
    target_seconds: seconds,
    status: 'open',
  };
}
