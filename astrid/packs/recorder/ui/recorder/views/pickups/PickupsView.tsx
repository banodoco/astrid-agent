/**
 * The Pickups view: the alternative reads of single lines, open ones first.
 *
 * Open pickups come first, in the order their lines are read; the ones already
 * read and the ones set aside follow, so the list always answers "what is still
 * to do". Each shows the words to read, the card it belongs to, its own
 * replacement words when it has any (edited here, in place), and the three
 * decisions: mark it recorded, dismiss it, or reopen it. Every decision is
 * reversible, so a pickup is never deleted by accident.
 *
 * A pickup whose line has been taken out of the script says so plainly: its line
 * is gone, it has nothing left to replace, and it keeps whatever words it was
 * given so they can be read or copied.
 */
import { useEffect, useRef } from 'react';
import { pickupsInScriptOrder, readPickup } from '../../pickups';
import type { PickupStatus, Script, ScriptEdit, ScriptPickup } from '../../script';
import { InPlaceText } from '../script/InPlaceText';

export interface PickupsViewProps {
  readonly script: Script;
  /** Apply one edit. Empty means it landed; anything else is why it did not. */
  readonly onEdit: (edit: ScriptEdit) => readonly string[];
  /** The pickup the person was taken to, which is put under the keyboard once. */
  readonly focused?: string | null;
  /** True when the panel fills the editor: the page is wide, the words are not. */
  readonly big: boolean;
}

/** Open first, then the ones read and the ones set aside. */
const RANK: Record<PickupStatus, number> = { open: 0, recorded: 1, dismissed: 2 };
const STATUS_WORD: Record<PickupStatus, string> = {
  open: 'Open',
  recorded: 'Recorded',
  dismissed: 'Dismissed',
};

export function PickupsView({ script, big, onEdit, focused = null }: PickupsViewProps) {
  const ordered = [...pickupsInScriptOrder(script)].sort(
    (left, right) => RANK[left.status] - RANK[right.status],
  );

  return (
    // Full screen is a wide page and a pickup is a few lines of words: they keep a
    // readable measure in the middle of it rather than running the width.
    <div
      className={`mx-auto flex w-full flex-col gap-3 px-3 py-3 ${big ? 'max-w-[48rem] py-6' : ''}`}
      data-testid="astrid-recorder-pickups"
    >
      {ordered.length === 0 ? (
        <p className="text-xs leading-relaxed text-muted-foreground">
          No pickups yet. Ask your agent to offer one, or make one from a line in the Script view.
        </p>
      ) : null}

      {ordered.map((pickup) => (
        <Pickup key={pickup.id} pickup={pickup} script={script} onEdit={onEdit} focused={pickup.id === focused} />
      ))}
    </div>
  );
}

