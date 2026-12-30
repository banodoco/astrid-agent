/**
 * The one module that reads and writes the Recorder's scripts.
 *
 * Storage is the editor's own project documents: `ctx.creative.documents` on
 * the panel side, and the CLI/MCP document commands on the agent side. Nothing
 * here holds state between calls, so the panel and the agent edit the same
 * records in either order.
 *
 * Three things make a concurrent edit safe:
 *
 * - A save sends the version the caller read. A stale write is refused by the
 *   runtime, never merged blindly.
 * - After a refusal the script is read again, and the caller's own edits are
 *   replayed onto it **only** while every item they touch is still there, still
 *   unchanged and still in the same place. Two edits to different items both
 *   survive, whatever order they arrive in. A script-level edit (the title) is
 *   held to the same rule: it is replayed while the stored title is the one it
 *   was made on, and refused when another writer renamed the script.
 * - Otherwise nothing is written, and both versions come back — the caller's
 *   draft and the stored script, each with its version — so a person chooses.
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
  options: { title?: string; documentId?: string } = {},
): Promise<ScriptRead> {
  const script = emptyScript(subject, { title: options.title });
  const problems = scriptDocumentProblems(script, check);
  if (problems.length > 0) return { status: 'refused', problems };
  try {
    return admit(await documents.create(SCRIPT_KIND, script, options.documentId), check);
  } catch (error) {
    if (statusOf(error) !== 409) throw error;
    return { status: 'refused', problems: ['a script with that id is already there; open it instead'] };
  }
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
  if (edits.length === 0) return { status: 'saved', record };

  const mine: ScriptVersioned = {
    version: record.version,
    script: edits.reduce<Script>((script, edit) => applyEdit(script, edit), record.script),
  };
  const problems = scriptDocumentProblems(mine.script, check);
  if (problems.length > 0) return { status: 'refused', problems };

  let base = mine;
  for (let attempt = 1; attempt <= MAX_SAVE_ATTEMPTS; attempt += 1) {
    try {
      const written = await documents.update(record.documentId, base.script, base.version);
      return {
        status: 'saved',
        record: {
          documentId: written.document_id,
          version: written.version,
          script: base.script,
          updatedAt: written.updated_at,
        },
      };
    } catch (error) {
      if (statusOf(error) !== 409) throw error;
    }

    const read = await getScript(documents, record.documentId, check);
    if (read.status === 'refused') return read;
    const theirs: ScriptVersioned = { version: read.record.version, script: read.record.script };

    // The stored script is the one being sent: this call's own write landed and
    // only its answer was lost, so there is nothing left to write.
    if (sameJson(theirs.script, base.script)) return { status: 'saved', record: read.record };

    const blocked = reapplyProblems(record.script, edits, theirs.script);
    if (blocked.length > 0) return { status: 'conflict', mine, theirs, problems: blocked };

    let rebuilt: Script;
    try {
      rebuilt = edits.reduce<Script>((script, edit) => applyEdit(script, edit), theirs.script);
    } catch (error) {
      if (!(error instanceof ScriptEditError)) throw error;
      return { status: 'conflict', mine, theirs, problems: error.problems };
    }
    base = { version: theirs.version, script: rebuilt };
  }

  return {
    status: 'refused',
    problems: [`the stored script changed ${MAX_SAVE_ATTEMPTS} times while saving; nothing was written`],
  };
}

/**
 * Write the caller's own edits over what is stored now, whatever changed in
 * between: the person's words win. This is the one path that writes over another
 * writer's version of the same item, so it is deliberately narrow.
 *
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
  record: ScriptRecord,
  edits: readonly ScriptEdit[],
  check: ScriptSchemaCheck,
): Promise<ScriptSave> {
  if (edits.length === 0) return { status: 'saved', record };

  const mine: ScriptVersioned = {
    version: record.version,
    script: edits.reduce<Script>((script, edit) => applyEdit(script, edit), record.script),
  };
  const problems = scriptDocumentProblems(mine.script, check);
  if (problems.length > 0) return { status: 'refused', problems };

  for (let attempt = 1; attempt <= MAX_SAVE_ATTEMPTS; attempt += 1) {
    const read = await getScript(documents, record.documentId, check);
    if (read.status === 'refused') return read;
    const theirs: ScriptVersioned = { version: read.record.version, script: read.record.script };
    // The stored script is already this caller's version: the write landed and
    // only its answer was lost, so there is nothing left to write.
    if (sameJson(theirs.script, mine.script)) return { status: 'saved', record: read.record };

    const gone = goneProblems(record.script, edits, theirs.script);
    if (gone.length > 0) return { status: 'conflict', mine, theirs, problems: gone };

    let rebuilt: Script;
    try {
      rebuilt = edits.reduce<Script>((script, edit) => applyEdit(script, edit), theirs.script);
    } catch (error) {
      if (!(error instanceof ScriptEditError)) throw error;
      return { status: 'conflict', mine, theirs, problems: error.problems };
    }

    try {
      const written = await documents.update(record.documentId, rebuilt, theirs.version);
      return {
        status: 'saved',
        record: {
          documentId: written.document_id,
          version: written.version,
          script: rebuilt,
          updatedAt: written.updated_at,
        },
      };
    } catch (error) {
      if (statusOf(error) !== 409) throw error;
    }
  }

  return {
    status: 'refused',
    problems: [`the stored script changed ${MAX_SAVE_ATTEMPTS} times while keeping your words; nothing was written`],
  };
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
  /**
   * Throw the draft away. `script()` then shows the script this store last read
   * or wrote, which may already be behind: `refresh()` brings it up to date.
   */
  discard(): void;
  /** Re-read on open, on focus and before saving. Never replaces an unsaved draft. */
  refresh(): Promise<ScriptRefresh>;
  /**
   * Save the draft, sending the version it was read at.
   *
   * One write runs at a time: a save asked for while another is in flight joins
   * that one instead of sending the same draft twice. An edit made while the
   * write was in flight stays unsaved — `hasDraft()` is still true for it — and
   * is rebased on what was written, so nothing typed is lost. A `discard()` in
   * the meantime drops it, and the store then shows the saved script.
   */
  save(): Promise<ScriptSave>;
  /**
   * Keep the draft's words: write them over what is stored now, whatever the
   * other writer changed. An item the stored script no longer has is refused
   * (`keepMineScript`), and the draft keeps every word for copying.
   */
  keepMine(): Promise<ScriptSave>;
}

