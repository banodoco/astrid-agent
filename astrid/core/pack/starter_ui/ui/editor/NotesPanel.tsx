/**
 * The pack's one surface: the project's notes, their titles and their items.
 *
 * Styles are inline and use Astrid's own colour variables (`src/index.css`), so the
 * panel follows the App's light and dark themes and brings no stylesheet, no Tailwind
 * and no icon library. Everything it reads or writes goes through `notes.ts`, so the
 * panel and an agent check the same data the same way.
 */
import { useEffect, useMemo, useState, useSyncExternalStore, type CSSProperties } from 'react';
import type { ExtensionPendingWorkService, ProjectDocumentSurface } from '@astrid/editor-sdk';
import { createNotes, movedOn, shownNote, NOTE_KIND, type NoteRow, type Notes } from './notes';

export interface NotesPanelProps {
  /** A hidden panel stays mounted, so refresh when this becomes true, not on mount. */
  readonly visible: boolean;
  readonly documents: ProjectDocumentSurface;
  /** Tells the editor about unsaved and in-flight work, so it can ask before closing the project. */
  readonly pendingWork: ExtensionPendingWorkService;
}

const MOVED_ON = 'This note changed elsewhere while you were editing. Your text is kept: use "Keep mine" to save it over the version shown, or "Use the stored note" to drop it.';

const colour = {
  surface: 'hsl(var(--background))',
  text: 'hsl(var(--foreground))',
  muted: 'hsl(var(--muted-foreground))',
  border: 'hsl(var(--border))',
  card: 'hsl(var(--card))',
  ring: 'hsl(var(--ring))',
};

const panel: CSSProperties = {
  display: 'flex', flexDirection: 'column', gap: '0.5rem', height: '100%', minHeight: 0,
  overflowY: 'auto', padding: '0.75rem', boxSizing: 'border-box',
  background: colour.surface, color: colour.text, fontSize: '0.8125rem', lineHeight: 1.4,
  outlineColor: colour.ring, outlineOffset: '-2px',
};
const header: CSSProperties = { display: 'flex', alignItems: 'center', gap: '0.5rem' };
const heading: CSSProperties = { margin: 0, fontSize: '0.8125rem', fontWeight: 600 };
const button: CSSProperties = {
  font: 'inherit', padding: '0.2rem 0.5rem', borderRadius: '0.375rem', cursor: 'pointer',
  border: `1px solid ${colour.border}`, background: colour.card, color: colour.text,
  outlineColor: colour.ring, outlineOffset: '2px',
};
const list: CSSProperties = { listStyle: 'none', margin: 0, padding: 0, display: 'flex', flexDirection: 'column', gap: '0.5rem' };
const card: CSSProperties = { border: `1px solid ${colour.border}`, borderRadius: '0.5rem', padding: '0.5rem 0.625rem', background: colour.card };
const title: CSSProperties = {
  font: 'inherit', fontWeight: 600, width: '100%', boxSizing: 'border-box', padding: '0.15rem 0.25rem',
  border: `1px solid ${colour.border}`, borderRadius: '0.375rem', background: colour.surface, color: colour.text,
  outlineColor: colour.ring, outlineOffset: '2px',
};
const items: CSSProperties = { listStyle: 'none', margin: '0.5rem 0 0', padding: 0, display: 'flex', flexDirection: 'column', gap: '0.15rem' };
const item: CSSProperties = { display: 'flex', alignItems: 'baseline', gap: '0.4rem', cursor: 'pointer' };
const done: CSSProperties = { color: colour.muted, textDecoration: 'line-through' };
const note: CSSProperties = { margin: 0, color: colour.muted };
const status: CSSProperties = { margin: 0, padding: '0.3rem 0.4rem', border: `1px solid ${colour.border}`, borderRadius: '0.375rem', color: colour.muted };
const choices: CSSProperties = { display: 'flex', flexWrap: 'wrap', alignItems: 'center', gap: '0.4rem', marginTop: '0.4rem' };

