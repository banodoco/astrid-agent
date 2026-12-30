/**
 * The Script view: the whole script as cards, in order, read as it will be spoken.
 *
 * A card shows its label, its title and one row per line, with the spoken words
 * at the largest type and everything else — points, direction, the visual note,
 * the target — quieter beside them. Words are edited where they are read
 * (`InPlaceText`) and a line carries the one action worth having here: make a
 * pickup of it. Once a line has an open pickup the row says so, and the action
 * takes the person to it instead of making a second one.
 *
 * There are deliberately no add, move or delete buttons: the agent guide teaches
 * those, and this view is for reading and for fixing a word. Text pasted at the
 * bottom adds cards at the end, through the pack's own `insert-card` edits, so a
 * paste is stored exactly like any other change and never replaces a card.
 */
import { useId, useState } from 'react';
import { openPickups } from '../../pickups';
import type { PasteNote } from '../../paste';
import type { Script, ScriptCard, ScriptEdit, ScriptLine, ScriptPoint } from '../../script';
import { useTyped } from '../../TypedContext';
import { InPlaceText } from './InPlaceText';

/** What a paste did: the reasons it was refused, and what it left out. */
export interface PasteOutcome {
  readonly problems: readonly string[];
  readonly notes: readonly PasteNote[];
}

export interface ScriptViewProps {
  readonly script: Script;
  /** True when the panel fills the editor: the page is wide, the script is not. */
  readonly big: boolean;
  /** Apply one edit. Empty means it landed; anything else is why it did not. */
  readonly onEdit: (edit: ScriptEdit) => readonly string[];
  /** Add pasted text as cards at the end of the script. */
  readonly onPaste: (text: string) => Promise<PasteOutcome>;
  /** Make a pickup of this line, or go to the open one it already has. */
  readonly onPickup: (lineId: string) => void;
}

export function ScriptView({ script, big, onEdit, onPaste, onPickup }: ScriptViewProps) {
  const withPickup = new Set(openPickups(script).map((pickup) => pickup.line_id));
  return (
    // In full screen the page is wide and the script is not: the words keep a
    // readable measure and sit in the middle, the way a page of script does.
    <div
      className={`mx-auto flex w-full flex-col gap-3 px-3 py-3 ${big ? 'max-w-[48rem] py-6' : ''}`}
      data-testid="astrid-recorder-script"
    >
      <InPlaceText
        label="Script title"
        item={{ kind: 'script', id: 'script', field: 'title' }}
        value={script.title}
        placeholder="Untitled script"
        className="text-sm font-medium"
        onCommit={(title) => onEdit({ op: 'edit-script', patch: { title } })}
      />

      {script.cards.length === 0 ? (
        <p className="text-xs leading-relaxed text-muted-foreground">
          No cards yet. Paste the script below, or ask your agent to write it.
        </p>
      ) : null}

      {script.cards.map((card) => (
        <Card key={card.id} card={card} withPickup={withPickup} onEdit={onEdit} onPickup={onPickup} />
      ))}

      <PasteBox onPaste={onPaste} />
    </div>
  );
}

function Card({
  card,
  withPickup,
  onEdit,
  onPickup,
}: {
  readonly card: ScriptCard;
  /** The lines that already have an open pickup, so the row can say so. */
  readonly withPickup: ReadonlySet<string>;
  readonly onEdit: (edit: ScriptEdit) => readonly string[];
  readonly onPickup: (lineId: string) => void;
}) {
  const name = card.label === '' ? 'card' : `card ${card.label}`;
  return (
    <article className="rounded-md border border-border bg-card p-2">
      <div className="flex items-baseline gap-2">
        <span className="shrink-0 text-xs font-medium uppercase tracking-wide text-muted-foreground">
          {card.label}
        </span>
        <InPlaceText
          label={`Title of ${name}`}
          item={{ kind: 'card', id: card.id, field: 'title' }}
          value={card.title}
          placeholder="Untitled card"
          className="text-sm font-medium"
          onCommit={(title) => onEdit({ op: 'edit-card', cardId: card.id, patch: { title } })}
        />
      </div>

      {card.lines.length > 0 ? (
        <ul className="mt-2 flex flex-col gap-2">
          {card.lines.map((line) => (
            // The action rides at the end of the line's own row rather than taking
            // a row of its own, so a card is its words and not its buttons.
            <li key={line.id} className="flex items-start gap-1">
              <span className="w-5 shrink-0 pt-0.5 text-xs text-muted-foreground">{line.label}</span>
              <InPlaceText
                multiline
                label={`Line ${line.label}`}
                item={{ kind: 'line', id: line.id, field: 'text' }}
                value={line.text}
                placeholder="Nothing to read"
                className="min-w-0 text-sm leading-snug"
                onCommit={(text) => onEdit({ op: 'edit-line', lineId: line.id, patch: { text } })}
              />
              <PickupAction line={line} open={withPickup.has(line.id)} onPickup={onPickup} />
            </li>
          ))}
        </ul>
      ) : (
        <p className="mt-2 text-xs text-muted-foreground">No lines on this card yet.</p>
      )}

      {card.points.length > 0 ? (
        <ul className="mt-2 list-disc pl-5 text-xs text-muted-foreground">
          {card.points.map((point) => (
            <li key={point.id}>{stressed(point)}</li>
          ))}
        </ul>
      ) : null}

      {card.direction === null ? null : (
        <p className="mt-2 text-xs leading-snug text-muted-foreground">{card.direction}</p>
      )}
      {card.visual === null || card.visual.note === '' ? null : (
        <p className="mt-1 text-xs leading-snug text-muted-foreground">On screen: {card.visual.note}</p>
      )}
      {card.target_seconds === null ? null : (
        <p className="mt-1 text-xs text-muted-foreground">Target {Math.round(card.target_seconds)}s</p>
      )}
    </article>
  );
}

