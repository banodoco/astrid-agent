/**
 * The pack's only storage module: every note the panel or an agent reads and writes
 * goes through here.
 *
 * The panel and an agent edit the same project documents, so this module checks a note
 * against the pack's own schema — the same `schemas/note.schema.json` that
 * `astrid documents create` and `astrid documents update` check — whenever it is read
 * or written, and every update sends the version it read. A refused write stores nothing.
 *
 * `createNotes` is the panel's state: what is stored, what the person has typed and not
 * yet saved, and the one write per note that is in flight. Nothing the person typed is
 * dropped until it is saved or they choose to drop it.
 */
import {
  createDocumentSchemaChecker,
  type DocumentSchemaChecker,
  type ProjectDocumentSurface,
} from '@astrid/editor-sdk';
import noteSchema from '../../schemas/note.schema.json';

/** The declared format: `documents.note` in pack.yaml, so the kind is `<pack_id>.note`. */
export const NOTE_KIND = '__PACK_ID__.note';
/** The content marker every stored note carries. */
export const NOTE_MARKER = '__PACK_ID__.note/v1';

export interface NoteItem {
  readonly id: string;
  readonly text: string;
  readonly done: boolean;
}

export interface Note {
  readonly schema: string;
  readonly title: string;
  readonly items: readonly NoteItem[];
}

/** One note as the store holds it: the content, and the version it was read at. */
export interface LoadedNote {
  readonly id: string;
  readonly version: number;
  readonly content: Note;
}

const checker: DocumentSchemaChecker = createDocumentSchemaChecker(noteSchema);

/** The first field the schema refuses, or null when the note is one this pack accepts. */
export function noteProblem(note: unknown): string | null {
  const [issue] = checker.check(note);
  if (!issue) return null;
  // A note that is not an object at all has no field to name.
  return issue.path ? `${issue.path}: ${issue.message}` : `note: ${issue.message}`;
}

/** A new, empty note. Item ids are the pack's own job; keep them stable. */
export function newNote(title: string): Note {
  return { schema: NOTE_MARKER, title, items: [] };
}

function checked(content: unknown): Note {
  const problem = noteProblem(content);
  if (problem) throw new Error(`This is not a ${NOTE_KIND} note: ${problem}`);
  return content as Note;
}

/** Whether a failed write was refused because the note moved on (HTTP 409 `conflict`). */
export function isConflict(error: unknown): boolean {
  const failure = error as { status?: unknown; code?: unknown } | null;
  return failure?.status === 409 || failure?.code === 'conflict';
}

/** One line for the person: the store's own message, where there is one. */
export function describe(error: unknown, fallback: string): string {
  return error instanceof Error && error.message ? error.message : fallback;
}

/** The notes this pack accepts, and the stored documents it has to skip, and why. */
export interface NotesView {
  readonly notes: LoadedNote[];
  readonly refused: { readonly id: string; readonly problem: string }[];
}

/** Every note in this project. */
export async function loadNotes(documents: ProjectDocumentSurface): Promise<NotesView> {
  const notes: LoadedNote[] = [];
  const refused: { id: string; problem: string }[] = [];
  let cursor: string | undefined;
  do {
    const page = await documents.list(NOTE_KIND, cursor ? { cursor } : {});
    for (const document of page.items) {
      const problem = noteProblem(document.content);
      if (problem) refused.push({ id: document.document_id, problem });
      else notes.push({ id: document.document_id, version: document.version, content: document.content as Note });
    }
    cursor = page.next_cursor ?? undefined;
  } while (cursor);
  return { notes, refused };
}

/**
 * One note on screen. `draft` is what the person typed and has not saved yet, started
 * from stored version `base`; once the stored note's `version` has moved past `base` the
 * person has to choose between the two. A refused or failed write leaves the draft as it is.
 */
export interface NoteRow {
  readonly id: string;
  readonly stored: Note;
  readonly version: number;
  readonly draft: Note | null;
  readonly base: number;
  readonly writing: boolean;
  /** Why the last save or read failed. */
  readonly problem: string | null;
}

/** The note a row shows: the person's draft where there is one. */
export const shownNote = (row: NoteRow): Note => row.draft ?? row.stored;

/** Whether the stored note moved on since this row's draft was started. */
export const movedOn = (row: NoteRow): boolean => row.draft !== null && row.version !== row.base;

export interface NotesState {
  readonly rows: readonly NoteRow[];
  readonly notice: string;
}

/** The panel's notes: `subscribe` and `state` feed React's `useSyncExternalStore`. */
export interface Notes {
  subscribe(listener: () => void): () => void;
  state(): NotesState;
  /** Read the project's notes again. Open drafts stay, on the version they were started from. */
  refresh(): Promise<void>;
  /** Keep the person's text on this note, started from the version it was typed on. */
  edit(id: string, draft: Note): void;
  /** Write the note's draft, then whatever was typed meanwhile, one write at a time. */
  save(id: string): Promise<void>;
  /** Save the draft over the stored note the person was shown (`shown`); if it moved on again, they are shown the newer one instead. */
  keepMine(id: string, shown: number): void;
  /** Drop the draft and show the stored note the person was shown (`shown`). */
  useStored(id: string, shown: number): void;
  create(title: string): Promise<void>;
}

