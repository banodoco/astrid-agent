/**
 * The one module that reads and writes the Recorder's scripts.
 *
 * Storage is the editor's own project documents: `ctx.creative.documents` on
 * the panel side, and the CLI/MCP document commands on the agent side. Nothing
 * here holds state between calls, so the panel and the agent edit the same
 * records in either order.
 *
 * The states, and the rules that follow from them. Everything a person does to
 * a script is one of three things, each kept in exactly one place:
 *
 * - STORED: the last version read or written (`base`). Only a confirmed write
 *   or a read moves it.
 * - SEEN: the stored script the person's unsaved edits were made against, with
 *   their own earlier edits on it (`anchor`). It moves only when the edits
 *   made on it have landed and the rest were checked against what landed.
 * - TYPED: words that are not yet an edit. They live above the views, keyed by
 *   document and item (`typed.ts`), and leave only when stored or discarded.
 *
 * The rules:
 *
 * 1. Every edit is checked against SEEN, item by item, before every write —
 *    the first, every retry, and after every write for the edits typed since.
 *    An item that differs from what the person saw (changed, moved, taken
 *    out, or its id taken) is never written over: both versions come back.
 * 2. A choice binds to the exact conflict shown: the stored version and the
 *    last edit it holds. If either has moved, the conflict is judged again and
 *    shown again. An overriding write is sent once, to that stored version.
 * 3. Every payload passes the schema and the pack's own rules right before it
 *    is sent, retries included; one that cannot be admitted is a conflict, and
 *    nothing is written.
 * 4. A save, "keep mine" and "use theirs" run one at a time, in that order.
 * 5. Creating a script writes it once, complete, under one id that a retry
 *    reuses; a reply that was lost is recognised by what is stored.
 *
 * The schema check is a parameter: the panel passes the host's compiled check
 * for `schemas/script.v1.json` (the App's `createDocumentSchemaChecker(...)`
 * `.check`). This module adds the rules the schema cannot express
 * (`script.ts:scriptProblems`) and refuses an unknown version before either.
 */

import type { CreativeProjectDocument, ProjectDocumentSurface } from '@astrid/editor-sdk';
import {
  SCRIPT_KIND,
  SCRIPT_MARKER,
  ScriptEditError,
  applyEdit,
  editTarget,
  emptyScript,
  locateItem,
  nameOfItem,
  scriptProblems,
  type Script,
  type ScriptEdit,
  type ScriptRef,
} from './script';

/** The four document calls this pack makes; `ctx.creative.documents` fits without a cast. */
export type ScriptDocuments = Pick<ProjectDocumentSurface, 'list' | 'get' | 'create' | 'update'>;

/** One page of the runtime's document list, and the size it defaults to. */
export const SCRIPT_PAGE_LIMIT = 50;

/** How many times a save follows a moving document before it gives up and writes nothing. */
export const MAX_SAVE_ATTEMPTS = 3;

/** One reason a document is not a valid script, as the host's schema check reports it. */
export interface ScriptCheckIssue {
  readonly path: string;
  readonly message: string;
}

/** The host's compiled check for `schemas/script.v1.json`: every problem, or none. */
export type ScriptSchemaCheck = (content: unknown) => readonly ScriptCheckIssue[];

/** A script, at the version it was read or written. */
export interface ScriptRecord {
  readonly documentId: string;
  readonly version: number;
  readonly script: Script;
  readonly updatedAt: string;
}

/** A script without its document identity, for reporting a conflict. */
export interface ScriptVersioned {
  readonly version: number;
  readonly script: Script;
}

/** What a script list shows without opening every document. */
export interface ScriptSummary {
  readonly documentId: string;
  readonly version: number;
  readonly title: string;
  readonly archivedAt: string | null;
  readonly updatedAt: string;
}

export type ScriptRead =
  | { readonly status: 'loaded'; readonly record: ScriptRecord }
  | { readonly status: 'refused'; readonly problems: readonly string[] };

export type ScriptSave =
  | { readonly status: 'saved'; readonly record: ScriptRecord }
  | {
      readonly status: 'conflict';
      /** What the caller has, at the version they read. */
      readonly mine: ScriptVersioned;
      /** What is stored now, at its own version. Nothing was written. */
      readonly theirs: ScriptVersioned;
      readonly problems: readonly string[];
    }
  | { readonly status: 'refused'; readonly problems: readonly string[] };

/**
 * A conflict the store reports: what a choice has to name to be about this one
 * and no other — the stored version it shows, and the last local edit it holds.
 */
