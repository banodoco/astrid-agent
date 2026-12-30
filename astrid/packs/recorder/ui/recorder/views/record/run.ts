/**
 * What a recording is going to read, worked out from a script, and the plain
 * words that describe takes afterwards. Nothing here touches a device or a clock.
 *
 * A **run** is the frozen reading list: the cards (or pickups) to be read in
 * order, exactly as the stored script had them when recording was asked for.
 * Everything shown while recording comes from the run, never from the live
 * script, so an edit made elsewhere in the meantime cannot change the words in
 * front of the reader or what the take says was read.
 */
import { AUDIO_BITS_PER_SECOND, VIDEO_BITS_PER_SECOND, type CaptureKind } from '../../audioSettings';
import { MIN_FREE_BYTES, type LocalTake, type TakeFreeSpace, type TakePrompt } from '../../localTakes';
import { openPickups, readPickup } from '../../pickups';
import type { Script, ScriptCard } from '../../script';
import { freezePrompt } from '../../takes';
import { VOICE_FORMAT } from '../../voiceCapture';

/** What a take covers: all of the script, from a card onward, one card, or the open pickups. */
export type ScopeKind = 'whole' | 'from' | 'only' | 'pickups';

export interface ScopeChoice {
  readonly kind: ScopeKind;
  /** The card `from` and `only` start at. */
  readonly cardId: string | null;
}

/** One thing to read: a card, or one pickup. */
export interface RunCard {
  /** The id of the take's prompt for this card, which the engine's card marks are named by. */
  readonly promptId: string;
  readonly label: string;
  readonly title: string;
  /** Where a pickup's words come from, e.g. `Card 4 — The lighting desk`. */
  readonly where: string | null;
  readonly lines: readonly { readonly label: string; readonly text: string }[];
  readonly points: readonly { readonly id: string; readonly text: string }[];
  readonly direction: string | null;
  readonly target: number | null;
  /** The pickup this reads, or `null` for a card. */
  readonly pickupId: string | null;
  readonly pickupTitle: string | null;
}

export interface Run {
  readonly kind: ScopeKind;
  readonly capture: CaptureKind;
  readonly scriptId: string;
  readonly scriptVersion: number;
  readonly scriptTitle: string;
  readonly cards: readonly RunCard[];
  /** The exact words, as the take will keep them. */
  readonly prompts: readonly TakePrompt[];
}

/** The cards a card choice reaches, empty ones included. */
function reached(script: Script, choice: ScopeChoice): readonly ScriptCard[] {
  if (choice.kind === 'whole') return script.cards;
  const at = script.cards.findIndex((card) => card.id === choice.cardId);
  if (at < 0) return [];
  return choice.kind === 'only' ? [script.cards[at]!] : script.cards.slice(at);
}

/** The cards a card choice reads: a card with no lines has nothing to say. */
function cardsFor(script: Script, choice: ScopeChoice): readonly ScriptCard[] {
  return reached(script, choice).filter((card) => card.lines.length > 0);
}

/** How many cards a choice would read, and why not when it would read none. */
export function scopeSummary(
  script: Script,
  choice: ScopeChoice,
): { readonly count: number; readonly skipped: number; readonly reason: string | null } {
  if (choice.kind === 'pickups') {
    const count = openPickups(script).filter((pickup) => readPickup(script, pickup.id)?.ready === true).length;
    return {
      count,
      skipped: 0,
      reason: count === 0 ? 'There are no open pickups to record. Make one from a line in Script.' : null,
    };
  }
  const count = cardsFor(script, choice).length;
  const skipped = reached(script, choice).length - count;
  if (count > 0) return { count, skipped, reason: null };
  return {
    count,
    skipped,
    reason:
      script.cards.length === 0
        ? 'There is nothing to record yet: the script has no cards. Paste it into Script, or ask your agent to write it.'
        : 'There is nothing to read here: these cards have no lines. Write them in Script first.',
  };
}

/**
 * The run for a choice, from the stored script. `null` when there is nothing to
 * read, which {@link scopeSummary} has already explained.
 */
