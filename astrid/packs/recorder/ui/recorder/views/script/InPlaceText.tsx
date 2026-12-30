/**
 * One piece of the script, edited where it is read.
 *
 * The Recorder has no edit dialog and no page to save: words are clicked, typed
 * over, and committed on blur or on Cmd/Ctrl+Enter, and Escape puts the stored
 * words back. `onCommit` answers with the reasons the pack refused the words, so
 * a field that would break the script stays open with what was typed and says
 * why — nothing a person typed is ever thrown away silently.
 */
import { useEffect, useRef, useState, type KeyboardEvent } from 'react';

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

  function start(): void {
    setDraft(value);
    setProblems([]);
    open.current = true;
    setEditing(true);
  }

  function commit(): void {
    if (!open.current) return;
    const refused = onCommit(draft);
    if (refused.length > 0) {
      setProblems(refused);
      return;
    }
    open.current = false;
    setProblems([]);
    setEditing(false);
  }

  function cancel(): void {
    open.current = false;
    setProblems([]);
    setEditing(false);
  }

  function onKeyDown(event: KeyboardEvent<HTMLInputElement | HTMLTextAreaElement>): void {
    if (event.key === 'Escape') {
      event.preventDefault();
      cancel();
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
      className: `w-full rounded-sm border border-ring bg-background px-1 py-0.5 text-foreground focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring ${className}`,
    };
    return (
      <span className="block min-w-0 flex-1">
        {multiline ? <textarea ref={asText} rows={3} {...field} /> : <input ref={asInput} type="text" {...field} />}
        {problems.length > 0 ? (
          <ul className="mt-1 list-disc pl-4 text-[11px] text-destructive">
            {problems.map((problem) => (
              <li key={problem}>{problem}</li>
            ))}
          </ul>
        ) : null}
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
