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
 * Three rules hold the rest together:
 *
 * - a script is only left for another while it has nothing unresolved in it — no
 *   unsaved words and no unanswered conflict — and the panel says why;
 * - a result that arrives for a script that is no longer open is dropped, so one
 *   script's save is never reported against another;
 * - nothing a person typed or chose is thrown away because a call failed: the
 *   message is shown, and the words and the files stay where they are.
 */
import { useCallback, useEffect, useReducer, useRef, useState } from 'react';
import { createDocumentSchemaChecker } from '@astrid/editor-sdk';
import scriptSchema from '../../schemas/script.v1.json';
import { parseCueFiles, type CueImport } from './cueImport';
import { openPickups, pickupFromLine } from './pickups';
import { parseScriptText, pasteEdits, type PasteNote } from './paste';
import {
  createScript,
  getScript,
  listScripts,
  openScriptStore,
  type ScriptDocuments,
  type ScriptRecord,
  type ScriptSchemaCheck,
  type ScriptStore,
  type ScriptSummary,
} from './records';
import { ScriptEditError, type Script, type ScriptEdit } from './script';
import type { PasteOutcome } from './views/script/ScriptView';
import type { ImportPreview } from './views/start/StartView';

/** The declared format, compiled once: the panel's own check the runtime agrees with. */
const CHECK: ScriptSchemaCheck = createDocumentSchemaChecker(scriptSchema).check;

export type View = 'script' | 'rehearse' | 'pickups';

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
}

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
  /** False while the host has the panel hidden; nothing is read or ticked then. */
  readonly visible: boolean;
}

export interface RecorderSession {
  readonly documents: ScriptDocuments | undefined;
  /** False while the host has the panel hidden. */
  readonly visible: boolean;
  readonly summaries: readonly ScriptSummary[] | null;
  readonly script: Script | null;
  /** The title of the open script, for offering the way back to it. */
  readonly openTitle: string;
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
}