export function createNotes(documents: ProjectDocumentSurface): Notes {
  let state: NotesState = { rows: [], notice: '' };
  const listeners = new Set<() => void>();
  // The notes with a write loop running, so one note never has two writes in flight.
  const running = new Set<string>();
  // Saves and creates so far: a list read that overlapped one may predate it.
  let finished = 0;
  // The newest refresh; the answer to an older one is ignored.
  let newest = 0;

  const set = (change: Partial<NotesState>) => {
    state = { ...state, ...change };
    listeners.forEach((listener) => listener());
  };
  const row = (id: string) => state.rows.find((candidate) => candidate.id === id);
  const patch = (id: string, change: Partial<NoteRow>) =>
    set({ rows: state.rows.map((candidate) => (candidate.id === id ? { ...candidate, ...change } : candidate)) });
  const fresh = (note: LoadedNote): NoteRow => ({
    id: note.id, stored: note.content, version: note.version, draft: null, base: note.version, writing: false, problem: null,
  });

  /** A write was refused: a newer stored note is for the person to settle; anything else is a problem. */
  async function refusal(id: string, error: unknown): Promise<Partial<NoteRow>> {
    if (!isConflict(error)) return { problem: describe(error, 'Could not save the note.') };
    try {
      const latest = await documents.get(id);
      const unchanged = latest.version === row(id)?.version;
      // The note read again is checked like any other.
      return { stored: checked(latest.content), version: latest.version, problem: unchanged ? 'The store refused the save.' : null };
    } catch (reread) {
      return { problem: describe(reread, 'Could not read the stored note.') };
    }
  }

  async function save(id: string): Promise<void> {
    if (running.has(id)) return; // that loop sends the newest draft when its write ends
    running.add(id);
    try {
      // A draft whose base is behind the stored note waits for the person's choice.
      for (let current = row(id); current?.draft && current.version === current.base; current = row(id)) {
        const sent = current.draft;
        patch(id, { writing: true, problem: null });
        try {
          const saved = await documents.update(id, checked(sent), current.version);
          finished += 1;
          const typedSince = row(id)?.draft;
          patch(id, {
            stored: sent, version: saved.version, base: saved.version, writing: false,
            draft: typedSince === sent ? null : typedSince ?? null,
          });
        } catch (error) {
          patch(id, { writing: false, ...(await refusal(id, error)) });
          return;
        }
      }
    } finally {
      running.delete(id);
    }
  }

  return {
    subscribe(listener: () => void) {
      listeners.add(listener);
      return () => { listeners.delete(listener); };
    },
    state: () => state,
    save,

    async refresh() {
      const mine = ++newest;
      let view: NotesView;
      try {
        let seen: number;
        do {
          seen = finished;
          view = await loadNotes(documents);
        } while (seen !== finished && mine === newest);
      } catch (error) {
        if (mine === newest) set({ notice: describe(error, 'Could not read this project\u2019s notes.') });
        return;
      }
      if (mine !== newest) return;
      const drafts = new Map(state.rows.filter((candidate) => candidate.draft).map((candidate) => [candidate.id, candidate]));
      const rows = view.notes.map((note) => {
        const open = drafts.get(note.id);
        return open ? { ...open, stored: note.content, version: note.version, problem: null } : fresh(note);
      });
      // A draft whose note vanished or became unreadable is the only copy of that text.
      for (const open of drafts.values()) {
        if (view.notes.some((note) => note.id === open.id)) continue;
        const unreadable = view.refused.find((note) => note.id === open.id);
        rows.push({ ...open, problem: unreadable ? `The stored note cannot be read: ${unreadable.problem}` : 'This note is no longer stored.' });
      }
      const [first] = view.refused;
      set({
        rows,
        notice: first ? `${view.refused.length} note${view.refused.length === 1 ? '' : 's'} could not be read: ${first.id} ${first.problem}` : '',
      });
    },

    edit(id: string, draft: Note) {
      const current = row(id);
      if (current) patch(id, { draft, base: current.draft ? current.base : current.version });
    },

    keepMine(id: string, shown: number) {
      if (row(id)?.version !== shown) return;
      patch(id, { base: shown });
      void save(id);
    },

    useStored(id: string, shown: number) {
      if (row(id)?.version === shown) patch(id, { draft: null, base: shown, problem: null });
    },

    async create(title: string) {
      try {
        const created = await documents.create(NOTE_KIND, checked(newNote(title)));
        finished += 1;
        const note = fresh({ id: created.document_id, version: created.version, content: newNote(title) });
        set({ rows: row(note.id) ? state.rows : [note, ...state.rows], notice: '' });
      } catch (error) {
        set({ notice: describe(error, 'Could not add a note.') });
      }
    },
  };
}
