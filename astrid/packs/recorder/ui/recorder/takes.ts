/**
 * The Recorder's takes: one recording of a script, what it keeps, and how it is
 * stored.
 *
 * A take is the second of the pack's two documents (`recorder.script` is the
 * other), so saving one can never clash with an edit to the script it was read
 * from. It keeps three things apart:
 *
 * - **the words shown**, copied into its prompts when a visit is frozen. Reading
 *   a take never re-reads the script, so a later edit, a moved card or a deleted
 *   pickup cannot change what a saved take says was read.
 * - **the marks**, seconds in the take's own media, one per card visit that was
 *   captured. The recorder knows when a card was shown, not when a line was
 *   spoken, so a mark is an approximation the pack never pretends is otherwise.
 * - **the media**, referenced by identity. The same reference is what a timeline
 *   clip carries under `app.recorder`; the words and the bytes stay in the take.
 *
 * Storage is the editor's own project documents: `ctx.creative.documents` on the
 * panel side and the CLI/MCP document commands on the agent side. Nothing here
 * holds state between calls, so the panel and the agent write the same records in
 * either order. A create is idempotent by the caller's own document id: the same
 * take is success, and a different take under that id is a refusal that names
 * every field that differs, with the stored copy left exactly as it is.
 *
 * The schema check is a parameter: the panel passes the host's compiled check for
 * `schemas/take.v1.json` (the App's `createDocumentSchemaChecker(...).check`).
 * This module adds the rules the schema cannot express (`takeProblems`) and
 * refuses an unknown version before either.
 */

import type { CreativeProjectDocument, ProjectDocumentSurface } from '@astrid/editor-sdk';
import { locateItem, nameOfItem, type Script, type ScriptRef } from './script';

/** The format key is `take`, so the kind is `recorder.take`. */
export const TAKE_KIND = 'recorder.take';
export const TAKE_FORMAT_VERSION = 1;
/** Content marker: `<pack_id>.<format>/v<format_version>`, exactly as pack.yaml declares it. */
export const TAKE_MARKER = 'recorder.take/v1';

/** The one value a take records where the browser reported nothing. */
export const UNAVAILABLE = 'unavailable';
export type Unavailable = typeof UNAVAILABLE;
/** A value the browser reported, or `unavailable` when it reported none. */
export type Reported<T> = T | Unavailable;

/** The two kinds of take this pack records. Camera takes ask for 256 kbps of audio. */
export type CaptureKind = 'camera' | 'voice';
/** `partial` when the capture stopped early and kept what had been written. */
export type TakeCompletion = 'complete' | 'partial';

/** One line of a card, exactly as the script had it when capture started. */
export interface TakeLine {
  readonly id: string;
  readonly label: string;
  readonly text: string;
}

/** One point to land, exactly as the card or pickup had it. */
export interface TakePoint {
  readonly id: string;
  readonly text: string;
  readonly emphasis: string | null;
}

/** One card visit: the exact words and points shown, copied before the first byte. */
export interface TakePrompt {
  /** The id of this visit, shared with the visit's mark. */
  readonly id: string;
  readonly card_id: string;
  /** The pickup this visit read, or `null` for the card as written. */
  readonly pickup_id: string | null;
  readonly lines: readonly TakeLine[];
  readonly points: readonly TakePoint[];
}

/** A span of the take's own media, in seconds, that one card visit covers. */
export interface TakeMark {
  readonly id: string;
  readonly prompt_id: string;
  readonly start: number;
  readonly end: number;
}

/**
 * What the take asked of the microphone and what the browser reported it wrote.
 * RP-5's own report is the source of these values; a value the browser never
 * reported is {@link UNAVAILABLE}, never the value that was asked for.
 */
export interface TakeAudio {
  /** The audio bit rate the capture asked for, e.g. 256000, or `unavailable` for a take that asked none. */
  readonly requested_bits_per_second: Reported<number>;
  readonly reported_bits_per_second: Reported<number>;
  readonly sample_rate: Reported<number>;
}

/**
 * The gallery generation that holds the take's media: the one an import made, or the one an
 * agent made the take from. With `media` it is everything the timeline needs to place the
 * take, so a take is placeable for as long as the project keeps that generation.
 */
export interface TakeGeneration {
  readonly kind: 'generation';
  readonly id: string;
  readonly variant: string | null;
}