export function useRecorderSession({ documents: surface, projectId, visible }: RecorderSessionProps): RecorderSession {
  const [summaries, setSummaries] = useState<readonly ScriptSummary[] | null>(null);
  const [store, setStore] = useState<ScriptStore | null>(null);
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
  const [, redraw] = useReducer((count: number) => count + 1, 0);
  const open = useRef<ScriptStore | null>(null);
  const openProject = useRef<string | null>(null);
  const conflicted = useRef(false);
  const writes = useRef<Promise<void>>(Promise.resolve());

  // Read now, not when the panel was mounted: the editor can change project, and
  // a panel that remembered its surface would keep writing into the one it left.
  const documents = surface?.();
  const project = projectId?.() ?? null;

  const put = useCallback((next: ScriptStore | null) => {
    open.current = next;
    setStore(next);
  }, []);

  const putConflict = useCallback((next: Conflict | null) => {
    conflicted.current = next !== null;
    setConflict(next);
  }, []);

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

  /** Open one script, leaving whatever is open alone if it cannot be read. */
  const openScript = useCallback(
    async (documentId: string, title: string): Promise<void> => {
      const visibleSurface = surface?.();
      if (visibleSurface === undefined) return;
      let read;
      try {
        read = await getScript(visibleSurface, documentId, CHECK);
      } catch (error) {
        // The script that was open stays open: a failed read is not a reason to
        // put the person's words away.
        setProblems([said(error)]);
        return;
      }
      if (read.status === 'refused') {
        put(null);
        setBroken({ title, problems: read.problems });
        setStarting(false);
        return;
      }
      put(openScriptStore(visibleSurface, read.record, CHECK));
      openProject.current = projectId?.() ?? null;
      setOpenTitle(read.record.script.title);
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
    [surface, projectId, put, putConflict],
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
    const list = await readList(visibleSurface);

    // The person may have changed project without a reload: this script belongs
    // to the project it was opened in, so it is put away rather than written into
    // the one that is open now.
    if (open.current !== null && (projectId?.() ?? null) !== openProject.current) {
      put(null);
      putConflict(null);
      setOpenTitle('');
      setNotice({
        kind: 'held',
        text: 'You are now in a different project. The script that was open belongs to the other one, so it has been put away.',
      });
      openProject.current = projectId?.() ?? null;
    }

    const active = open.current;
    if (active === null) {
      const first = firstToOpen(list);
      if (first !== undefined) await openScript(first.documentId, first.title);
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
        if (open.current !== active) return;
        if (result.status === 'saved') {
          setSave({ kind: 'saved' });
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
        } else if (result.status === 'conflict') {
          setSave({ kind: 'quiet' });
          putConflict({ mine: result.mine.script, theirs: result.theirs.script, problems: result.problems });
        } else {
          setSave({ kind: 'failed', problems: result.problems });
        }
      } catch (error) {
        if (open.current !== active) return;
        setSave({ kind: 'failed', problems: [said(error)] });
      }
    },
    [putConflict],
  );

  const saveSoon = useCallback(
    (active: ScriptStore): Promise<void> => {
      writes.current = writes.current.then(() => write(active));
      return writes.current;
    },
    [write],
  );

  /** The reasons a script cannot be left for another, or `null` when it can. */
  const held = useCallback((): string | null => {
    if (conflicted.current) {
      return 'This script has words and stored words to choose between. Choose Keep mine or Use theirs first, so nothing is lost.';
    }
    if (open.current !== null && open.current.hasDraft()) {
      return 'This script has words that have not been saved yet. Try saving again first, so nothing is lost.';
    }
    return null;
  }, []);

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

  const keepMine = useCallback(async (): Promise<void> => {
    const active = open.current;
    if (active === null) return;
    setSave({ kind: 'saving' });
    try {
      const result = await active.keepMine();
      if (open.current !== active) return;
      if (result.status === 'saved') {
        putConflict(null);
        setProblems([]);
        setNotice(null);
        setSave({ kind: 'saved' });
        setOpenTitle(result.record.script.title);
        redraw();
      } else if (result.status === 'conflict') {
        setSave({ kind: 'quiet' });
        putConflict({ mine: result.mine.script, theirs: result.theirs.script, problems: result.problems });
      } else {
        setSave({ kind: 'failed', problems: result.problems });
      }
    } catch (error) {
      if (open.current !== active) return;
      setSave({ kind: 'failed', problems: [said(error)] });
    }
  }, [putConflict]);

  const useTheirs = useCallback(async (): Promise<void> => {
    const active = open.current;
    if (active === null) return;
    active.discard();
    putConflict(null);
    setSave({ kind: 'quiet' });
    try {
      await active.refresh();
    } catch (error) {
      if (open.current !== active) return;
      setProblems([said(error)]);
    }
    if (open.current !== active) return;
    redraw();
  }, [putConflict]);

  /** Make a new, empty script. The document id is chosen here so a retry finds the same one. */
  const newScript = useCallback(
    async (title = ''): Promise<ScriptStore | null> => {
      const visibleSurface = surface?.();
      if (visibleSurface === undefined) return null;
      const project = projectId?.() ?? null;
      if (project === null) {
        setProblems(['The editor has not said which project this is yet. Try again in a moment.']);
        return null;
      }
      setCreating(true);
      try {
        const created = await createScript(visibleSurface, { kind: 'project', id: project }, CHECK, {
          title,
          documentId: `recorder-script-${crypto.randomUUID()}`,
        });
        if (created.status === 'refused') {
          setProblems(created.problems);
          return null;
        }
        const next = openScriptStore(visibleSurface, created.record, CHECK);
        put(next);
        openProject.current = project;
        setSummaries((previous) => (previous === null ? previous : [...previous, summaryOf(created.record)]));
        setOpenTitle(created.record.script.title);
        setBroken(null);
        putConflict(null);
        setNotice(null);
        setProblems([]);
        setSave({ kind: 'quiet' });
        setStarting(false);
        setView('script');
        setSpot({ mode: 'script', index: 0 });
        setFocusedPickup(null);
        return next;
      } catch (error) {
        // The pasted text is still in the start view: only the reason is added.
        setProblems([said(error)]);
        return null;
      } finally {
        setCreating(false);
      }
    },
    [surface, projectId, put, putConflict],
  );

  const makeScript = useCallback(
    async (text: string): Promise<readonly string[]> => {
      const parsed = parseScriptText(text);
      if (parsed.status === 'refused') return parsed.problems;
      const next = await newScript(parsed.title);
      if (next === null) return ['The script could not be made just now. Your text is still here — try again.'];
      for (const target of pasteEdits(parsed.cards, 0)) next.apply(target);
      const leftOut = notesLine(parsed.notes);
      setNotice(leftOut === null ? null : { kind: 'notes', text: leftOut });
      redraw();
      void saveSoon(next);
      return [];
    },
    [newScript, saveSoon],
  );

  const paste = useCallback(
    async (text: string): Promise<PasteOutcome> => {
      const active = open.current;
      if (active === null) return { problems: ['No script is open.'], notes: [] };
      const parsed = parseScriptText(text);
      if (parsed.status === 'refused') return { problems: parsed.problems, notes: [] };
      const edits = pasteEdits(parsed.cards, active.script().cards.length);
      for (const target of edits) {
        try {
          active.apply(target);
        } catch (error) {
          if (error instanceof ScriptEditError) return { problems: error.problems, notes: parsed.notes };
          throw error;
        }
      }
      redraw();
      void saveSoon(active);
      return { problems: [], notes: parsed.notes };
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
    const next = await newScript(imported.title);
    if (next === null) return;
    for (const target of imported.edits) next.apply(target);
    setPending(null);
    redraw();
    void saveSoon(next);
  }, [pending, newScript, saveSoon]);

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

  return {
    documents,
    visible,
    summaries,
    script,
    openTitle,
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
