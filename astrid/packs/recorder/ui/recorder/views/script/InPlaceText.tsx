/**
 * One piece of the script, edited where it is read.
 *
 * The Recorder has no edit dialog and no page to save: words are clicked, typed
 * over, and committed on blur or on Cmd/Ctrl+Enter, and Escape puts the stored
 * words back. `onCommit` answers with the reasons the pack refused the words, so
 * a field that would break the script stays open with what was typed and says
 * why — nothing a person typed is ever thrown away silently.
 *
 * A field remembers the words it started from. If those words change underneath
 * it — the agent, or another surface, wrote this same line while it was open —
 * committing would quietly write over them, so the field asks first: the same
 * "Keep mine" / "Use theirs" choice the panel offers when a whole script has two
 * versions. While it is asking, the blur that follows puts nothing anywhere.
 */
import { useEffect, useRef, useState, type KeyboardEvent, type ReactNode } from 'react';
import { KEEP_MINE_LABEL, USE_THEIRS_LABEL } from '../../ConflictBox';

export interface InPlaceTextProps {
  /** The stored words, or the draft the panel is showing. */
  readonly value: string;
  /** What the field reads when there is nothing there yet. */
  readonly placeholder: string;
  /** What this field is called, e.g. `Line 4b`; the only name a reader hears. */
  readonly label: string;
  /** Type scale and weight for the stored words; the panel keeps its own colours. */
  readonly className?: string;
  /** True for words that run to several lines, which commit on Cmd/Ctrl+Enter alone. */
  readonly multiline?: boolean;
  /** Store these words. Empty means they landed; anything else is why they did not. */
  readonly onCommit: (next: string) => readonly string[];
}

const FIELD_CLASS = 'w-full rounded-sm border bg-background px-1 py-0.5 text-foreground focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring';

export function InPlaceText({
  value,
  placeholder,
  label,
  className = '',
  multiline = false,
  onCommit,
}: InPlaceTextProps) {
  const [editing, setEditing] = useState(false);
  const [draft, setDraft] = useState(value);
  const [problems, setProblems] = useState<readonly string[]>([]);
  /** The stored words as they were when this field opened, and what they are now. */
  const started = useRef(value);
  const [changed, setChanged] = useState<string | null>(null);
  // The field outlives its own blur: Escape and a committed edit both close it,
  // and the blur that follows must not store the words a second time.
  const open = useRef(false);
  const asInput = useRef<HTMLInputElement | null>(null);
  const asText = useRef<HTMLTextAreaElement | null>(null);

  useEffect(() => {
    if (!editing) return;
    const field = multiline ? asText.current : asInput.current;
    field?.focus();
    field?.select();
  }, [editing, multiline]);

  // A line of script is not three rows of text: the field grows to the words in it,
  // so the end of a long line is not hidden below its own bottom edge.
  useEffect(() => {
    if (!editing || !multiline) return;
    const field = asText.current;
    if (field === null) return;
    field.style.height = 'auto';
    if (field.scrollHeight > 0) field.style.height = `${field.scrollHeight}px`;
  }, [editing, multiline, draft]);

  function start(): void {
    started.current = value;
    setDraft(value);
    setProblems([]);
    setChanged(null);
    open.current = true;
    setEditing(true);
  }

  function close(): void {
    open.current = false;
    setProblems([]);
    setChanged(null);
    setEditing(false);
  }

  /** Store what is typed, and stay open with the reason if the pack refused it. */
  function writeDraft(): void {
    const refused = onCommit(draft);
    if (refused.length > 0) {
      setProblems(refused);
      return;
    }
    close();
  }

  function commit(): void {
    if (!open.current) return;
    // The person has been asked which words to keep: the buttons decide, not the blur.
    if (changed !== null) return;
    if (draft === value) {
      close();
      return;
    }
    if (value !== started.current) {
      setChanged(value);
      return;
    }
    writeDraft();
  }

  function keepMine(): void {
    setChanged(null);
    writeDraft();
  }

  function useTheirs(): void {
    setDraft(value);
    close();
  }

  function onKeyDown(event: KeyboardEvent<HTMLInputElement | HTMLTextAreaElement>): void {
    if (event.key === 'Escape') {
      event.preventDefault();
      close();
      return;
    }
    if (event.key === 'Enter' && (event.metaKey || event.ctrlKey || !multiline)) {
      event.preventDefault();
      commit();
    }
  }

  if (editing) {
    const field = {
      value: draft,
      'aria-label': label,
      onChange: (event: { target: { value: string } }) => setDraft(event.target.value),
      onKeyDown,
      onBlur: commit,
      className: `${FIELD_CLASS} ${changed === null ? 'border-ring' : 'border-destructive'} ${className}`,
    };
    return (
      <span className="block min-w-0 flex-1">
        {multiline ? <textarea ref={asText} rows={3} {...field} /> : <input ref={asInput} type="text" {...field} />}
        {problems.length > 0 ? (
          <ul className="mt-1 list-disc pl-4 text-xs text-destructive">
            {problems.map((problem) => (
              <li key={problem}>{problem}</li>
            ))}
          </ul>
        ) : null}
        {changed === null ? null : (
          <Choice onKeepMine={keepMine} onUseTheirs={useTheirs} mine={draft} theirs={changed} />
        )}
      </span>
    );
  }

  return (
    <button
      type="button"
      aria-label={label}
      onClick={start}
      className={`block min-w-0 flex-1 rounded-sm text-left hover:bg-accent focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring ${className}`}
    >
      {value === '' ? <span className="text-muted-foreground">{placeholder}</span> : value}
    </button>
  );
}

/** The choice offered when these words changed while they were being typed. */
function Choice({
  mine,
  theirs,
  onKeepMine,
  onUseTheirs,
}: {
  readonly mine: string;
  readonly theirs: string;
  readonly onKeepMine: () => void;
  readonly onUseTheirs: () => void;
}): ReactNode {
  return (
    <div
      role="group"
      aria-label="This text changed while you were typing it"
      data-testid="astrid-recorder-text-conflict"
      className="mt-1 rounded-sm border border-border bg-card p-1.5"
    >
      <p className="text-xs">These words changed while you were typing them. Nothing has been written.</p>
      <p className="mt-1 text-xs text-muted-foreground">
        Yours: <span className="text-foreground">{mine}</span>
      </p>
      <p className="text-xs text-muted-foreground">
        Stored: <span className="text-foreground">{theirs}</span>
      </p>
      <div className="mt-1 flex items-center gap-2">
        <button
          type="button"
          onClick={onKeepMine}
          className="rounded-sm bg-primary px-1.5 py-0.5 text-xs font-medium text-primary-foreground hover:opacity-90 focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring"
        >
          {KEEP_MINE_LABEL}
        </button>
        <button
          type="button"
          onClick={onUseTheirs}
          className="rounded-sm border border-border px-1.5 py-0.5 text-xs hover:bg-accent focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring"
        >
          {USE_THEIRS_LABEL}
        </button>
      </div>
    </div>
  );
}