/** One take, whole: the stored document's content. */
export interface Take {
  readonly schema: typeof TAKE_MARKER;
  /** The script this take was read from; a take is never a copy of it. */
  readonly subject: ScriptRef;
  /** The version of that script when the words below were copied. */
  readonly script_version: number;
  readonly recorded_at: string;
  readonly capture: CaptureKind;
  readonly completion: TakeCompletion;
  /** The bytes the take was imported as, identified by their digest. */
  readonly media: ScriptRef;
  readonly generation: TakeGeneration | null;
  readonly duration_seconds: number;
  readonly audio: TakeAudio;
  readonly prompts: readonly TakePrompt[];
  readonly marks: readonly TakeMark[];
  /** Why a partial take stopped early, in the words the panel showed. Absent when it did not. */
  readonly partial_reason?: string;
  /** Why the card marks could not be matched to the recording, when they could not. Absent otherwise. */
  readonly cards_note?: string;
  readonly archived_at: string | null;
}

/** Which card visit to freeze: the id the visit is known by, the card, and the pickup it reads. */
export interface TakeVisit {
  /** Minted by the caller before the visit starts, so the mark can carry the same id. */
  readonly id: string;
  readonly card_id: string;
  readonly pickup_id?: string | null;
}

/** A freeze, or a write, this pack will not make, with the reasons. */
export class TakeError extends Error {
  readonly problems: readonly string[];

  constructor(problems: readonly string[]) {
    super(problems.join('; '));
    this.name = 'TakeError';
    this.problems = problems;
  }
}

/**
 * The words and points of one card visit, copied now.
 *
 * This is the only place a take's words come from. What is copied is what the
 * take keeps: {@link takeProblems} never reads a script, so editing the card,
 * moving it or deleting it afterwards cannot change what a saved take says was
 * read. A pickup on this visit replaces its own line's words and the card's
 * points, exactly as the panel shows it; a pickup that reads another card is
 * refused rather than copied onto the wrong one.
 */
export function freezePrompt(script: Script, visit: TakeVisit): TakePrompt {
  const card = cardOf(script, visit.card_id);
  if (!card) {
    throw new TakeError([`${nameOfItem(script, visit.card_id)} is no longer in the script, so there is nothing to freeze`]);
  }
  if (card.lines.length === 0) {
    throw new TakeError([`${nameOfItem(script, card.id)} has no lines, so a take of it would show nothing`]);
  }
  const pickup = visit.pickup_id ? pickupOf(script, visit.pickup_id) : undefined;
  if (visit.pickup_id && !pickup) {
    throw new TakeError([`${nameOfItem(script, visit.pickup_id)} is no longer in the script, so this visit cannot read it`]);
  }
  const holds = pickup ? locateItem(script, pickup.line_id) : undefined;
  if (pickup && (holds?.kind !== 'line' || holds.parentId !== card.id)) {
    throw new TakeError([
      `${nameOfItem(script, pickup.id)} replaces a line of another card, so it cannot be read as ${nameOfItem(script, card.id)}`,
    ]);
  }
  return {
    id: visit.id,
    card_id: card.id,
    pickup_id: pickup ? pickup.id : null,
    lines: card.lines.map((line) => ({
      id: line.id,
      label: line.label,
      text: pickup && pickup.line_id === line.id && pickup.text_override !== null ? pickup.text_override : line.text,
    })),
    points: (pickup?.points ?? card.points).map((point) => ({
      id: point.id,
      text: point.text,
      emphasis: point.emphasis,
    })),
  };
}

/** What one recording was, as the engine and the browser reported it. */
export interface TakeRecording {
  /** The `recorder.script` document the words were frozen from. */
  readonly scriptId: string;
  /** The script's version when the words were copied. */
  readonly scriptVersion: number;
  readonly recordedAt: string;
  readonly capture: CaptureKind;
  readonly completion: TakeCompletion;
  readonly media: ScriptRef;
  readonly generation?: TakeGeneration | null;
  readonly durationSeconds: number;
  readonly audio: TakeAudio;
  /** Why the take stopped early, kept with a partial take. */
  readonly partialReason?: string | null;
  /** Why the cards could not be matched to the recording, kept with a take that has no marks. */
  readonly cardsNote?: string | null;
}

