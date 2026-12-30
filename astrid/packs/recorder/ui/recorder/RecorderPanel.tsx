/**
 * The Recorder panel: one script at a time, read three ways.
 *
 * Script, Rehearse and Pickups are three views of the same stored document. The
 * panel owns no format: every read and every write goes through `records.ts`,
 * which is where the version, the draft and the conflict rule live. What the
 * panel adds is the everyday behaviour of an editor surface —
 *
 * - it reads on open, on window focus and before each save, and a refresh never
 *   replaces words that have not been saved;
 * - an edit is stored as a patch, so an edit made to a script the agent (or
 *   anyone else) changed in the meantime can be replayed on top of it, and when
 *   it cannot, both versions are shown rather than one being chosen for you;
 * - a document this pack cannot read is named with its reasons and never
 *   rewritten.
 *
 * There is no recording in this version: no camera, no microphone, no takes, and
 * nothing here offers or promises any.
 */
import { useCallback, useEffect, useReducer, useRef, useState, type ReactNode } from 'react';
import { createDocumentSchemaChecker, type PanelRenderProps } from '@astrid/editor-sdk';
import scriptSchema from '../../schemas/script.v1.json';
import { parseCueFiles, type CueImport } from './cueImport';
import { openPickups } from './pickups';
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
import { PickupsView } from './views/pickups/PickupsView';
import { RehearseView } from './views/rehearse/RehearseView';
import { ScriptView, type PasteOutcome } from './views/script/ScriptView';
import { StartView, type ImportPreview } from './views/start/StartView';

// Semantic Astrid tokens only: this panel ships inside the editor surface and
// must follow the app's light and dark themes without its own palette.
const ICON_BUTTON = 'flex h-7 w-7 shrink-0 items-center justify-center rounded-full text-foreground hover:bg-accent focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring';
const QUIET_BUTTON = 'rounded-sm px-1.5 py-0.5 text-[11px] text-muted-foreground hover:bg-accent hover:text-foreground focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring';
const PRIMARY_BUTTON = 'rounded-sm bg-primary px-1.5 py-0.5 text-[11px] font-medium text-primary-foreground hover:opacity-90 focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring';
const FIELD = 'rounded-sm border border-border bg-background px-1 py-0.5 text-[11px] focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring';

/** The declared format, compiled once: the panel's own check the runtime agrees with. */
const CHECK: ScriptSchemaCheck = createDocumentSchemaChecker(scriptSchema).check;

type View = 'script' | 'rehearse' | 'pickups';

const VIEWS: readonly { readonly key: View; readonly label: string }[] = [
  { key: 'script', label: 'Script' },
  { key: 'rehearse', label: 'Rehearse' },
  { key: 'pickups', label: 'Pickups' },
];

/**
 * What the host must hand the panel: the documents surface and a way to name the
 * project. The panel render props themselves carry neither, so `extension.tsx`
 * reads both off the extension context at activation.
 */
export interface RecorderPanelProps extends PanelRenderProps {
  readonly documents?: ScriptDocuments;
  /** The project this editor has open, or `null` while it is still starting up. */
  readonly projectId?: () => string | null;
}