export type ScriptConflict = Extract<ScriptSave, { status: 'conflict' }> & {
  readonly through: number;
};

/** What a save through the store can come back as. */
export type StoreSave = Exclude<ScriptSave, { status: 'conflict' }> | ScriptConflict;

/** What choosing "use theirs" can come back as. */
export type StoreDecision = StoreSave | { readonly status: 'reloaded'; readonly record: ScriptRecord };

export type ScriptRefresh =
  | { readonly status: 'unchanged'; readonly record: ScriptRecord }
  | { readonly status: 'reloaded'; readonly record: ScriptRecord }
  | { readonly status: 'kept-draft'; readonly record: ScriptRecord; readonly problems: readonly string[] }
  | { readonly status: 'refused'; readonly problems: readonly string[] };

/**
 * Every script in the project, page by page, in the order the runtime returns
 * them. The stored content is not checked here: a list must not fail because one
 * document is broken. `getScript` refuses that one, and says what is wrong.
 */
export async function listScripts(documents: ScriptDocuments): Promise<ScriptSummary[]> {
  const summaries: ScriptSummary[] = [];
  const cursors = new Set<string>();
  let cursor: string | undefined;
  do {
    const page = await documents.list(SCRIPT_KIND, { cursor, limit: SCRIPT_PAGE_LIMIT });
    for (const document of page.items) {
      const content = document.content as Partial<Script>;
      summaries.push({
        documentId: document.document_id,
        version: document.version,
        title: typeof content.title === 'string' ? content.title : '',
        archivedAt: typeof content.archived_at === 'string' ? content.archived_at : null,
        updatedAt: document.updated_at,
      });
    }
    cursor = page.next_cursor ?? undefined;
    if (cursor === undefined) break;
    if (cursors.has(cursor)) throw new Error('the script list repeated a cursor');
    cursors.add(cursor);
  } while (true);
  return summaries;
}

/**
 * Read one script. A document of another version, or one the schema check
 * refuses, comes back as `refused` with the reasons; it is never rewritten.
 */
export async function getScript(
  documents: ScriptDocuments,
  documentId: string,
  check: ScriptSchemaCheck,
): Promise<ScriptRead> {
  const document = await readDocument(documents, documentId);
  if (!document) return { status: 'refused', problems: [`script "${documentId}" is not in this project`] };
  return admit(document, check);
}

/**
 * Create an empty script. `documentId` is taken as given so a retry can reuse
 * an id the caller already chose; taken ids are refused rather than overwritten.
 */
export async function createScript(
  documents: ScriptDocuments,
  subject: ScriptRef,
  check: ScriptSchemaCheck,
  options: { title?: string; documentId?: string; content?: Script; earlier?: Script } = {},
): Promise<ScriptRead> {
  const script = options.content ?? emptyScript(subject, { title: options.title });
  const problems = scriptDocumentProblems(script, check);
  if (problems.length > 0) return { status: 'refused', problems };
  try {
    return admit(await documents.create(SCRIPT_KIND, script, options.documentId), check);
  } catch (error) {
    if (statusOf(error) !== 409 || options.documentId === undefined) throw error;
  }
  // The id is taken. It is this very create when its answer was lost: the stored
  // script is what was sent, or what an earlier try with this id sent, which a
  // changed retry brings up to date. Anything else is somebody else's.
  const there = await readDocument(documents, options.documentId);
  if (there !== null && sameJson(there.content, script)) return admit(there, check);
  if (there !== null && options.earlier !== undefined && sameJson(there.content, options.earlier)) {
    return admit(await documents.update(options.documentId, script, there.version), check);
  }
  return { status: 'refused', problems: ['a script with that id is already there; open it instead'] };
}

/** The script with `edits` laid on it, in order. Throws {@link ScriptEditError} when one cannot be. */
function lay(edits: readonly ScriptEdit[], script: Script): Script {
  return edits.reduce<Script>((current, edit) => applyEdit(current, edit), script);
}

/**
 * Write `edits`, made on `record`, to the stored script.
 *
 * The first attempt sends the version that was read. A refusal re-reads and
 * replays the edits onto it while every touched item is still there, unchanged
 * and in the same place; a moved, edited or deleted item stops the save and
 * comes back as a conflict with both versions. The document is never left
 * half-written: either the whole set of edits lands or nothing does.
 *
 * A refusal whose storage already holds what this call sent is not a conflict:
 * the write landed and only its answer was lost, so the caller is told it is
 * saved rather than shown its own text as somebody else's change.
 */