/**
 * The take one recording and its frozen visits make. Nothing is checked here:
 * {@link takeDocumentProblems} is what a caller runs before storing one, so a
 * refusal always comes with reasons rather than an exception.
 */
export function buildTake(
  recording: TakeRecording,
  prompts: readonly TakePrompt[],
  marks: readonly TakeMark[],
): Take {
  return {
    schema: TAKE_MARKER,
    subject: { kind: 'record', id: recording.scriptId },
    script_version: recording.scriptVersion,
    recorded_at: recording.recordedAt,
    capture: recording.capture,
    completion: recording.completion,
    media: recording.media,
    generation: recording.generation ?? null,
    duration_seconds: recording.durationSeconds,
    audio: recording.audio,
    prompts,
    marks,
    ...(recording.partialReason ? { partial_reason: recording.partialReason } : {}),
    ...(recording.cardsNote ? { cards_note: recording.cardsNote } : {}),
    archived_at: null,
  };
}

/**
 * The rules the schema cannot express. Empty means the take keeps the pack's own
 * promises; the schema check runs beside this one.
 *
 * Two of a take's rules are in the schema, because JSON Schema can say them: a
 * take keeps at least one prompt, and every prompt shows at least one line
 * (`minItems`). Everything here is about items naming each other and about the
 * range of a number. Nothing here reads a script: a take's words are its own
 * copy, so these checks cannot be made to depend on a script that has moved on.
 *
 * Every reason is a sentence about items by the names a person sees — the card a
 * visit showed — never a field path: these are read in the panel.
 */
export function takeProblems(take: Take): string[] {
  const problems: string[] = [];
  // A visit and a mark are each known by one id, across the whole take.
  const named = new Map<string, string>();
  const claimIn = (ids: Map<string, string>, id: string, name: string): void => {
    const first = ids.get(id);
    if (first) problems.push(`${name} is recorded as the same item as ${first}, so the take cannot be read safely`);
    else ids.set(id, name);
  };
  const claim = (id: string, name: string): void => claimIn(named, id, name);

  const promptsById = new Map<string, TakePrompt>();
  for (const prompt of take.prompts) {
    const name = `The visit to card ${prompt.card_id}`;
    claim(prompt.id, name);
    // Lines and points keep the ids the script gave them, so two visits to one card, or two
    // pickups on one card or one line, carry the same ones. Within a visit they are unique.
    const inside = new Map<string, string>();
    for (const line of prompt.lines) claimIn(inside, line.id, `A line of ${name}`);
    for (const point of prompt.points) claimIn(inside, point.id, `A point of ${name}`);
    promptsById.set(prompt.id, prompt);
  }

  const length = take.duration_seconds;
  const lastsAWhile = Number.isFinite(length) && length > 0;
  if (!lastsAWhile) problems.push(`The take says it lasted ${length} seconds, so nothing can be placed from it`);
  if (!Number.isInteger(take.script_version) || take.script_version < 1) {
    problems.push(`The take says it was read from script version ${take.script_version}`);
  }
  if (!Number.isFinite(Date.parse(take.recorded_at))) {
    problems.push(`The take was recorded at ${short(take.recorded_at)}, which is not a time takes can be ordered by`);
  }
  problems.push(...audioProblems(take.audio));

  let before: TakeMark | undefined;
  for (const mark of take.marks) {
    const visit = promptsById.get(mark.prompt_id);
    const name = visit ? `The mark on card ${visit.card_id}` : `The mark "${mark.id}"`;
    claim(mark.id, name);
    if (!visit) problems.push(`${name} names prompt "${mark.prompt_id}", which the take does not have`);
    if (!Number.isFinite(mark.start) || !Number.isFinite(mark.end)) {
      problems.push(`${name} runs from ${mark.start} to ${mark.end} seconds, which is not a span of time`);
    } else if (mark.start < 0) {
      problems.push(`${name} starts at ${mark.start} seconds, before the take does`);
    } else if (lastsAWhile && mark.end > length) {
      problems.push(`${name} ends at ${mark.end} seconds, after the take's own ${length} seconds`);
    } else if (mark.start >= mark.end) {
      problems.push(`${name} ends at ${mark.end} seconds, at or before its own start of ${mark.start}`);
    }
    if (before && before.end > mark.start) {
      problems.push(`${name} starts at ${mark.start} seconds, before the mark before it ends at ${before.end} seconds`);
    }
    before = mark;
  }

  return problems;
}