function Pickup({
  pickup,
  script,
  onEdit,
  focused,
}: {
  readonly pickup: ScriptPickup;
  readonly script: Script;
  readonly onEdit: (edit: ScriptEdit) => readonly string[];
  readonly focused: boolean;
}) {
  const read = readPickup(script, pickup.id);
  const title = read?.title ?? pickup.title;
  const words = read?.text ?? pickup.text_override ?? '';
  const overridden = pickup.text_override !== null;
  const decisions = decisionsFor(pickup, read !== undefined && read.ready);
  const here = useRef<HTMLElement | null>(null);

  // Being taken to a pickup has to be visible: it is scrolled to and its card is
  // the focus, so a keyboard can act on it and a reader hears which one it is.
  useEffect(() => {
    if (!focused) return;
    const card = here.current;
    if (card === null) return;
    // Bringing it into view is best effort — a viewer without it still gets the focus.
    card.scrollIntoView?.({ block: 'nearest' });
    card.focus();
  }, [focused]);

  function decide(status: PickupStatus): void {
    onEdit({ op: 'set-pickup-status', pickupId: pickup.id, status });
  }

  return (
    <article
      ref={here}
      tabIndex={focused ? -1 : undefined}
      data-focused={focused ? 'true' : undefined}
      className={`rounded-md border bg-card p-2 focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring ${
        focused ? 'border-ring' : 'border-border'
      }`}
      data-pickup={pickup.id}
    >
      <div className="flex items-baseline justify-between gap-2">
        <p className="min-w-0 text-sm font-medium">{title}</p>
        <span className="shrink-0 text-xs uppercase tracking-wide text-muted-foreground">
          {STATUS_WORD[pickup.status]}
        </span>
      </div>

      {read !== undefined && read.ready ? (
        <p className="mt-0.5 text-xs text-muted-foreground">
          Card {read.card.label}
          {read.card.title === '' ? '' : ` — ${read.card.title}`}
          {read.overridden ? '' : ` · the card’s words`}
        </p>
      ) : (
        <p className="mt-0.5 text-xs text-muted-foreground">
          The line this pickup replaces is no longer in the script.
        </p>
      )}

      {/* The words to read, once. When they are the person's own they are the
          field itself; the card's line is then the quiet line underneath. When
          they are the card's, the field is the empty one to write over it. */}
      {overridden && read !== undefined && read.ready ? (
        <>
          <div className="mt-2 flex items-baseline gap-2">
            <InPlaceText
              label="Replacement words"
              item={{ kind: 'pickup', id: pickup.id, field: 'text_override' }}
              value={pickup.text_override ?? ''}
              placeholder="Same as the card"
              className="text-sm leading-snug"
              onCommit={(next) =>
                onEdit({ op: 'edit-pickup', pickupId: pickup.id, patch: { text_override: next === '' ? null : next } })
              }
            />
          </div>
          <p className="mt-1 text-xs leading-snug text-muted-foreground" data-testid="pickup-card-words">
            The card says: {read.line.text === '' ? 'nothing yet' : read.line.text}
          </p>
          <button
            type="button"
            className="mt-2 rounded-sm border border-border px-1.5 py-0.5 text-xs text-foreground hover:bg-accent focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring"
            onClick={() => onEdit({ op: 'edit-pickup', pickupId: pickup.id, patch: { text_override: null } })}
          >
            Use the card’s words
          </button>
        </>
      ) : (
        <>
          <p className="mt-2 text-sm leading-snug" data-testid="pickup-words">
            {words === '' ? <span className="text-muted-foreground">No words to read.</span> : words}
          </p>
          {read === undefined || !read.ready ? null : (
            <div className="mt-2 flex items-baseline gap-2">
              <span className="shrink-0 text-xs text-muted-foreground">Your own words</span>
              <InPlaceText
                label="Replacement words"
                item={{ kind: 'pickup', id: pickup.id, field: 'text_override' }}
                value=""
                placeholder="Same as the card"
                className="text-xs"
                onCommit={(next) =>
                  onEdit({ op: 'edit-pickup', pickupId: pickup.id, patch: { text_override: next === '' ? null : next } })
                }
              />
            </div>
          )}
        </>
      )}

      {pickup.points === null ? null : (
        <ul className="mt-2 list-disc pl-5 text-xs text-muted-foreground">
          {pickup.points.map((point) => (
            <li key={point.id}>{point.text}</li>
          ))}
        </ul>
      )}
      {pickup.direction === null ? null : (
        <p className="mt-1 text-xs leading-snug text-muted-foreground">{pickup.direction}</p>
      )}

      <div className="mt-2 flex flex-wrap items-center gap-1">
        {decisions.map((decision) => (
          <Action key={decision.label} onClick={() => decide(decision.status)}>
            {decision.label}
          </Action>
        ))}
      </div>
    </article>
  );
}

/** One decision a pickup offers: the words on the button, and the state it sets. */
interface Decision {
  readonly label: string;
  readonly status: PickupStatus;
}

/**
 * What can be done with this pickup. A pickup with nothing left to read — its
 * line has gone — can still be set aside or brought back, and marking words
 * recorded that are not there is not offered.
 */
function decisionsFor(pickup: ScriptPickup, readable: boolean): readonly Decision[] {
  if (pickup.status === 'open') {
    return readable
      ? [
          { label: 'Mark recorded', status: 'recorded' },
          { label: 'Dismiss', status: 'dismissed' },
        ]
      : [{ label: 'Dismiss', status: 'dismissed' }];
  }
  const reopen: Decision = { label: 'Reopen', status: 'open' };
  if (!readable) return [reopen];
  return [
    reopen,
    pickup.status === 'dismissed'
      ? { label: 'Mark recorded', status: 'recorded' }
      : { label: 'Dismiss', status: 'dismissed' },
  ];
}

function Action({ onClick, children }: { readonly onClick: () => void; readonly children: string }) {
  return (
    <button
      type="button"
      onClick={onClick}
      className="rounded-sm border border-border px-1.5 py-0.5 text-xs hover:bg-accent focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring"
    >
      {children}
    </button>
  );
}