export async function saveScript(
  documents: ScriptDocuments,
  record: ScriptRecord,
  edits: readonly ScriptEdit[],
  check: ScriptSchemaCheck,
): Promise<ScriptSave> {
  return writeEdits(documents, record, record.script, edits, check);
}

/**
 * {@link saveScript} for edits made on `seen`, which may be older than `base`:
 * what the person was looking at, as opposed to the newest stored script known.
 * Each attempt checks the edits against `seen` and the newest stored script
 * before it writes anything.
 */
async function writeEdits(
  documents: ScriptDocuments,
  base: ScriptRecord,
  seen: Script,
  edits: readonly ScriptEdit[],
  check: ScriptSchemaCheck,
): Promise<ScriptSave> {
  if (edits.length === 0) return { status: 'saved', record: base };

  const mine: ScriptVersioned = { version: base.version, script: lay(edits, seen) };
  const problems = scriptDocumentProblems(mine.script, check);
  if (problems.length > 0) return { status: 'refused', problems };

  let stored: ScriptVersioned = { version: base.version, script: base.script };
  for (let attempt = 1; attempt <= MAX_SAVE_ATTEMPTS; attempt += 1) {
    let payload = mine.script;
    if (stored.script !== seen) {
      const blocked = reapplyProblems(seen, edits, stored.script);
      if (blocked.length > 0) return { status: 'conflict', mine, theirs: stored, problems: blocked };
      const laid = layOver(edits, stored, check);
      if ('problems' in laid) return { status: 'conflict', mine, theirs: stored, problems: laid.problems };
      payload = laid.script;
    }

    try {
      const written = await documents.update(base.documentId, payload, stored.version);
      return {
        status: 'saved',
        record: {
          documentId: written.document_id,
          version: written.version,
          script: payload,
          updatedAt: written.updated_at,
        },
      };
    } catch (error) {
      if (statusOf(error) !== 409) throw error;
    }

    const read = await getScript(documents, base.documentId, check);
    if (read.status === 'refused') return read;
    // The stored script is the one being sent: this call's own write landed and
    // only its answer was lost, so there is nothing left to write.
    if (sameJson(read.record.script, payload)) return { status: 'saved', record: read.record };
    stored = { version: read.record.version, script: read.record.script };
  }

  return {
    status: 'refused',
    problems: [`the stored script changed ${MAX_SAVE_ATTEMPTS} times while saving; nothing was written`],
  };
}

/**
 * The edits laid on the stored script, or the reasons they cannot be: an edit
 * the pack will not make there, or a result the schema and the pack's own rules
 * refuse. Two writers who each stayed within the limits can pass them together.
 */
function layOver(
  edits: readonly ScriptEdit[],
  stored: ScriptVersioned,
  check: ScriptSchemaCheck,
): { readonly script: Script } | { readonly problems: readonly string[] } {
  let script: Script;
  try {
    script = lay(edits, stored.script);
  } catch (error) {
    if (!(error instanceof ScriptEditError)) throw error;
    return { problems: error.problems };
  }
  const problems = scriptDocumentProblems(script, check);
  if (problems.length === 0) return { script };
  return {
    problems: [`Your words and the stored script cannot be saved together: ${problems.join('; ')}`],
  };
}

/**
 * Write the caller's own edits over the stored script the person was shown,
 * whatever it changed: the person's words win. This is the one path that writes
 * over another writer's version of the same item, so it is deliberately narrow.
 *
 * - It applies to the stored version `approved` and no other. If the stored
 *   script has moved on, the edits are judged afresh by the ordinary rule — a
 *   conflict comes back, to be shown again — and an overriding write that meets
 *   a newer version is not repeated.
 * - Everything the caller never touched is kept exactly as it is stored, so
 *   unrelated changes by the other writer survive.
 * - Every item the caller touched must still be there. A deleted card, line or
 *   pickup is refused — nothing is written, and the caller's draft keeps the
 *   words to copy.
 * - An item the caller adds is refused when the stored script already has that id.
 *
 * A refusal is a `conflict` with both versions and the items that have gone; a
 * script the schema will not accept is `refused`, and nothing is written either.
 */