/** The schema check, the content marker, and the rules the schema cannot express. */
export function takeDocumentProblems(content: unknown, check: TakeSchemaCheck): readonly string[] {
  if (typeof content !== 'object' || content === null || Array.isArray(content)) {
    return ['the take is not a JSON object'];
  }
  const document = content as { schema?: unknown };
  if (document.schema !== TAKE_MARKER) {
    const said =
      typeof document.schema === 'string'
        ? `"${document.schema}"`
        : document.schema === undefined
          ? 'no content marker'
          : JSON.stringify(document.schema);
    return [`the take says ${said} where this pack writes "${TAKE_MARKER}"`];
  }
  // The schema check owns the document's shape: the pack's own checks read the
  // take as a take, so they run only once the shape is admitted.
  const issues = check(content).map((issue) => `${issue.path || '<document>'}: ${issue.message}`);
  if (issues.length > 0) return issues;
  return takeProblems(content as Take);
}

/**
 * The reference a timeline clip keeps to the take it was cut from. `take_id` is
 * the take document's id; `mark_id` is one of its marks, and is left out for a
 * clip that carries the whole take.
 */
export interface ClipTakeRef {
  readonly take_id: string;
  readonly mark_id?: string;
}

/** What a clip's own `app` namespace carries for the Recorder. */
export interface ClipAppRecorder {
  readonly recorder: ClipTakeRef;
}

/**
 * The `app` payload a clip carries back to its take, matching how the editor
 * already namespaces clip app data (`app.astrid`, `app.canonical`,
 * `app.visualSeamContract`): one key per writer, under the clip's own `app`.
 * Nothing else about the take is copied onto the clip.
 */
export function clipAppRecorder(takeDocumentId: string, markId?: string): ClipAppRecorder {
  return {
    recorder: markId === undefined ? { take_id: takeDocumentId } : { take_id: takeDocumentId, mark_id: markId },
  };
}

/** The four document calls this pack makes for takes; `ctx.creative.documents` fits without a cast. */
export type TakeDocuments = Pick<ProjectDocumentSurface, 'list' | 'get' | 'create' | 'update'>;

/** One page of the runtime's document list, and the size it defaults to. */
export const TAKE_PAGE_LIMIT = 50;

/** How many times archiving a take follows a moving document before it gives up and writes nothing. */
export const MAX_TAKE_ATTEMPTS = 3;

/** How many field paths one refusal names before it says how many are left. */
export const MAX_TAKE_DIFFERENCES = 6;

/** One reason a document is not a valid take, as the host's schema check reports it. */
export interface TakeCheckIssue {
  readonly path: string;
  readonly message: string;
}

/** The host's compiled check for `schemas/take.v1.json`: every problem, or none. */
export type TakeSchemaCheck = (content: unknown) => readonly TakeCheckIssue[];

/** A take, at the version it was read or written. */
export interface TakeRecord {
  readonly documentId: string;
  readonly version: number;
  readonly take: Take;
  readonly updatedAt: string;
}

/** A take without its document identity, for reporting what changed. */
export interface TakeVersioned {
  readonly version: number;
  readonly take: Take;
}

/** What a take list shows without opening every document. */
export interface TakeSummary {
  readonly documentId: string;
  readonly version: number;
  /** When this take was recorded, or `''` for a document that does not say. */
  readonly recordedAt: string;
  readonly archivedAt: string | null;
  readonly updatedAt: string;
}

export type TakeRead =
  | { readonly status: 'loaded'; readonly record: TakeRecord }
  | { readonly status: 'refused'; readonly problems: readonly string[] };

export type TakeCreate =
  | {
      readonly status: 'saved';
      readonly record: TakeRecord;
      /** True when this exact take was already stored under that id, so nothing was written. */
      readonly already: boolean;
    }
  | { readonly status: 'refused'; readonly problems: readonly string[] };

export type TakeSave =
  | { readonly status: 'saved'; readonly record: TakeRecord }
  | {
      readonly status: 'conflict';
      /** What is stored now, at its own version. Nothing was written. */
      readonly theirs: TakeVersioned;
      readonly problems: readonly string[];
    }
  | { readonly status: 'refused'; readonly problems: readonly string[] };