export function RecorderPanel({ documents, projectId, fullscreen, visible }: RecorderPanelProps) {
  const inFullscreen = fullscreen?.active === true;
  const [summaries, setSummaries] = useState<readonly ScriptSummary[] | null>(null);
  const [store, setStore] = useState<ScriptStore | null>(null);
  const [broken, setBroken] = useState<{ readonly title: string; readonly problems: readonly string[] } | null>(null);
  const [view, setView] = useState<View>('script');
  const [save, setSave] = useState<SaveState>({ kind: 'quiet' });
  const [conflict, setConflict] = useState<Conflict | null>(null);
  const [problems, setProblems] = useState<readonly string[]>([]);
  const [notice, setNotice] = useState<string | null>(null);
  const [pending, setPending] = useState<CueImport | null>(null);
  const [creating, setCreating] = useState(false);
  const [, redraw] = useReducer((count: number) => count + 1, 0);
  const open = useRef<ScriptStore | null>(null);
  const writes = useRef<Promise<void>>(Promise.resolve());

  const put = useCallback((next: ScriptStore | null) => {
    open.current = next;
    setStore(next);
  }, []);

  /** Every script in the project, newest first, with a failure only clearing nothing. */
  const readList = useCallback(async (): Promise<readonly ScriptSummary[]> => {
    if (documents === undefined) return [];
    try {
      const list = await listScripts(documents);
      setSummaries(list);
      setProblems([]);
      return list;
    } catch (error) {
      setProblems([said(error)]);
      return [];
    }
  }, [documents]);

  const openOne = useCallback(
    async (documentId: string, title: string): Promise<void> => {
      if (documents === undefined) return;
      const read = await getScript(documents, documentId, CHECK);
      if (read.status === 'refused') {
        put(null);
        setBroken({ title, problems: read.problems });
        return;
      }
      put(openScriptStore(documents, read.record, CHECK));
      setBroken(null);
      setConflict(null);
      setNotice(null);
      setProblems([]);
      setSave({ kind: 'quiet' });
    },
    [documents, put],
  );

  /** Read the list and the open script again. A draft is never replaced. */
  const refresh = useCallback(async (): Promise<void> => {
    await readList();
    const active = open.current;
    if (active === null) return;
    try {
      const result = await active.refresh();
      if (result.status === 'reloaded') {
        setProblems([]);
        setNotice(null);
        redraw();
      } else if (result.status === 'kept-draft') {
        setNotice('The stored script changed while you had unsaved words. Nothing was replaced; saving will put your words over it.');
      } else if (result.status === 'refused') {
        setProblems(result.problems);
      }
    } catch (error) {
      setProblems([said(error)]);
    }
  }, [readList]);

  /** One save at a time, in the order they were asked for, so two edits cannot race. */
  const write = useCallback(async (active: ScriptStore): Promise<void> => {
    setSave({ kind: 'saving' });
    try {
      await active.refresh();
      let result = await active.save();
      // An edit made while that write was in flight is still a draft: send it.
      while (result.status === 'saved' && active.hasDraft()) result = await active.save();
      if (result.status === 'saved') {
        setSave({ kind: 'saved' });
        setConflict(null);
        setProblems([]);
        setNotice(null);
        setSummaries((previous) =>
          previous?.map((summary) =>
            summary.documentId === result.record.documentId
              ? { ...summary, title: result.record.script.title, version: result.record.version }
              : summary,
          ) ?? previous,
        );
      } else if (result.status === 'conflict') {
        setSave({ kind: 'quiet' });
        setConflict({ mine: result.mine.script, theirs: result.theirs.script, problems: result.problems });
      } else {
        setSave({ kind: 'failed', problems: result.problems });
      }
    } catch (error) {
      setSave({ kind: 'failed', problems: [said(error)] });
    }
  }, []);

  const saveSoon = useCallback(
    (active: ScriptStore): Promise<void> => {
      writes.current = writes.current.then(() => write(active));
      return writes.current;
    },
    [write],
  );

  /** Apply one edit to the open script. The reasons come back, so a field can say them. */
  const edit = useCallback(
    (target: ScriptEdit): readonly string[] => {
      const active = open.current;
      if (active === null) return ['no script is open'];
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
      if (result.status === 'saved') {
        setConflict(null);
        setProblems([]);
        setNotice(null);
        setSave({ kind: 'saved' });
        redraw();
      } else if (result.status === 'conflict') {
        setSave({ kind: 'quiet' });
        setConflict({ mine: result.mine.script, theirs: result.theirs.script, problems: result.problems });
      } else {
        setSave({ kind: 'failed', problems: result.problems });
      }
    } catch (error) {
      setSave({ kind: 'failed', problems: [said(error)] });
    }
  }, []);

  const useTheirs = useCallback(async (): Promise<void> => {
    const active = open.current;
    if (active === null) return;
    active.discard();
    setConflict(null);
    setSave({ kind: 'quiet' });
    await active.refresh();
    redraw();
  }, []);

  /** A new, empty script. The document id is chosen here so a retry finds the same one. */
  const newScript = useCallback(async (title = ''): Promise<ScriptStore | null> => {
    if (documents === undefined) return null;
    const project = projectId?.() ?? null;
    if (project === null) {
      setProblems(['The editor has not said which project this is yet. Try again in a moment.']);
      return null;
    }
    setCreating(true);
    try {
      // The id is chosen here rather than by the runtime, so a retry finds the
      // script it already made instead of making a second one.
      const created = await createScript(documents, { kind: 'project', id: project }, CHECK, {
        title,
        documentId: `recorder-script-${crypto.randomUUID()}`,
      });
      if (created.status === 'refused') {
        setProblems(created.problems);
        return null;
      }
      const next = openScriptStore(documents, created.record, CHECK);
      put(next);
      setSummaries((previous) => (previous === null ? previous : [...previous, summaryOf(created.record)]));
      setBroken(null);
      setConflict(null);
      setNotice(null);
      setProblems([]);
      setSave({ kind: 'quiet' });
      setView('script');
      return next;
    } finally {
      setCreating(false);
    }
  }, [documents, projectId, put]);

  const makeScript = useCallback(
    async (text: string): Promise<readonly string[]> => {
      if (documents === undefined) return [];
      const parsed = parseScriptText(text);
      if (parsed.status === 'refused') return parsed.problems;
      const next = await newScript(parsed.title);
      if (next === null) return ['the script could not be created'];
      for (const target of pasteEdits(parsed.cards, 0)) next.apply(target);
      setNotice(notesLine(parsed.notes));
      redraw();
      void saveSoon(next);
      return [];
    },
    [documents, newScript, saveSoon],
  );

  const paste = useCallback(
    async (text: string): Promise<PasteOutcome> => {
      const active = open.current;
      if (active === null) return { problems: ['no script is open'], notes: [] };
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

  const readFiles = useCallback((cues: string, pickups: string | null): void => {
    let cueValue: unknown;
    let pickupValue: unknown = [];
    try {
      cueValue = JSON.parse(cues);
      if (pickups !== null) pickupValue = JSON.parse(pickups);
    } catch (error) {
      setPending(null);
      setProblems([`those files are not JSON: ${said(error)}`]);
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
    if (imported === null || documents === undefined) return;
    const next = await newScript(imported.title);
    if (next === null) return;
    for (const target of imported.edits) next.apply(target);
    setPending(null);
    redraw();
    void saveSoon(next);
  }, [pending, documents, newScript, saveSoon]);

  // Read on open: the list, then the first script, so the panel shows something.
  useEffect(() => {
    if (documents === undefined) return;
    let live = true;
    void (async () => {
      const list = await readList();
      if (!live || open.current !== null || list.length === 0) return;
      await openOne(list[0].documentId, list[0].title);
    })();
    return () => {
      live = false;
    };
  }, [documents, readList, openOne]);

  // Read again when the window comes back: the agent may have written meanwhile.
  useEffect(() => {
    if (documents === undefined || !visible) return;
    const onFocus = (): void => void refresh();
    window.addEventListener('focus', onFocus);
    return () => window.removeEventListener('focus', onFocus);
  }, [documents, visible, refresh]);

  const script = store?.script() ?? null;
  const openCount = script === null ? 0 : openPickups(script).length;
  const titles = summaries ?? [];
  const saveWord = save.kind === 'saving' ? 'Saving…' : save.kind === 'saved' ? 'Saved' : '';

  let content: ReactNode = null;
  if (broken === null) {
    if (summaries === null) {
      content = <p className="px-3 py-3 text-xs text-muted-foreground">Reading your scripts…</p>;
    } else if (script === null) {
      content = (
        <StartView
          busy={creating}
          problems={problems}
          preview={pending === null ? null : previewOf(pending)}
          onMakeScript={makeScript}
          onFiles={readFiles}
          onCreate={() => void createImported()}
          onCancel={() => {
            setPending(null);
            setProblems([]);
          }}
        />
      );
    } else if (view === 'rehearse') {
      content = <RehearseView script={script} visible={visible} />;
    } else if (view === 'pickups') {
      content = <PickupsView script={script} onEdit={edit} />;
    } else {
      content = <ScriptView script={script} onEdit={edit} onPaste={paste} />;
    }
  }

  return (
    <div
      className="flex h-full min-h-0 w-full flex-col bg-background text-foreground"
      data-testid="astrid-recorder-panel"
      data-fullscreen={inFullscreen ? 'true' : undefined}
    >
      <header className="flex shrink-0 flex-col gap-2 border-b border-border px-3 py-2">
        <div className="flex items-center gap-2">
          {titles.length > 1 ? (
            <select
              aria-label="Script"
              className={`${FIELD} min-w-0 flex-1`}
              value={store?.documentId ?? ''}
              onChange={(event) => {
                const chosen = titles.find((summary) => summary.documentId === event.target.value);
                void openOne(event.target.value, chosen?.title ?? '');
              }}
            >
              {titles.map((summary) => (
                <option key={summary.documentId} value={summary.documentId}>
                  {summary.title === '' ? 'Untitled script' : summary.title}
                </option>
              ))}
            </select>
          ) : (
            <h2 className="min-w-0 truncate text-xs font-medium">Recorder</h2>
          )}
          {documents === undefined ? null : (
            <button
              type="button"
              className={`${QUIET_BUTTON} shrink-0`}
              onClick={() => void newScript()}
            >
              New script
            </button>
          )}
          {/* The host owns full screen; the panel only asks for it. In full screen the
              frame's own control is the way back, so this button is not repeated. */}
          {fullscreen && !inFullscreen ? (
            <button
              type="button"
              className={`${ICON_BUTTON} ml-auto`}
              aria-label="Full screen Recorder"
              title="Full screen"
              onClick={() => fullscreen.enter()}
            >
              <svg aria-hidden="true" width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="2" strokeLinecap="round" strokeLinejoin="round">
                <path d="M15 3h6v6M9 21H3v-6M21 3l-7 7M3 21l7-7" />
              </svg>
            </button>
          ) : null}
        </div>

        {script === null ? null : (
          <div className="flex items-center gap-1">
            <nav className="flex items-center gap-1" aria-label="Views">
              {VIEWS.map(({ key, label }) => (
                <button
                  key={key}
                  type="button"
                  aria-current={view === key ? 'true' : undefined}
                  onClick={() => setView(key)}
                  className={
                    view === key
                      ? 'rounded-sm bg-accent px-1.5 py-0.5 text-[11px] text-foreground focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring'
                      : QUIET_BUTTON
                  }
                >
                  {key === 'pickups' && openCount > 0 ? `${label} (${openCount})` : label}
                </button>
              ))}
            </nav>
            <p className="ml-auto text-[11px] text-muted-foreground" data-testid="astrid-recorder-save">
              {saveWord}
            </p>
          </div>
        )}
      </header>

      <main className="flex min-h-0 flex-1 flex-col overflow-y-auto">
        {documents === undefined ? (
          <p className="px-3 py-3 text-xs leading-relaxed text-muted-foreground">
            This editor has not given the Recorder anywhere to keep scripts, so there is nothing to read or
            write here.
          </p>
        ) : (
          <>
            {notice === null ? null : (
              <p className="px-3 pt-2 text-[11px] leading-relaxed text-muted-foreground" data-testid="astrid-recorder-notice">
                {notice}
              </p>
            )}
            {problems.length > 0 ? <ProblemBox problems={problems} onRetry={() => void refresh()} /> : null}
            {save.kind === 'failed' ? (
              <ProblemBox
                problems={save.problems}
                said="Your words are still here — nothing was written."
                onRetry={() => {
                  const active = open.current;
                  if (active !== null) void saveSoon(active);
                }}
              />
            ) : null}
            {broken === null ? null : (
              <section className="m-3 rounded-md border border-border bg-card p-2" data-testid="astrid-recorder-broken">
                <p className="text-xs">{broken.title === '' ? 'That script' : `“${broken.title}”`} cannot be opened.</p>
                <ul className="mt-1 list-disc pl-4 text-[11px] text-muted-foreground">
                  {broken.problems.map((problem) => (
                    <li key={problem}>{problem}</li>
                  ))}
                </ul>
                <p className="mt-1 text-[11px] text-muted-foreground">
                  It has been left exactly as it is: nothing here writes over a script it cannot read.
                </p>
              </section>
            )}
            {conflict === null ? null : (
              <ConflictBox
                conflict={conflict}
                onKeepMine={() => void keepMine()}
                onUseTheirs={() => void useTheirs()}
              />
            )}
            {content}
          </>
        )}
      </main>
    </div>
  );
}

/** What the quiet line beside the views says about the last save. */
type SaveState =
  | { readonly kind: 'quiet' }
  | { readonly kind: 'saving' }
  | { readonly kind: 'saved' }
  | { readonly kind: 'failed'; readonly problems: readonly string[] };

/** A save that found the stored script changed: both versions, and the two ways out. */
interface Conflict {
  readonly mine: Script;
  readonly theirs: Script;
  readonly problems: readonly string[];
}

function ProblemBox({
  problems,
  said,
  onRetry,
}: {
  readonly problems: readonly string[];
  readonly said?: string;
  readonly onRetry: () => void;
}) {
  return (
    <section className="m-3 rounded-md border border-border bg-card p-2" data-testid="astrid-recorder-problem">
      {said === undefined ? null : <p className="text-[11px] text-muted-foreground">{said}</p>}
      <ul className="list-disc pl-4 text-[11px] text-destructive">
        {problems.map((problem) => (
          <li key={problem}>{problem}</li>
        ))}
      </ul>
      <button type="button" className={`${QUIET_BUTTON} mt-1`} onClick={onRetry}>
        Try again
      </button>
    </section>
  );
}

/**
 * The stored script and this one have parted company. Both versions are shown
 * where they differ, word by word, so either can be copied; "Keep mine" writes
 * these words over the stored ones, and "Use theirs" puts the stored script back.
 */
function ConflictBox({
  conflict,
  onKeepMine,
  onUseTheirs,
}: {
  readonly conflict: Conflict;
  readonly onKeepMine: () => void;
  readonly onUseTheirs: () => void;
}) {
  const pairs = differentWords(conflict.mine, conflict.theirs);
  return (
    <section className="m-3 rounded-md border border-border bg-card p-2" data-testid="astrid-recorder-conflict">
      <p className="text-xs">This script changed while you were editing it. Nothing has been written.</p>
      {conflict.problems.length > 0 ? (
        <ul className="mt-1 list-disc pl-4 text-[11px] text-muted-foreground">
          {conflict.problems.map((problem) => (
            <li key={problem}>{problem}</li>
          ))}
        </ul>
      ) : null}
      {pairs.length === 0 ? null : (
        <ul className="mt-2 flex flex-col gap-1.5">
          {pairs.map((pair) => (
            <li key={pair.what} className="text-[11px]">
              <span className="text-muted-foreground">{pair.what}</span>
              <p>Yours: {pair.mine}</p>
              <p>Stored: {pair.theirs}</p>
            </li>
          ))}
        </ul>
      )}
      <div className="mt-2 flex items-center gap-2">
        <button type="button" className={PRIMARY_BUTTON} onClick={onKeepMine}>
          Keep mine
        </button>
        <button type="button" className={`${QUIET_BUTTON} border border-border`} onClick={onUseTheirs}>
          Use theirs
        </button>
      </div>
    </section>
  );
}

/** One place where the two versions of a script say different words. */
interface WordPair {
  readonly what: string;
  readonly mine: string;
  readonly theirs: string;
}

/** As many differences as are worth showing before the list itself becomes the problem. */
const MAX_PAIRS = 12;

function differentWords(mine: Script, theirs: Script): readonly WordPair[] {
  const pairs: WordPair[] = [];
  const add = (what: string, left: string | null, right: string | null): void => {
    if (pairs.length >= MAX_PAIRS || left === right) return;
    pairs.push({ what, mine: left === null || left === '' ? '—' : left, theirs: right === null || right === '' ? '—' : right });
  };

  add('Script title', mine.title, theirs.title);

  for (const card of mine.cards) {
    const name = card.label === '' ? 'card' : `card ${card.label}`;
    const other = theirs.cards.find((candidate) => candidate.id === card.id);
    if (other === undefined) {
      add(`Card ${card.label}`, card.title === '' ? 'the card' : card.title, 'not in the stored script');
      continue;
    }
    add(`${name}: title`, card.title, other.title);
    add(`${name}: direction`, card.direction, other.direction);
    add(`${name}: on screen`, card.visual?.note ?? null, other.visual?.note ?? null);
    for (const line of card.lines) {
      const elsewhere = other.lines.find((candidate) => candidate.id === line.id);
      add(`Line ${line.label}`, line.text, elsewhere?.text ?? null);
    }
    for (const point of card.points) {
      const elsewhere = other.points.find((candidate) => candidate.id === point.id);
      add(`${name}: point`, point.text, elsewhere?.text ?? null);
    }
  }
  for (const card of theirs.cards) {
    if (!mine.cards.some((candidate) => candidate.id === card.id)) {
      add(`Card ${card.label}`, 'not in your words', card.title === '' ? 'the card' : card.title);
    }
  }
  for (const pickup of mine.pickups) {
    const other = theirs.pickups.find((candidate) => candidate.id === pickup.id);
    const name = pickup.title === '' ? 'a pickup' : `pickup “${pickup.title}”`;
    if (other === undefined) {
      add(`The ${name}`, 'in your words', 'not in the stored script');
      continue;
    }
    add(`${name}: words`, pickup.text_override, other.text_override);
    add(`${name}: state`, pickup.status, other.status);
  }
  return pairs;
}

/** What the last paste left out, as one quiet line, or `null` when it left nothing out. */
function notesLine(notes: readonly PasteNote[]): string | null {
  if (notes.length === 0) return null;
  return `${notes.length} line${notes.length === 1 ? '' : 's'} of the pasted text were not used; the cards below are what came across.`;
}

/** What an import will make, read off the edits it would apply. */
function previewOf(imported: CueImport): ImportPreview {
  const cards = imported.edits.flatMap((target) =>
    target.op === 'insert-card' ? [{ label: target.card.label, title: target.card.title, lines: target.card.lines.length }] : [],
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

function said(error: unknown): string {
  return error instanceof Error ? error.message : String(error);
}
