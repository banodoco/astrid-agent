/**
 * Everything the Recorder panel remembers, and every rule it follows.
 *
 * The panel is layout; this is the session: which script is open, what the person
 * has typed into it, what the stored document does underneath, and what to say
 * when the two part company.
 *
 * The documents surface and the project are read **at call time**, through the
 * getters the extension hands over, because the editor can change project while
 * this panel stays mounted. The open script belongs to the project it was opened
 * in: when the project moves, it is put away rather than written into.
 *
 * Four rules hold the rest together:
 *
 * - a script is only left for another while it has nothing unresolved in it — no
 *   unsaved words and no unanswered conflict — and the panel says why. The rule
 *   is asked again when a read or a create comes back, not only when it starts,
 *   and only the newest opening, creating or switching is acted on;
 * - a result that arrives for a script that is no longer open is dropped, so one
 *   script's save is never reported against another;
 * - nothing a person typed or chose is thrown away because a call failed: the
 *   message is shown, and the words and the files stay where they are. What is
 *   typed lives here (`typed.ts`), not in the views;
 * - what is unsaved or being written is reported to the editor, so leaving is
 *   guarded by the host and not only by this panel.
 */
import { useCallback, useEffect, useReducer, useRef, useState } from 'react';
import { createDocumentSchemaChecker, type ExtensionPendingWorkService } from '@astrid/editor-sdk';
import scriptSchema from '../../schemas/script.v1.json';
import { parseCueFiles, type CueImport } from './cueImport';
import { openPickups, pickupFromLine } from './pickups';
import { parseScriptText, pasteEdits, pasteIntoScript, type PasteNote } from './paste';
import {
  createScript,
  getScript,
  listScripts,
  openScriptStore,
  scriptDocumentProblems,
  type ScriptConflict,
  type ScriptDocuments,
  type ScriptRecord,
  type ScriptSchemaCheck,
  type ScriptStore,
  type ScriptSummary,
  type StoreDecision,
} from './records';
import { ScriptEditError, applyEdit, emptyScript, type Script, type ScriptEdit } from './script';
import { createTyped, type FieldDraft, type Typed } from './typed';
import type { PasteOutcome } from './views/script/ScriptView';
import type { ImportPreview } from './views/start/StartView';

/** The declared format, compiled once: the panel's own check the runtime agrees with. */
const CHECK: ScriptSchemaCheck = createDocumentSchemaChecker(scriptSchema).check;

export type View = 'script' | 'rehearse' | 'record' | 'pickups';

/** Where the reader had got to, which survives leaving the Rehearse view. */
export interface RehearseSpot {
  readonly mode: 'script' | 'pickups';
  readonly index: number;
}

/** What the quiet line beside the views says about the last save. */
export type SaveState =
  | { readonly kind: 'quiet' }
  | { readonly kind: 'saving' }
  | { readonly kind: 'saved' }
  | { readonly kind: 'failed'; readonly problems: readonly string[] };

/** A save that found the stored script changed: both versions, and the two ways out. */
export interface Conflict {
  readonly mine: Script;
  readonly theirs: Script;
  readonly problems: readonly string[];
  /** The conflict as the store reported it: what a choice has to name to be about this one. */
  readonly shown: ScriptConflict;
}

/**
 * Whether the open script is stored exactly as it is shown, which is what a
 * recording has to start from. `ok` carries the stored script and its version, so
 * what a take says it read is what the project holds.
 */
export type ReadyToRecord =
  | { readonly ok: true; readonly documentId: string; readonly version: number; readonly script: Script }
  | { readonly ok: false; readonly problems: readonly string[] };

const HELD_CONFLICT =
  'This script has words and stored words to choose between. Choose Keep mine or Use theirs first, so nothing is lost.';
const HELD_TYPED =
  'This script has words you were typing that are not stored yet. Finish them or let them go first, so nothing is lost.';

/** A script that cannot be opened, named and left exactly as it is. */
export interface Broken {
  readonly title: string;
  readonly problems: readonly string[];
}

/**
 * A quiet line above the views, and who it is for. A save clears the one it
 * answers — the reader was told their words would be kept — and leaves the
 * others alone, so an answer to one action is not wiped by an unrelated write.
 */