/**
 * Every take of one script in the project, page by page, in the order the
 * runtime returns them.
 *
 * A take is attributed by its own subject, so a document whose content cannot be
 * read as a take of this pack is left out rather than failing the list:
 * `readTake` refuses that one, and says what is wrong with it.
 */
export async function listTakes(documents: TakeDocuments, scriptDocumentId: string): Promise<TakeSummary[]> {
  const summaries: TakeSummary[] = [];
  const cursors = new Set<string>();
  let cursor: string | undefined;
  do {
    const page = await documents.list(TAKE_KIND, { cursor, limit: TAKE_PAGE_LIMIT });
    for (const document of page.items) {
      const content = document.content as { subject?: { kind?: unknown; id?: unknown } } | null;
      const subject = content?.subject;
      if (!subject || subject.kind !== 'record' || subject.id !== scriptDocumentId) continue;
      const fields = content as Partial<Take>;
      summaries.push({
        documentId: document.document_id,
        version: document.version,
        recordedAt: typeof fields.recorded_at === 'string' ? fields.recorded_at : '',
        archivedAt: typeof fields.archived_at === 'string' ? fields.archived_at : null,
        updatedAt: document.updated_at,
      });
    }
    cursor = page.next_cursor ?? undefined;
    if (cursor === undefined) break;
    if (cursors.has(cursor)) throw new Error('the take list repeated a cursor');
    cursors.add(cursor);
  } while (true);
  return summaries;
}

/**
 * Read one take. A document of another version, or one the schema check refuses,
 * comes back as `refused` with the reasons; it is never rewritten.
 */
export async function readTake(
  documents: TakeDocuments,
  documentId: string,
  check: TakeSchemaCheck,
): Promise<TakeRead> {
  const document = await readDocument(documents, documentId);
  if (!document) return { status: 'refused', problems: [`take "${documentId}" is not in this project`] };
  const problems = takeDocumentProblems(document.content, check);
  if (problems.length > 0) return { status: 'refused', problems };
  return { status: 'loaded', record: recordOf(document) };
}

/**
 * Create one take under the id the caller gives it, and read it back.
 *
 * The id is the caller's, so a retry after a crash reuses it instead of adding
 * the video twice. A taken id is not a failure by itself: the stored document is
 * read and compared, and the same take is reported as saved with
 * `already: true`. A different take under that id is refused, with every field
 * that differs, and the stored document is left alone — the caller keeps its own
 * copy to decide with. A take the check refuses is never written at all.
 */
export async function createTake(
  documents: TakeDocuments,
  take: Take,
  check: TakeSchemaCheck,
  documentId: string,
): Promise<TakeCreate> {
  const problems = takeDocumentProblems(take, check);
  if (problems.length > 0) return { status: 'refused', problems };

  try {
    const written = await documents.create(TAKE_KIND, take, documentId);
    return { status: 'saved', record: recordOf(written), already: false };
  } catch (error) {
    if (statusOf(error) !== 409) throw error;
  }

  const stored = await readTake(documents, documentId, check);
  if (stored.status === 'refused') return stored;
  if (sameTake(stored.record.take, take)) return { status: 'saved', record: stored.record, already: true };
  return { status: 'refused', problems: differences(take, stored.record.take) };
}

/**
 * Archive a take at `at`, or put it back with {@link unarchiveTake}.
 *
 * The version the record was read at is sent first. A refusal re-reads the take
 * and looks at the one field this touches: the same value is already stored, so
 * the caller is told it is saved; a different one means another writer archived
 * or put this take back in the meantime, which is a conflict with both versions
 * and nothing written. Every other field of the stored take is kept, and
 * archiving never touches the take's media or its marks.
 */
export function archiveTake(
  documents: TakeDocuments,
  record: TakeRecord,
  at: string,
  check: TakeSchemaCheck,
): Promise<TakeSave> {
  return setArchived(documents, record, at, check);
}

/** Put an archived take back in use. */
export function unarchiveTake(
  documents: TakeDocuments,
  record: TakeRecord,
  check: TakeSchemaCheck,
): Promise<TakeSave> {
  return setArchived(documents, record, null, check);
}

/** One saved visit to a card, line or pickup, and whether the script still says those words. */
export interface TakeUse {
  readonly record: TakeRecord;
  /** The visit that showed the item. */
  readonly prompt: TakePrompt;
  /** The visit's mark in the take's own media, when it has one. */
  readonly mark: TakeMark | null;
  /** True when the script would now freeze different words for this visit. */
  readonly words_changed: boolean;
}