/** Open a script that has already been read, keeping its draft apart from the stored document. */
export function openScriptStore(
  documents: ScriptDocuments,
  record: ScriptRecord,
  check: ScriptSchemaCheck,
): ScriptStore {
  let base = record;
  let draft: Script | null = null;
  // The edits the draft holds, each stamped with the order it was applied in, so
  // a save that is in flight can tell the edits it sent from the ones made since.
  let pending: { readonly edit: ScriptEdit; readonly seq: number }[] = [];
  let seq = 0;
  let saving: Promise<ScriptSave> | null = null;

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

    discard(): void {
      draft = null;
      pending = [];
    },

    async refresh(): Promise<ScriptRefresh> {
      const read = await getScript(documents, base.documentId, check);
      if (read.status === 'refused') return read;
      const fresh = read.record;
      if (fresh.version === base.version) return { status: 'unchanged', record: fresh };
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
      return { status: 'reloaded', record: fresh };
    },

    save(): Promise<ScriptSave> {
      if (saving !== null) return saving;
      if (draft === null) return Promise.resolve({ status: 'saved', record: base });
      const sent = { base, edits: pending.map((entry) => entry.edit), upTo: seq };
      saving = saveScript(documents, sent.base, sent.edits, check)
        .then((result) => {
          if (result.status !== 'saved') return result;
          base = result.record;
          // Whatever was applied while the write was in flight is not in the
          // document yet: rebuild the draft on the saved script so it is kept.
          const later = pending.filter((entry) => entry.seq > sent.upTo);
          pending = later;
          draft =
            later.length === 0
              ? null
              : later.reduce<Script>((script, entry) => applyEdit(script, entry.edit), result.record.script);
          return result;
        })
        .finally(() => {
          saving = null;
        });
      return saving;
    },

    async keepMine(): Promise<ScriptSave> {
      const upTo = seq;
      const edits = pending.map((entry) => entry.edit);
      const result = await keepMineScript(documents, base, edits, check);
      if (result.status !== 'saved') return result;
      base = result.record;
      // Whatever was applied while this write was in flight is not in the
      // document yet: rebuild the draft on the kept script so it is not lost.
      const later = pending.filter((entry) => entry.seq > upTo);
      pending = later;
      draft =
        later.length === 0
          ? null
          : later.reduce<Script>((script, entry) => applyEdit(script, entry.edit), result.record.script);
      return result;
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