interface Notice {
  readonly kind: 'kept-draft' | 'pickup' | 'held' | 'notes';
  readonly text: string;
}

export interface RecorderSessionProps {
  /** The documents surface, read now rather than remembered, or `undefined` when there is none. */
  readonly documents?: () => ScriptDocuments | undefined;
  /** The project this editor has open, or `null` while it is still starting up. */
  readonly projectId?: () => string | null;
  /** The editor's service for saying what is being written or unsaved, read now rather than remembered. */
  readonly pendingWork?: () => ExtensionPendingWorkService | undefined;
  /** False while the host has the panel hidden; nothing is read or ticked then. */
  readonly visible: boolean;
}

export interface RecorderSession {
  readonly documents: ScriptDocuments | undefined;
  /** False while the host has the panel hidden. */
  readonly visible: boolean;
  readonly summaries: readonly ScriptSummary[] | null;
  readonly script: Script | null;
  /** The open script's document, which the picker selects by. */
  readonly openId: string | null;
  /** The title of the open script, for offering the way back to it. */
  readonly openTitle: string;
  /** What is typed and not yet stored, kept above the views. */
  readonly typed: Typed;
  /** Words typed for an item that is no longer in the script, to copy or discard. */
  readonly orphans: readonly FieldDraft[];
  discardOrphan: (draft: FieldDraft) => void;
  readonly broken: Broken | null;
  readonly view: View;
  readonly spot: RehearseSpot;
  readonly save: SaveState;
  readonly conflict: Conflict | null;
  readonly problems: readonly string[];
  readonly notice: string | null;
  readonly preview: ImportPreview | null;
  readonly creating: boolean;
  /** True while the start view is showing, whether or not a script is open. */
  readonly starting: boolean;
  /** The pickup the Pickups view should put the person on, once. */
  readonly focusedPickup: string | null;
  readonly openCount: number;
  showView: (view: View) => void;
  showSpot: (spot: RehearseSpot) => void;
  edit: (target: ScriptEdit) => readonly string[];
  paste: (text: string) => Promise<PasteOutcome>;
  pickup: (lineId: string) => void;
  openScript: (documentId: string, title: string) => void;
  startScript: () => void;
  backToScript: () => void;
  makeScript: (text: string) => Promise<readonly string[]>;
  readFiles: (cues: string, pickups: string | null) => void;
  createImported: () => Promise<void>;
  cancelImport: () => void;
  keepMine: () => Promise<void>;
  useTheirs: () => Promise<void>;
  refresh: () => Promise<void>;
  retrySave: () => void;
  /** Store what is unsaved and say which script, at which version, is ready to be recorded. */
  readyToRecord: () => Promise<ReadyToRecord>;
}

/** What making a script came to. */
type Made =
  | { readonly kind: 'refused'; readonly problems: readonly string[] }
  | { readonly kind: 'failed' }
  | { readonly kind: 'made'; readonly opened: boolean };