/**
 * Every saved visit to one card, line or pickup, newest take first.
 *
 * A take is found through its own frozen copy, never through the script, so a
 * card or pickup deleted since still lists the takes that show it. The mark is
 * the one to seek to for that attempt.
 *
 * `words_changed` answers the one question a saved attempt raises: would the
 * script freeze these words again now? It is true whenever the script's words
 * for this visit have moved on — the card or the pickup is gone, a line was
 * edited, moved or added beside it, or a pickup's replacement words or points
 * changed.
 */
export function takesForItem(takes: readonly TakeRecord[], script: Script, itemId: string): TakeUse[] {
  const uses: TakeUse[] = [];
  for (const record of takes) {
    for (const prompt of record.take.prompts) {
      const shows =
        prompt.card_id === itemId || prompt.pickup_id === itemId || prompt.lines.some((line) => line.id === itemId);
      if (!shows) continue;
      uses.push({
        record,
        prompt,
        mark: record.take.marks.find((mark) => mark.prompt_id === prompt.id) ?? null,
        words_changed: wordsChanged(script, prompt),
      });
    }
  }
  return uses.sort(
    (left, right) =>
      Date.parse(right.record.take.recorded_at) - Date.parse(left.record.take.recorded_at),
  );
}

/**
 * Whether two takes are the same document: the same values, whatever order the
 * keys arrived in. The idempotent create reads this, and the difference report
 * below is built on it.
 */
export function sameTake(left: unknown, right: unknown): boolean {
  if (left === right) return true;
  if (Array.isArray(left) || Array.isArray(right)) {
    return (
      Array.isArray(left) &&
      Array.isArray(right) &&
      left.length === right.length &&
      left.every((item, index) => sameTake(item, right[index]))
    );
  }
  if (!isObject(left) || !isObject(right)) return false;
  const keys = Object.keys(left);
  return keys.length === Object.keys(right).length && keys.every((key) => key in right && sameTake(left[key], right[key]));
}

async function setArchived(
  documents: TakeDocuments,
  record: TakeRecord,
  at: string | null,
  check: TakeSchemaCheck,
): Promise<TakeSave> {
  let base = record;
  for (let attempt = 1; attempt <= MAX_TAKE_ATTEMPTS; attempt += 1) {
    const wanted: Take = { ...base.take, archived_at: at };
    const problems = takeDocumentProblems(wanted, check);
    if (problems.length > 0) return { status: 'refused', problems };

    try {
      return { status: 'saved', record: recordOf(await documents.update(base.documentId, wanted, base.version)) };
    } catch (error) {
      if (statusOf(error) !== 409) throw error;
    }

    const read = await readTake(documents, base.documentId, check);
    if (read.status === 'refused') return read;
    base = read.record;
    // The stored take already says this: the write landed and only its answer
    // was lost, so there is nothing left to write.
    if (base.take.archived_at === at) return { status: 'saved', record: base };
    if (base.take.archived_at !== record.take.archived_at) {
      return {
        status: 'conflict',
        theirs: { version: base.version, take: base.take },
        problems: [
          at === null
            ? 'Somebody put this take back while you were deciding'
            : 'Somebody archived this take while you were deciding',
        ],
      };
    }
  }

  return {
    status: 'refused',
    problems: [`the stored take changed ${MAX_TAKE_ATTEMPTS} times while saving; nothing was written`],
  };
}

/** Whether the script would freeze different words for this visit now. */
function wordsChanged(script: Script, prompt: TakePrompt): boolean {
  let now: TakePrompt;
  try {
    now = freezePrompt(script, { id: prompt.id, card_id: prompt.card_id, pickup_id: prompt.pickup_id });
  } catch (error) {
    if (!(error instanceof TakeError)) throw error;
    // The card or the pickup this visit read is gone, so the script's words for
    // it have certainly moved on.
    return true;
  }
  return !sameTake({ lines: now.lines, points: now.points }, { lines: prompt.lines, points: prompt.points });
}

/** The field paths where two takes disagree, each with both values. */
function differences(sent: unknown, stored: unknown): string[] {
  const found: string[] = [];
  compare('', sent, stored, found);
  if (found.length <= MAX_TAKE_DIFFERENCES) return found;
  const more = found.length - MAX_TAKE_DIFFERENCES;
  return [...found.slice(0, MAX_TAKE_DIFFERENCES), `and ${more} more difference${more === 1 ? '' : 's'}`];
}