export async function keepMineScript(
  documents: ScriptDocuments,
  base: ScriptRecord,
  seen: Script,
  edits: readonly ScriptEdit[],
  approved: number,
  check: ScriptSchemaCheck,
): Promise<ScriptSave> {
  if (edits.length === 0) return { status: 'saved', record: base };

  const mine: ScriptVersioned = { version: base.version, script: lay(edits, seen) };
  const problems = scriptDocumentProblems(mine.script, check);
  if (problems.length > 0) return { status: 'refused', problems };

  const afresh = async (record: ScriptRecord): Promise<ScriptSave> =>
    // The stored script is already this caller's version: the write landed and
    // only its answer was lost, so there is nothing left to write.
    sameJson(record.script, mine.script)
      ? { status: 'saved', record }
      : writeEdits(documents, record, seen, edits, check);

  const read = await getScript(documents, base.documentId, check);
  if (read.status === 'refused') return read;
  if (read.record.version !== approved) return afresh(read.record);

  const theirs: ScriptVersioned = { version: read.record.version, script: read.record.script };
  if (sameJson(theirs.script, mine.script)) return { status: 'saved', record: read.record };
  const gone = goneProblems(seen, edits, theirs.script);
  if (gone.length > 0) return { status: 'conflict', mine, theirs, problems: gone };
  const laid = layOver(edits, theirs, check);
  if ('problems' in laid) return { status: 'conflict', mine, theirs, problems: laid.problems };

  try {
    const written = await documents.update(base.documentId, laid.script, approved);
    return {
      status: 'saved',
      record: {
        documentId: written.document_id,
        version: written.version,
        script: laid.script,
        updatedAt: written.updated_at,
      },
    };
  } catch (error) {
    if (statusOf(error) !== 409) throw error;
  }
  // The stored script moved while this was being sent. It is not the one the
  // person approved overwriting, so it is read again and judged by the ordinary rule.
  const moved = await getScript(documents, base.documentId, check);
  if (moved.status === 'refused') return moved;
  return afresh(moved.record);
}

/**
 * The reasons the caller's edits cannot be laid over what is stored now at all:
 * an item the caller's script has that the stored one no longer has, or an id
 * the stored script has already taken. A different edit to the same item is not
 * one of them — the caller's words win — so nothing here compares values.
 *
 * Every reason names the item the way the panel does — "Line 4b was taken out of
 * the script" — never by its id: these sentences are read by a person.
 */
function goneProblems(record: Script, edits: readonly ScriptEdit[], stored: Script): string[] {
  const problems: string[] = [];
  const checked = new Set<string>();
  for (const edit of edits) {
    const target = editTarget(edit);
    if (target.kind === 'script') continue;
    if (checked.has(target.id)) continue;
    checked.add(target.id);
    if (target.insert) {
      if (locateItem(stored, target.id)) {
        problems.push(`${nameOfItem(record, target.id)} is already in the stored script`);
      }
      continue;
    }
    if (!locateItem(record, target.id)) continue;
    if (!locateItem(stored, target.id)) {
      problems.push(`${nameOfItem(record, target.id)} was taken out of the stored script`);
    }
  }
  return problems;
}

/**
 * The reasons the caller's edits cannot be replayed onto what is stored now.
 * Empty means every touched item is still there, unchanged, in the same place.
 *
 * The comparison is between the script the caller read and what is stored now,
 * once per item, so a caller who edited one item twice is not read as a second
 * writer of it. An item the caller inserted has nothing to compare: only its id
 * has to be free.
 *
 * A script-level edit — its title — is compared the same way: it is replayed onto
 * a stored script whose title the caller never saw changed, and refused when the
 * title moved under it. Anything else the other writer changed is not its
 * business.
 */
function reapplyProblems(record: Script, edits: readonly ScriptEdit[], stored: Script): string[] {
  const problems: string[] = [];
  const compared = new Set<string>();
  if (edits.some((edit) => editTarget(edit).kind === 'script') && record.title !== stored.title) {
    problems.push(`The script was renamed to “${stored.title === '' ? 'Untitled script' : stored.title}” by someone else`);
  }
  for (const edit of edits) {
    const target = editTarget(edit);
    if (target.kind === 'script') continue;
    if (target.insert) {
      if (locateItem(stored, target.id)) {
        problems.push(`${nameOfItem(record, target.id)} was added to the stored script too`);
      }
      continue;
    }
    if (compared.has(target.id)) continue;
    compared.add(target.id);
    const before = locateItem(record, target.id);
    if (!before) continue;
    const now = locateItem(stored, target.id);
    if (!now || now.kind !== before.kind) {
      problems.push(`${nameOfItem(record, target.id)} was taken out of the stored script`);
      continue;
    }
    if (before.index !== now.index || before.parentId !== now.parentId) {
      problems.push(`${nameOfItem(record, target.id)} was moved in the stored script`);
      continue;
    }
    if (!sameJson(before.value, now.value)) {
      problems.push(`${nameOfItem(record, target.id)} was changed by someone else`);
    }
  }
  return problems;
}