export function NotesPanel({ visible, documents, pendingWork }: NotesPanelProps) {
  const notes = useMemo(() => createNotes(documents), [documents]);
  const { rows, notice } = useSyncExternalStore(notes.subscribe, notes.state);
  const [adding, setAdding] = useState(false);

  // On open, and whenever the window comes back with the panel showing.
  useEffect(() => {
    if (!visible) return undefined;
    void notes.refresh();
    const onFocus = () => void notes.refresh();
    window.addEventListener('focus', onFocus);
    return () => window.removeEventListener('focus', onFocus);
  }, [visible, notes]);

  const writing = rows.some((row) => row.writing);
  const unsaved = rows.some((row) => row.draft !== null);
  useEffect(() => pendingWork.report({ writing, unsaved }), [pendingWork, writing, unsaved]);
  useEffect(() => () => pendingWork.report({ writing: false, unsaved: false }), [pendingWork]);

  const add = async () => {
    setAdding(true);
    await notes.create('New note');
    setAdding(false);
  };

  return (
    <div style={panel} data-testid="__PACK_ID__-notes-panel">
      <div style={header}>
        <h2 style={heading}>Notes</h2>
        <span style={{ ...note, marginLeft: 'auto' }}>{rows.length === 1 ? '1 note' : `${rows.length} notes`}</span>
        <button type="button" style={button} onClick={() => void add()} disabled={adding}>New note</button>
      </div>
      {notice ? <p role="status" aria-live="polite" style={status}>{notice}</p> : null}
      {rows.length === 0 ? (
        <p style={note}>No notes in this project yet: add one here, or ask your agent to write a {NOTE_KIND} document.</p>
      ) : null}
      <ul style={list}>
        {rows.map((row) => <NoteCard key={row.id} row={row} notes={notes} />)}
      </ul>
    </div>
  );
}

/** One note. What it says about itself is what is true: only a note with no draft is saved. */
function NoteCard({ row, notes }: { row: NoteRow; notes: Notes }) {
  const draft = shownNote(row);
  const save = () => void notes.save(row.id);
  const tick = (at: number) => {
    notes.edit(row.id, { ...draft, items: draft.items.map((entry, index) => (index === at ? { ...entry, done: !entry.done } : entry)) });
    save();
  };
  return (
    <li style={card}>
      <input
        style={title}
        aria-label="Note title"
        value={draft.title}
        onChange={(event) => notes.edit(row.id, { ...draft, title: event.target.value })}
        onBlur={save}
        onKeyDown={(event) => {
          if (event.key === 'Enter') save();
        }}
      />
      {draft.items.length === 0 ? (
        <p style={{ ...note, marginTop: '0.4rem' }}>
          No items yet. Ask your agent to add them to <code>{NOTE_KIND}</code> — it is the same note.
        </p>
      ) : (
        <ul style={items}>
          {draft.items.map((entry, index) => (
            <li key={entry.id}>
              <label style={item}>
                <input type="checkbox" checked={entry.done} onChange={() => tick(index)} />
                <span style={entry.done ? done : undefined}>{entry.text}</span>
              </label>
            </li>
          ))}
        </ul>
      )}
      {row.draft && movedOn(row) ? (
        <div style={choices}>
          <span style={note}>{MOVED_ON}</span>
          <button type="button" style={button} onClick={() => notes.keepMine(row.id, row.version)}>Keep mine</button>
          <button type="button" style={button} onClick={() => notes.useStored(row.id, row.version)}>Use the stored note</button>
        </div>
      ) : row.draft ? (
        <div style={choices}>
          <span style={note}>{row.writing ? 'Saving\u2026' : `Not saved yet.${row.problem ? ` ${row.problem}` : ''}`}</span>
          {row.writing ? null : <button type="button" style={button} onClick={save}>Save</button>}
        </div>
      ) : row.problem ? (
        <p style={note}>{row.problem}</p>
      ) : null}
    </li>
  );
}