/**
 * Collect the paths where `sent` and `stored` disagree, in the shared field-path
 * convention a schema refusal uses (`prompts[0].lines[0].text`), with both
 * values, so a caller can see at a glance what the take already there says.
 */
function compare(path: string, sent: unknown, stored: unknown, found: string[]): void {
  if (sameTake(sent, stored)) return;
  if (Array.isArray(sent) && Array.isArray(stored)) {
    if (sent.length !== stored.length) {
      found.push(`${path || '<document>'}: ${sent.length} here, ${stored.length} in the take already stored`);
      return;
    }
    for (let index = 0; index < sent.length; index += 1) {
      compare(`${path}[${index}]`, sent[index], stored[index], found);
    }
    return;
  }
  if (isObject(sent) && isObject(stored)) {
    const keys = [...new Set([...Object.keys(sent), ...Object.keys(stored)])].sort();
    for (const key of keys) compare(path === '' ? key : `${path}.${key}`, sent[key], stored[key], found);
    return;
  }
  found.push(`${path || '<document>'}: ${short(sent)} here, ${short(stored)} in the take already stored`);
}

/** The longest a value is shown as before it is cut short. */
const MAX_VALUE_TEXT = 120;

function short(value: unknown): string {
  if (value === undefined) return 'absent';
  const text = JSON.stringify(value) ?? String(value);
  return text.length > MAX_VALUE_TEXT ? `${text.slice(0, MAX_VALUE_TEXT - 1)}…` : text;
}

/** Every reason the sound a take recorded is not a rate: a positive whole number, or `unavailable`. */
function audioProblems(audio: TakeAudio): string[] {
  const problems: string[] = [];
  const rate = (value: Reported<number>, what: string): void => {
    if (typeof value === 'string') {
      if (value !== UNAVAILABLE) {
        problems.push(`${what} is ${short(value)}; a rate the browser did not report is recorded as "${UNAVAILABLE}"`);
      }
      return;
    }
    if (!Number.isInteger(value) || value <= 0) problems.push(`${what} is ${value}, which is not a rate`);
  };
  rate(audio.requested_bits_per_second, 'The audio bit rate the take asked for');
  rate(audio.reported_bits_per_second, 'The audio bit rate the browser reported');
  rate(audio.sample_rate, 'The sample rate the browser reported');
  return problems;
}

function isObject(value: unknown): value is Record<string, unknown> {
  return typeof value === 'object' && value !== null && !Array.isArray(value);
}

/** The card an id names, or `undefined` when the script has no such card. */
function cardOf(script: Script, cardId: string): { id: string; lines: readonly { id: string; label: string; text: string }[]; points: readonly TakePoint[] } | undefined {
  const at = locateItem(script, cardId);
  return at?.kind === 'card' ? (at.value as { id: string; lines: readonly { id: string; label: string; text: string }[]; points: readonly TakePoint[] }) : undefined;
}

/** The pickup an id names, or `undefined` when the script has no such pickup. */
function pickupOf(script: Script, pickupId: string): { id: string; line_id: string; text_override: string | null; points: readonly TakePoint[] | null } | undefined {
  const at = locateItem(script, pickupId);
  if (at?.kind !== 'pickup') return undefined;
  const pickup = at.value as { id: string; line_id: string; text_override: string | null; points: readonly TakePoint[] | null };
  return pickup;
}

function recordOf(document: CreativeProjectDocument): TakeRecord {
  return {
    documentId: document.document_id,
    version: document.version,
    // The checks above admitted this content as a take of this pack.
    take: document.content as Take,
    updatedAt: document.updated_at,
  };
}

async function readDocument(
  documents: TakeDocuments,
  documentId: string,
): Promise<CreativeProjectDocument | null> {
  try {
    return await documents.get(documentId);
  } catch (error) {
    if (statusOf(error) !== 404) throw error;
    return null;
  }
}

/** The HTTP status a surface call failed with, when it has one. */
function statusOf(error: unknown): number | undefined {
  const status = (error as { status?: unknown } | null | undefined)?.status;
  return typeof status === 'number' ? status : undefined;
}