export function buildRun(
  script: Script,
  choice: ScopeChoice,
  saved: { readonly documentId: string; readonly version: number },
  capture: CaptureKind,
): Run | null {
  const cards: RunCard[] = [];
  const prompts: TakePrompt[] = [];
  const base = { kind: choice.kind, capture, scriptId: saved.documentId, scriptVersion: saved.version, scriptTitle: script.title };

  if (choice.kind === 'pickups') {
    for (const pickup of openPickups(script)) {
      const read = readPickup(script, pickup.id);
      if (read === undefined || !read.ready) continue;
      const id = `prompt-${prompts.length + 1}`;
      prompts.push({
        id,
        card_id: read.card.id,
        pickup_id: pickup.id,
        lines: [{ id: read.line.id, label: read.line.label, text: read.text }],
        points: read.points.map((point) => ({ id: point.id, text: point.text, emphasis: point.emphasis })),
      });
      cards.push({
        promptId: id,
        label: read.line.label,
        title: read.title,
        where: `Card ${read.card.label}${read.card.title === '' ? '' : ` — ${read.card.title}`}`,
        lines: [{ label: read.line.label, text: read.text }],
        points: read.points.map((point) => ({ id: point.id, text: point.text })),
        direction: read.direction,
        target: read.target_seconds,
        pickupId: pickup.id,
        pickupTitle: read.title,
      });
    }
  } else {
    for (const card of cardsFor(script, choice)) {
      const prompt = freezePrompt(script, { id: `prompt-${prompts.length + 1}`, card_id: card.id });
      prompts.push(prompt);
      cards.push({
        promptId: prompt.id,
        label: card.label,
        title: card.title,
        where: null,
        lines: prompt.lines.map((line) => ({ label: line.label, text: line.text })),
        points: prompt.points.map((point) => ({ id: point.id, text: point.text })),
        direction: card.direction,
        target: card.target_seconds,
        pickupId: null,
        pickupTitle: null,
      });
    }
  }
  return cards.length === 0 ? null : { ...base, cards, prompts };
}

// ------------------------------------------------------------------- space

const CAMERA_BYTES_PER_MINUTE = ((VIDEO_BITS_PER_SECOND + AUDIO_BITS_PER_SECOND) / 8) * 60;
const VOICE_BYTES_PER_MINUTE = (VOICE_FORMAT.rate * (VOICE_FORMAT.bits / 8)) * 60;

/** Roughly how many minutes still fit, or `null` when the browser will not say how much room there is. */
export function minutesThatFit(space: TakeFreeSpace | null, capture: CaptureKind): number | null {
  if (space === null) return null;
  const perMinute = capture === 'camera' ? CAMERA_BYTES_PER_MINUTE : VOICE_BYTES_PER_MINUTE;
  return Math.max(0, Math.floor((space.free_bytes - MIN_FREE_BYTES) / perMinute));
}

/** Below this many minutes the room left is called low. */
export const LOW_MINUTES = 20;

// ------------------------------------------------------------------- takes

/** The first moment of a take, in words: `Dec 30, 12:04 PM`. */
export function when(iso: string): string {
  const date = new Date(iso);
  if (!Number.isFinite(date.getTime())) return iso;
  return date.toLocaleString([], { month: 'short', day: 'numeric', hour: 'numeric', minute: '2-digit' });
}

/** What a prompt was, by the names a person knows it by: `Card 4`, `Pickup of line 4b`. */
export function visitName(prompt: TakePrompt, script: Script | null): string {
  if (prompt.pickup_id !== null) {
    const line = prompt.lines[0];
    return line === undefined ? 'Pickup' : `Pickup of line ${line.label}`;
  }
  const card = script?.cards.find((candidate) => candidate.id === prompt.card_id);
  if (card !== undefined) return card.label === '' ? 'A card' : `Card ${card.label}`;
  const first = prompt.lines[0];
  return first === undefined ? 'A card' : `Line ${first.label}`;
}

/** Which cards or pickups a take covers, in a few words. */
export function coverage(take: Pick<LocalTake, 'prompts'>, script: Script | null): string {
  const prompts = take.prompts;
  if (prompts.length === 0) return 'No cards';
  const pickups = prompts.filter((prompt) => prompt.pickup_id !== null);
  if (pickups.length > 0) {
    const names = pickups.map((prompt) => visitName(prompt, script));
    return pickups.length === 1 ? names[0]! : `${pickups.length} pickups`;
  }
  if (script !== null && script.cards.length > 0 && prompts.length === script.cards.filter((card) => card.lines.length > 0).length) {
    return 'The whole script';
  }
  const first = visitName(prompts[0]!, script);
  const last = visitName(prompts[prompts.length - 1]!, script);
  if (prompts.length === 1) return first;
  return script?.cards.some((card) => card.id === prompts[0]!.card_id) === true
    ? `${first.replace(/^Card /, 'Cards ')} to ${last.replace(/^Card /, '')}`
    : `${first} to ${last.replace(/^Line /, '')}`;
}

/** Seconds as `m:ss`, or `—` when the length is not known. */
export function length(seconds: number | null): string {
  if (seconds === null) return '—';
  const whole = Math.max(0, Math.round(seconds));
  return `${Math.floor(whole / 60)}:${String(whole % 60).padStart(2, '0')}`;
}

/** A file name for a download: the script, then the moment, then what the browser calls the format. */
export function fileName(take: LocalTake, scriptTitle: string, mime: string): string {
  const slug = scriptTitle
    .toLowerCase()
    .replace(/[^a-z0-9]+/g, '-')
    .replace(/^-+|-+$/g, '');
  const stamp = take.started_at.replace(/[-:]/g, '').replace(/\..*$/, '').replace('T', '-').slice(0, 13);
  const kind = mime.includes('mp4') ? 'mp4' : mime.includes('webm') ? 'webm' : 'wav';
  return `${slug === '' ? 'take' : slug}-${stamp}.${kind}`;
}