/**
 * The one action a line has. A line with an open pickup says so and offers the
 * way to it — the pickup itself is made only when there is none, so a second
 * click can never leave two of them.
 */
function PickupAction({
  line,
  open,
  onPickup,
}: {
  readonly line: ScriptLine;
  readonly open: boolean;
  readonly onPickup: (lineId: string) => void;
}) {
  return (
    <button
      type="button"
      aria-label={open ? `Open pickup ${line.label}` : `Pickup ${line.label}`}
      className="mt-0.5 shrink-0 self-start rounded-sm px-1 text-xs text-muted-foreground hover:bg-accent hover:text-foreground focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring"
      onClick={() => onPickup(line.id)}
    >
      {open ? 'Pickup open' : 'Pickup'}
    </button>
  );
}

/** One point's words, with the words it asks the reader to land in bold. */
function stressed(point: ScriptPoint) {
  const emphasis = point.emphasis;
  const at = emphasis === null ? -1 : point.text.indexOf(emphasis);
  if (emphasis === null || at < 0) return point.text;
  return (
    <>
      {point.text.slice(0, at)}
      <strong className="font-medium">{emphasis}</strong>
      {point.text.slice(at + emphasis.length)}
    </>
  );
}

/** Where more of the script is pasted: cards are added at the end, never over what is there. */
function PasteBox({ onPaste }: { readonly onPaste: (text: string) => Promise<PasteOutcome> }) {
  const field = useId();
  const { typed, documentId } = useTyped();
  // The text is kept above this view, so leaving the view or a refresh keeps it.
  const text = typed.paste(documentId);
  const [busy, setBusy] = useState(false);
  const [problems, setProblems] = useState<readonly string[]>([]);
  const [notes, setNotes] = useState<readonly PasteNote[]>([]);

  async function add(): Promise<void> {
    if (busy) return;
    setBusy(true);
    try {
      const sent = text;
      const outcome = await onPaste(sent);
      setProblems(outcome.problems);
      setNotes(outcome.notes);
      // Emptied only once it is in the script, and never over what was typed since.
      if (outcome.problems.length === 0) typed.clearPaste(documentId, sent);
    } finally {
      setBusy(false);
    }
  }

  return (
    <div className="flex flex-col gap-2 border-t border-border pt-3">
      <label className="text-xs text-muted-foreground" htmlFor={field}>
        Paste more script
      </label>
      <textarea
        id={field}
        rows={4}
        value={text}
        onChange={(event) => typed.setPaste(documentId, event.target.value)}
        placeholder={'## 5 Opening shot\nOne line per row.'}
        className="w-full rounded-sm border border-border bg-background p-1.5 text-xs leading-snug focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring"
      />
      <button
        type="button"
        onClick={() => void add()}
        className="self-start rounded-sm bg-primary px-2 py-1 text-xs font-medium text-primary-foreground hover:opacity-90 focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring"
      >
        Add cards
      </button>
      {problems.length > 0 ? (
        <ul className="list-disc pl-4 text-xs text-destructive">
          {problems.map((problem) => (
            <li key={problem}>{problem}</li>
          ))}
        </ul>
      ) : null}
      {notes.length > 0 ? (
        <div className="text-xs text-muted-foreground">
          <p>Left out of the paste:</p>
          <ul className="mt-0.5 list-disc pl-4">
            {notes.map((note) => (
              <li key={`${note.line}-${note.kind}-${note.text}`}>
                line {note.line}: {note.reason}
                {note.text === '' ? '' : ` (${note.text})`}
              </li>
            ))}
          </ul>
        </div>
      ) : null}
    </div>
  );
}