/** The schema check, the content marker, and the rules the schema cannot express. */
export function scriptDocumentProblems(content: unknown, check: ScriptSchemaCheck): readonly string[] {
  if (typeof content !== 'object' || content === null || Array.isArray(content)) {
    return ['the script is not a JSON object'];
  }
  const document = content as { schema?: unknown };
  if (document.schema !== SCRIPT_MARKER) {
    const said =
      typeof document.schema === 'string'
        ? `"${document.schema}"`
        : document.schema === undefined
          ? 'no content marker'
          : JSON.stringify(document.schema);
    return [`the script says ${said} where this pack writes "${SCRIPT_MARKER}"`];
  }
  // The schema check owns the document's shape: the pack's own checks read the
  // script as a script, so they run only once the shape is admitted.
  const issues = check(content).map((issue) => `${issue.path || '<document>'}: ${issue.message}`);
  if (issues.length > 0) return issues;
  return scriptProblems(content as Script);
}

/** One open script: what the panel shows, its unsaved draft, and its refresh. */
export interface ScriptStore {
  readonly documentId: string;
  /** The script to show: the unsaved draft while there is one, otherwise the last read one. */
  script(): Script;
  /** True while the draft holds edits the stored document does not have. */
  hasDraft(): boolean;
  /** Apply one pack edit to the draft. The draft is unchanged if the edit is refused. */
  apply(edit: ScriptEdit): Script;
  /** Re-read on open, on focus and before saving. Never replaces an unsaved draft. */
  refresh(): Promise<ScriptRefresh>;
  /**
   * Save the draft, sending the version it was read at.
   *
   * One write runs at a time: a save asked for while another is in flight joins
   * that one instead of sending the same draft twice. An edit made while the
   * write was in flight stays unsaved — `hasDraft()` is still true for it — and
   * was checked against what was written before it is kept, so a caller drains
   * by saving again while `hasDraft()` and the result is `saved`.
   */
  save(): Promise<StoreSave>;
  /**
   * Write the draft over the stored script the person was shown in `shown`. It
   * runs after any save in flight. If the draft or the stored script has moved
   * on since `shown`, nothing is overwritten: the draft is judged afresh.
   */
  keepMine(shown: ScriptConflict): Promise<StoreSave>;
  /**
   * Take the stored script shown in `shown` and drop the draft that clashed with
   * it. If the draft or the stored script has moved on since, nothing is dropped.
   */
  useTheirs(shown: ScriptConflict): Promise<StoreDecision>;
}

/** One local edit, stamped with the order it was made in. */
interface PendingEdit {
  readonly edit: ScriptEdit;
  readonly seq: number;
}