export function useRecorderSession({
  documents: surface,
  projectId,
  pendingWork,
  visible,
}: RecorderSessionProps): RecorderSession {
  const [summaries, setSummaries] = useState<readonly ScriptSummary[] | null>(null);
  const [store, setStore] = useState<ScriptStore | null>(null);
  const [openId, setOpenId] = useState<string | null>(null);
  const [openTitle, setOpenTitle] = useState('');
  const [broken, setBroken] = useState<Broken | null>(null);
  const [view, setView] = useState<View>('script');
  const [spot, setSpot] = useState<RehearseSpot>({ mode: 'script', index: 0 });
  const [save, setSave] = useState<SaveState>({ kind: 'quiet' });
  const [conflict, setConflict] = useState<Conflict | null>(null);
  const [problems, setProblems] = useState<readonly string[]>([]);
  const [notice, setNotice] = useState<Notice | null>(null);
  const [pending, setPending] = useState<CueImport | null>(null);
  const [creating, setCreating] = useState(false);
  const [starting, setStarting] = useState(false);
  const [focusedPickup, setFocusedPickup] = useState<string | null>(null);
  const [typed] = useState(createTyped);
  const [, redraw] = useReducer((count: number) => count + 1, 0);
  const open = useRef<ScriptStore | null>(null);
  const openProject = useRef<string | null>(null);
  const conflicted = useRef<Conflict | null>(null);
  const writes = useRef<Promise<void>>(Promise.resolve());
  // What the newest save came to, for a caller that has to know before it goes on.
  const lastSave = useRef<StoreDecision | null>(null);
  // Opening, creating and leaving are numbered: a read or a create that comes back
  // after a newer one was asked for is no longer what the person wants.
  const latest = useRef(0);
  const making = useRef(false);
  // A create that was sent and not confirmed: its id and what it carried, so a retry
  // finds the script that may have landed instead of making a second.
  const attempt = useRef<{ readonly source: unknown; readonly id: string; readonly content: Script } | null>(null);

  // Read now, not when the panel was mounted: the editor can change project, and
  // a panel that remembered its surface would keep writing into the one it left.
  const documents = surface?.();

  const put = useCallback((next: ScriptStore | null) => {
    open.current = next;
    setStore(next);
  }, []);

  const putConflict = useCallback((next: Conflict | null) => {
    conflicted.current = next;
    setConflict(next);
  }, []);

  /** The conflict a store reported, as the panel keeps and shows it. */
  const conflictOf = (result: ScriptConflict): Conflict => ({
    mine: result.mine.script,
    theirs: result.theirs.script,
    problems: result.problems,
    shown: result,
  });

  // What is typed lives here, not in a view: anything that changes it draws again.
  useEffect(() => typed.subscribe(redraw), [typed]);

  /** The reasons a script cannot be left for another, or `null` when it can. */
  const held = useCallback((): string | null => {
    if (conflicted.current !== null) return HELD_CONFLICT;
    if (open.current !== null && open.current.hasDraft()) {
      return 'This script has words that have not been saved yet. Try saving again first, so nothing is lost.';
    }
    if (open.current !== null && typed.waiting(open.current.documentId, open.current.script()).length > 0) {
      return HELD_TYPED;
    }
    return null;
  }, [typed]);

  /** Every script in the project, or nothing and the reason it could not be read. */
  const readList = useCallback(
    async (visibleSurface: ScriptDocuments): Promise<readonly ScriptSummary[]> => {
      try {
        const list = await listScripts(visibleSurface);
        setSummaries(list);
        return list;
      } catch (error) {
        setProblems([said(error)]);
        return [];
      }
    },
    [],
  );

  /** Put a script in front of the person, with nothing carried over from the one before. */
  const show = useCallback(
    (visibleSurface: ScriptDocuments, record: ScriptRecord): void => {
      put(openScriptStore(visibleSurface, record, CHECK));
      openProject.current = projectId?.() ?? null;
      setOpenId(record.documentId);
      setOpenTitle(record.script.title);
      setBroken(null);
      putConflict(null);
      setNotice(null);
      setProblems([]);
      setSave({ kind: 'quiet' });
      setStarting(false);
      setView('script');
      setSpot({ mode: 'script', index: 0 });
      setFocusedPickup(null);
    },
    [projectId, put, putConflict],
  );

  /** Open one script, leaving whatever is open alone if it cannot be read. */
  const openScript = useCallback(
    async (documentId: string, title: string): Promise<void> => {
      const visibleSurface = surface?.();
      if (visibleSurface === undefined) return;
      const ticket = ++latest.current;
      let read;
      try {
        read = await getScript(visibleSurface, documentId, CHECK);
      } catch (error) {
        // The script that was open stays open: a failed read is not a reason to
        // put the person's words away.
        if (latest.current === ticket) setProblems([said(error)]);
        return;
      }
      if (latest.current !== ticket) return;
      // Words may have been typed into the open script while this was being read.
      const reason = held();
      if (reason !== null) {
        setNotice({ kind: 'held', text: reason });
        return;
      }
      if (read.status === 'refused') {
        put(null);
        setOpenId(null);
        setBroken({ title, problems: read.problems });
        setStarting(false);
        return;
      }
      show(visibleSurface, read.record);
    },
    [surface, held, put, show],
  );

  /** The script to show first: the most recently written one that is not put away. */
  const firstToOpen = (list: readonly ScriptSummary[]): ScriptSummary | undefined =>
    [...list]
      .filter((summary) => summary.archivedAt === null)
      .sort((left, right) => right.updatedAt.localeCompare(left.updatedAt))[0];

  /**
   * Read the list and the open script again, and open the first script of the
   * project when nothing is open. A draft is never replaced. Run on open, when
   * the panel is shown again, and when the window comes back.
   */
  const refresh = useCallback(async (): Promise<void> => {
    const visibleSurface = surface?.();
    if (visibleSurface === undefined) return;
    const asked = latest.current;
    const list = await readList(visibleSurface);

    // The person may have changed project without a reload: this script belongs
    // to the project it was opened in, so it is put away rather than written into
    // the one that is open now.
    if (open.current !== null && (projectId?.() ?? null) !== openProject.current) {
      const unsaved = open.current.hasDraft() || conflicted.current !== null;
      put(null);
      setOpenId(null);
      putConflict(null);
      setOpenTitle('');
      setNotice({
        kind: 'held',
        text:
          'You are now in a different project. The script that was open belongs to the other one, so it has been put away.' +
          (unsaved ? ' Words in it that had not been saved were not written to this project.' : ''),
      });
      openProject.current = projectId?.() ?? null;
    }

    const active = open.current;
    if (active === null) {
      const first = firstToOpen(list);
      // Nothing the person asked for in the meantime is overruled by this.
      if (first !== undefined && latest.current === asked) await openScript(first.documentId, first.title);
      return;
    }
    try {
      const result = await active.refresh();
      // The person may have moved on while this was in flight: a late answer is
      // about a script nobody is looking at, so it is not reported at all.
      if (open.current !== active) return;
      if (result.status === 'reloaded') {
        setProblems([]);
        setNotice(null);
        redraw();
      } else if (result.status === 'kept-draft') {
        setNotice({
          kind: 'kept-draft',
          text:
            'The stored script changed while you had words that were not saved yet. Your words are still here. ' +
            'Saving keeps them, and if they clash with what is stored you will be asked which to keep.',
        });
      } else if (result.status === 'refused') {
        setProblems(result.problems);
      }
    } catch (error) {
      if (open.current !== active) return;
      setProblems([said(error)]);
    }
  }, [surface, projectId, readList, openScript, put, putConflict]);

  /** What a save, or a choice about a conflict, came to. */
  const settle = useCallback(
    (active: ScriptStore, result: StoreDecision): void => {
      lastSave.current = result;
      if (open.current !== active) return;
      if (result.status === 'saved' || result.status === 'reloaded') {
        setSave(result.status === 'saved' ? { kind: 'saved' } : { kind: 'quiet' });
        putConflict(null);
        setProblems([]);
        setNotice((current) => (current?.kind === 'kept-draft' ? null : current));
        setOpenTitle(result.record.script.title);
        setSummaries((previous) =>
          previous?.map((summary) =>
            summary.documentId === result.record.documentId
              ? { ...summary, title: result.record.script.title, version: result.record.version }
              : summary,
          ) ?? previous,
        );
        redraw();
      } else if (result.status === 'conflict') {
        setSave({ kind: 'quiet' });
        putConflict(conflictOf(result));
      } else {
        setSave({ kind: 'failed', problems: result.problems });
      }
    },
    [putConflict],
  );

  /** One save at a time, in the order they were asked for, so two edits cannot race. */
  const write = useCallback(
    async (active: ScriptStore): Promise<void> => {
      if (open.current !== active) return;
      setSave({ kind: 'saving' });
      try {
        await active.refresh();
        if (open.current !== active) return;
        let result = await active.save();
        // An edit made while that write was in flight is still a draft: send it.
        while (result.status === 'saved' && active.hasDraft()) {
          result = await active.save();
          if (open.current !== active) return;
        }
        settle(active, result);
      } catch (error) {
        if (open.current !== active) return;
        lastSave.current = { status: 'refused', problems: [said(error)] };
        setSave({ kind: 'failed', problems: [said(error)] });
      }
    },
    [settle],
  );

  const saveSoon = useCallback(
    (active: ScriptStore): Promise<void> => {
      writes.current = writes.current.then(() => write(active));
      return writes.current;
    },
    [write],
  );

  const readyToRecord = useCallback(async (): Promise<ReadyToRecord> => {
    const active = open.current;
    if (active === null) return { ok: false, problems: ['No script is open.'] };
    // Words waiting on a choice or a refusal are not stored, and recording would
    // freeze a script that is not the one on screen.
    if (conflicted.current !== null) return { ok: false, problems: [HELD_CONFLICT] };
    if (typed.waiting(active.documentId, active.script()).length > 0) return { ok: false, problems: [HELD_TYPED] };
    lastSave.current = null;
    await saveSoon(active);
    const result = lastSave.current as StoreDecision | null;
    if (open.current !== active || result === null) {
      return { ok: false, problems: ['The script changed while it was being saved, so nothing was recorded. Try again.'] };
    }
    if (result.status === 'saved' || result.status === 'reloaded') {
      return { ok: true, documentId: active.documentId, version: result.record.version, script: result.record.script };
    }
    if (result.status === 'conflict') {
      return {
        ok: false,
        problems: [
          'This script was changed somewhere else while you were editing it, so nothing was recorded. Choose Keep mine or Use theirs in Script first.',
          ...result.problems,
        ],
      };
    }
    return { ok: false, problems: ['The script could not be saved, so nothing was recorded.', ...result.problems] };
  }, [saveSoon, typed]);

  /** Apply one edit to the open script. The reasons come back, so a field can say them. */
  const edit = useCallback(
    (target: ScriptEdit): readonly string[] => {
      const active = open.current;
      if (active === null) return ['No script is open.'];
      try {
        active.apply(target);
      } catch (error) {
        if (error instanceof ScriptEditError) return error.problems;
        throw error;
      }
      redraw();
      void saveSoon(active);
      return [];
    },
    [saveSoon],
  );

  /** Say what a choice came to, and send whatever was typed while it was being made. */
  const decided = useCallback(
    async (active: ScriptStore, choose: (shown: ScriptConflict) => Promise<StoreDecision>): Promise<void> => {
      const shown = conflicted.current;
      if (shown === null) return;
      setSave({ kind: 'saving' });
      try {
        const result = await choose(shown.shown);
        settle(active, result);
        if (open.current === active && result.status !== 'conflict' && active.hasDraft()) void saveSoon(active);
      } catch (error) {
        if (open.current !== active) return;
        setSave({ kind: 'failed', problems: [said(error)] });
      }
    },
    [settle, saveSoon],
  );

  const keepMine = useCallback(async (): Promise<void> => {
    const active = open.current;
    if (active !== null) await decided(active, (shown) => active.keepMine(shown));
  }, [decided]);

  const useTheirs = useCallback(async (): Promise<void> => {
    const active = open.current;
    if (active !== null) await decided(active, (shown) => active.useTheirs(shown));
  }, [decided]);

  /**
   * Make one complete script, once. What is sent is checked as a whole first, so
   * nothing is created that the schema would refuse, and nothing is created empty
   * and filled in afterwards. The id is kept until the create is confirmed, so a
   * retry after a lost answer finds the same script.
   */
  const makeComplete = useCallback(
    async (source: unknown, title: string, edits: readonly ScriptEdit[]): Promise<Made> => {
      const visibleSurface = surface?.();
      if (visibleSurface === undefined || making.current) return { kind: 'failed' };
      const subjectId = projectId?.() ?? null;
      if (subjectId === null) {
        setProblems(['The editor has not said which project this is yet. Try again in a moment.']);
        return { kind: 'failed' };
      }
      // A new script never takes the place of one with words not stored yet.
      const reason = held();
      if (reason !== null) return { kind: 'refused', problems: [reason] };
      const earlier = attempt.current;
      let content: Script;
      if (earlier !== null && earlier.source === source) {
        // The same words again: the very script that was sent, ids and all, so a
        // retry after a lost answer finds it rather than making another.
        content = earlier.content;
      } else {
        try {
          content = edits.reduce<Script>(
            (script, target) => applyEdit(script, target),
            emptyScript({ kind: 'project', id: subjectId }, { title }),
          );
        } catch (error) {
          if (error instanceof ScriptEditError) return { kind: 'refused', problems: error.problems };
          throw error;
        }
        const invalid = scriptDocumentProblems(content, CHECK);
        if (invalid.length > 0) return { kind: 'refused', problems: invalid };
      }

      const ticket = ++latest.current;
      const id = earlier?.id ?? `recorder-script-${crypto.randomUUID()}`;
      attempt.current = { source, id, content };
      making.current = true;
      setCreating(true);
      try {
        const created = await createScript(visibleSurface, { kind: 'project', id: subjectId }, CHECK, {
          content,
          documentId: id,
          earlier: earlier === null || earlier.source === source ? undefined : earlier.content,
        });
        if (created.status === 'refused') {
          attempt.current = null;
          return { kind: 'refused', problems: created.problems };
        }
        attempt.current = null;
        setSummaries((previous) =>
          previous === null || previous.some((summary) => summary.documentId === created.record.documentId)
            ? previous
            : [...previous, summaryOf(created.record)],
        );
        // It is stored either way. Whether it is shown depends on what was asked
        // for since, and on whether the script open now has words that need it.
        if (latest.current !== ticket) return { kind: 'made', opened: false };
        const now = held();
        if (now !== null) {
          setNotice({ kind: 'held', text: `The new script is made and is in the list. ${now}` });
          return { kind: 'made', opened: false };
        }
        show(visibleSurface, created.record);
        return { kind: 'made', opened: true };
      } catch (error) {
        // The pasted text is still in the start view: only the reason is added.
        setProblems([said(error)]);
        return { kind: 'failed' };
      } finally {
        making.current = false;
        setCreating(false);
      }
    },
    [surface, projectId, held, show],
  );

  const makeScript = useCallback(
    async (text: string): Promise<readonly string[]> => {
      const parsed = parseScriptText(text);
      if (parsed.status === 'refused') return parsed.problems;
      const made = await makeComplete(text, parsed.title, pasteEdits(parsed.cards, 0));
      if (made.kind === 'refused') return made.problems;
      if (made.kind === 'failed') return ['The script could not be made just now. Your text is still here — try again.'];
      const leftOut = notesLine(parsed.notes);
      if (made.opened && leftOut !== null) setNotice({ kind: 'notes', text: leftOut });
      return [];
    },
    [makeComplete],
  );

  const paste = useCallback(
    async (text: string): Promise<PasteOutcome> => {
      const active = open.current;
      if (active === null) return { problems: ['No script is open.'], notes: [] };
      const pasted = pasteIntoScript(active.script(), text);
      if (pasted.status === 'refused') return { problems: pasted.problems, notes: [] };
      // The whole script that would result is checked before anything is applied,
      // so a paste the schema would refuse leaves the script and the box alone.
      let next = active.script();
      try {
        for (const target of pasted.edits) next = applyEdit(next, target);
      } catch (error) {
        if (error instanceof ScriptEditError) return { problems: error.problems, notes: pasted.notes };
        throw error;
      }
      const invalid = scriptDocumentProblems(next, CHECK);
      if (invalid.length > 0) return { problems: invalid, notes: pasted.notes };
      for (const target of pasted.edits) active.apply(target);
      redraw();
      void saveSoon(active);
      return { problems: [], notes: pasted.notes };
    },
    [saveSoon],
  );

  /**
   * The one action a line carries: make a pickup of it, or — when it already has
   * one open — say so and take the person to it rather than making a second.
   */
  const pickupAction = useCallback(
    (lineId: string): void => {
      const active = open.current;
      if (active === null) return;
      const existing = openPickups(active.script()).find((pickup) => pickup.line_id === lineId);
      if (existing !== undefined) {
        setFocusedPickup(existing.id);
        setView('pickups');
        return;
      }
      const refused = edit({ op: 'insert-pickup', pickup: pickupFromLine(active.script(), lineId), at: active.script().pickups.length });
      if (refused.length > 0) {
        setProblems(refused);
        return;
      }
      setNotice({ kind: 'pickup', text: 'Pickup made. It is in Pickups, with the words it reads.' });
    },
    [edit],
  );

  /** The two files, read and turned into what an import would make. Nothing is created yet. */
  const readFiles = useCallback((cues: string, pickups: string | null): void => {
    let cueValue: unknown;
    let pickupValue: unknown = [];
    try {
      cueValue = JSON.parse(cues);
      if (pickups !== null) pickupValue = JSON.parse(pickups);
    } catch (error) {
      setPending(null);
      setProblems([`Those files are not JSON: ${said(error)}`]);
      return;
    }
    const result = parseCueFiles(cueValue, pickupValue);
    if (result.status === 'refused') {
      setPending(null);
      setProblems(result.problems);
      return;
    }
    setProblems([]);
    setPending(result);
  }, []);

  const createImported = useCallback(async (): Promise<void> => {
    const imported = pending;
    if (imported === null) return;
    const made = await makeComplete(imported, imported.title, imported.edits);
    if (made.kind === 'refused') setProblems(made.problems);
    if (made.kind === 'made') setPending(null);
  }, [pending, makeComplete]);

  /** Read when the panel is shown again, and whenever the window comes back. */
  useEffect(() => {
    if (surface === undefined || !visible) return;
    let live = true;
    void (async () => {
      await refresh();
      if (!live) return;
    })();
    const onFocus = (): void => void refresh();
    window.addEventListener('focus', onFocus);
    return () => {
      live = false;
      window.removeEventListener('focus', onFocus);
    };
  }, [surface, visible, refresh]);

  const script = store?.script() ?? null;
  const openCount = script === null ? 0 : openPickups(script).length;
  const orphans = script === null || openId === null ? [] : typed.orphans(openId, script);

  // Tell the editor, so leaving is guarded there as well: words not stored yet,
  // a choice not made, or a write that has not come back.
  const unsaved = (store?.hasDraft() ?? false) || conflict !== null || typed.unsaved();
  const writing = save.kind === 'saving' || creating;
  useEffect(() => {
    pendingWork?.()?.report({ writing, unsaved });
  }, [pendingWork, writing, unsaved]);
  useEffect(
    () => () => {
      pendingWork?.()?.report({ writing: false, unsaved: false });
    },
    [pendingWork],
  );

  return {
    documents,
    visible,
    summaries,
    script,
    openId,
    openTitle,
    typed,
    orphans,
    discardOrphan: (draft: FieldDraft) => typed.close(draft),
    broken,
    view,
    spot,
    save,
    conflict,
    problems,
    notice: notice?.text ?? null,
    preview: pending === null ? null : previewOf(pending),
    creating,
    starting,
    focusedPickup,
    openCount,
    showView: setView,
    showSpot: setSpot,
    edit,
    paste,
    pickup: pickupAction,
    openScript: (documentId: string, title: string) => {
      if (documentId === open.current?.documentId) return;
      const reason = held();
      if (reason !== null) {
        setNotice({ kind: 'held', text: reason });
        return;
      }
      void openScript(documentId, title);
    },
    startScript: () => {
      setStarting(true);
      setPending(null);
      setProblems([]);
      setNotice(null);
    },
    backToScript: () => {
      latest.current += 1;
      setStarting(false);
      setPending(null);
      setProblems([]);
    },
    makeScript,
    readFiles,
    createImported,
    cancelImport: () => {
      setPending(null);
      setProblems([]);
    },
    keepMine,
    useTheirs,
    refresh,
    retrySave: () => {
      const active = open.current;
      if (active !== null) void saveSoon(active);
    },
    readyToRecord,
  };
}

/** What the last paste left out, as one quiet line, or `null` when it left nothing out. */
function notesLine(notes: readonly PasteNote[]): string | null {
  if (notes.length === 0) return null;
  return `${notes.length} line${notes.length === 1 ? '' : 's'} of the pasted text were not used; the cards below are what came across.`;
}

/** What an import will make, read off the edits it would apply. */
function previewOf(imported: CueImport): ImportPreview {
  const cards = imported.edits.flatMap((target) =>
    target.op === 'insert-card'
      ? [{ label: target.card.label, title: target.card.title, lines: target.card.lines.length }]
      : [],
  );
  return {
    title: imported.title,
    cards,
    pickups: imported.edits.filter((target) => target.op === 'insert-pickup').length,
    dropped: imported.dropped,
  };
}

function summaryOf(record: ScriptRecord): ScriptSummary {
  return {
    documentId: record.documentId,
    version: record.version,
    title: record.script.title,
    archivedAt: record.script.archived_at,
    updatedAt: record.updatedAt,
  };
}

export function said(error: unknown): string {
  return error instanceof Error ? error.message : String(error);
}