/** Open a script that has already been read, keeping its draft apart from the stored document. */
export function openScriptStore(
  documents: ScriptDocuments,
  record: ScriptRecord,
  check: ScriptSchemaCheck,
): ScriptStore {
  let base = record;
  // What the pending edits were made on: `base.script` until a conflict holds
  // them back, then the script the person saw with their own landed edits on it.
  let seen = record.script;
  let draft: Script | null = null;
  let pending: PendingEdit[] = [];
  let seq = 0;
  let saving: Promise<StoreSave> | null = null;
  let tail: Promise<void> | null = null;

  /** Run one thing at a time, in the order asked, starting at once when nothing is running. */
  function exclusive<T>(run: () => Promise<T>): Promise<T> {
    const result = tail === null ? run() : tail.then(run);
    const mine = result.then(
      () => undefined,
      () => undefined,
    );
    tail = mine;
    void mine.then(() => {
      if (tail === mine) tail = null;
    });
    return result;
  }

  /**
   * `written` holds the edits up to `upTo`. Whatever was typed since is checked
   * against it by the same rule as any write: rebuilt on what was written when
   * nothing the person never saw is in the way, otherwise held on what they saw.
   */
  function landed(written: ScriptRecord, upTo: number): void {
    const sent = pending.filter((entry) => entry.seq <= upTo).map((entry) => entry.edit);
    const witnessed = lay(sent, seen);
    base = written;
    pending = pending.filter((entry) => entry.seq > upTo);
    if (pending.length === 0) {
      draft = null;
      seen = written.script;
      return;
    }
    const later = pending.map((entry) => entry.edit);
    if (reapplyProblems(witnessed, later, written.script).length === 0) {
      try {
        draft = lay(later, written.script);
        seen = written.script;
        return;
      } catch (error) {
        if (!(error instanceof ScriptEditError)) throw error;
      }
    }
    seen = witnessed;
    draft = lay(later, witnessed);
  }

  function outcome(result: ScriptSave, upTo: number): StoreSave {
    if (result.status === 'saved') landed(result.record, upTo);
    return result.status === 'conflict' ? { ...result, through: upTo } : result;
  }

  async function saveBatch(): Promise<StoreSave> {
    if (pending.length === 0) return { status: 'saved', record: base };
    const upTo = seq;
    const edits = pending.map((entry) => entry.edit);
    return outcome(await writeEdits(documents, base, seen, edits, check), upTo);
  }

  return {
    documentId: record.documentId,

    script(): Script {
      return draft ?? base.script;
    },

    hasDraft(): boolean {
      return draft !== null;
    },

    apply(edit: ScriptEdit): Script {
      const next = applyEdit(draft ?? base.script, edit);
      draft = next;
      seq += 1;
      pending.push({ edit, seq });
      return next;
    },

    async refresh(): Promise<ScriptRefresh> {
      const read = await getScript(documents, base.documentId, check);
      if (read.status === 'refused') return read;
      const fresh = read.record;
      // A read that was in flight while a write landed is older than what is held.
      if (fresh.version === base.version) return { status: 'unchanged', record: fresh };
      if (fresh.version < base.version) return { status: 'unchanged', record: base };
      if (draft !== null) {
        // The draft was built on the version we read, so the save that follows
        // decides by the conflict rule; it is never thrown away silently.
        return {
          status: 'kept-draft',
          record: fresh,
          problems: [
            `the stored script changed (version ${base.version} to ${fresh.version}); your unsaved draft is kept`,
          ],
        };
      }
      base = fresh;
      seen = fresh.script;
      return { status: 'reloaded', record: fresh };
    },

    save(): Promise<StoreSave> {
      if (saving !== null) return saving;
      saving = exclusive(saveBatch).finally(() => {
        saving = null;
      });
      return saving;
    },

    keepMine(shown: ScriptConflict): Promise<StoreSave> {
      return exclusive(async () => {
        if (pending.length === 0) return { status: 'saved', record: base };
        if (shown.through !== seq) return saveBatch();
        const upTo = seq;
        const edits = pending.map((entry) => entry.edit);
        return outcome(await keepMineScript(documents, base, seen, edits, shown.theirs.version, check), upTo);
      });
    },

    useTheirs(shown: ScriptConflict): Promise<StoreDecision> {
      return exclusive(async () => {
        if (pending.length > 0 && shown.through !== seq) return saveBatch();
        const read = await getScript(documents, base.documentId, check);
        if (read.status === 'refused') return read;
        // Something was typed, or stored, while this was being read.
        if (pending.length > 0 && (shown.through !== seq || read.record.version !== shown.theirs.version)) {
          return saveBatch();
        }
        if (read.record.version >= base.version) base = read.record;
        pending = [];
        draft = null;
        seen = base.script;
        return { status: 'reloaded', record: base };
      });
    },
  };
}

function admit(document: CreativeProjectDocument, check: ScriptSchemaCheck): ScriptRead {
  const problems = scriptDocumentProblems(document.content, check);
  if (problems.length > 0) return { status: 'refused', problems };
  // The checks above admitted this content as a script of this pack.
  const script = document.content as Script;
  return {
    status: 'loaded',
    record: {
      documentId: document.document_id,
      version: document.version,
      script,
      updatedAt: document.updated_at,
    },
  };
}

async function readDocument(
  documents: ScriptDocuments,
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

/** Two items are the same when they hold the same values, whatever order the keys arrived in. */
function sameJson(left: unknown, right: unknown): boolean {
  if (left === right) return true;
  if (Array.isArray(left) || Array.isArray(right)) {
    return (
      Array.isArray(left) &&
      Array.isArray(right) &&
      left.length === right.length &&
      left.every((item, index) => sameJson(item, right[index]))
    );
  }
  if (typeof left !== 'object' || typeof right !== 'object' || left === null || right === null) return false;
  const mine = left as Record<string, unknown>;
  const theirs = right as Record<string, unknown>;
  const keys = Object.keys(mine);
  return (
    keys.length === Object.keys(theirs).length &&
    keys.every((key) => key in theirs && sameJson(mine[key], theirs[key]))
  );
}
