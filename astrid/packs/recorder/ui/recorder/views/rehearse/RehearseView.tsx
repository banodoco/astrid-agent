/**
 * The Rehearse view: one card at a time, large, with a timer to read it against.
 *
 * It runs the whole script, card by card, or only the open pickups — a pickup
 * shows the words to read, which are its own when it has them and the card's
 * line otherwise. Previous, Next and Restart move through it, the position says
 * where the reader is, and the timer runs from the moment the current card
 * appeared against that card's target, so a card that has no target is simply
 * timed.
 *
 * In the editor's full screen this is the whole page, and it is sized for
 * reading aloud from a couple of metres away: the spoken words take the largest
 * type the panel has, the card sits in a centred column a few words wide rather
 * than across a wide screen, and the title, points, direction, buttons and timer
 * are all in proportion to that. The page scrolls; nothing is clipped.
 *
 * Arrow keys and Space do the same as Next and Previous. The area takes the
 * keyboard as soon as the view opens — and as soon as full screen does — so they
 * work at once, but they are ignored in a field or on a button: typing space
 * into a control must not move the rehearsal on. Leaving the view, or the host
 * hiding the panel, stops the timer.
 *
 * Where the reader had got to lives above this view (`session.ts`), so leaving
 * Rehearse for the script and coming back puts them on the same card.
 */
import { useEffect, useId, useRef, useState, type KeyboardEvent } from 'react';
import { openPickups, readPickup } from '../../pickups';
import type { RehearseSpot } from '../../session';
import type { Script, ScriptPoint } from '../../script';

export type RehearseMode = RehearseSpot['mode'];

export interface RehearseViewProps {
  readonly script: Script;
  /** Hidden panels stay mounted; nothing ticks while this is false. */
  readonly visible: boolean;
  /** True when the panel fills the editor: the words are read from across a room. */
  readonly big: boolean;
  /** Where the reader was, kept by the panel so it survives leaving this view. */
  readonly spot: RehearseSpot;
  readonly onSpot: (spot: RehearseSpot) => void;
}

/** One thing to read: a card, or one open pickup. */
interface Prompt {
  readonly key: string;
  readonly label: string;
  readonly title: string;
  /** Where a pickup's words come from, e.g. `Card 4 — The lighting desk`. */
  readonly where: string | null;
  /** True when these are the pickup's own words rather than the card's line. */
  readonly own: boolean;
  readonly lines: readonly { readonly label: string; readonly text: string }[];
  readonly points: readonly ScriptPoint[];
  readonly direction: string | null;
  readonly target: number | null;
}

/** Every size the view uses, in one place, since full screen changes all of them. */
const TYPE = {
  big: {
    // The column is wide enough for a spoken line — a thirteen-word line breaks
    // into two rows — and is never wider than the page it is on. It is sized in
    // pixels rather than in `ch`, because a measure in characters would be
    // measured against the small type around it, not the words being read.
    column: 'mx-auto w-full max-w-[62rem] gap-5',
    words: 'text-[2.75rem] leading-[1.3]',
    title: 'text-xl',
    points: 'text-base',
    direction: 'text-base',
    quiet: 'text-sm',
    button: 'px-3 py-1.5 text-sm',
    card: 'rounded-lg p-5',
    select: 'px-2 py-1 text-sm',
  },
  sidebar: {
    column: 'w-full gap-3',
    words: 'text-base leading-relaxed',
    title: 'text-sm',
    points: 'text-xs',
    direction: 'text-xs',
    quiet: 'text-xs',
    button: 'px-2 py-1 text-xs',
    card: 'rounded-md p-3',
    select: 'px-1 py-0.5 text-xs',
  },
} as const;

export function RehearseView({ script, visible, big, spot, onSpot }: RehearseViewProps) {
  const modeField = useId();
  const [elapsed, setElapsed] = useState(0);
  const [run, setRun] = useState(0);
  const area = useRef<HTMLDivElement | null>(null);
  const mode = spot.mode;
  const prompts = promptsFor(script, mode);
  const index = Math.min(spot.index, Math.max(0, prompts.length - 1));
  const current = prompts[index];
  const type = big ? TYPE.big : TYPE.sidebar;

  // The keys belong to this view, so they work the moment it opens. Full screen is
  // announced to the host the same way, so its own choice of first focus is this.
  useEffect(() => {
    area.current?.focus();
  }, [big]);

  useEffect(() => {
    setElapsed(0);
    if (!visible || prompts.length === 0) return;
    const started = Date.now();
    const tick = setInterval(() => setElapsed(Date.now() - started), 200);
    return () => clearInterval(tick);
  }, [visible, mode, index, run, prompts.length, current?.key]);

  function go(to: number): void {
    onSpot({ mode, index: Math.max(0, Math.min(prompts.length - 1, to)) });
  }

  function onKeyDown(event: KeyboardEvent<HTMLDivElement>): void {
    if (event.defaultPrevented || event.altKey || event.ctrlKey || event.metaKey || event.shiftKey) return;
    if (inField(event.target)) return;
    if (event.key === ' ' && isControl(event.target)) return;
    if (event.key === 'ArrowLeft') {
      event.preventDefault();
      go(index - 1);
      return;
    }
    if (event.key === 'ArrowRight' || event.key === ' ') {
      event.preventDefault();
      go(index + 1);
    }
  }

  return (
    <div
      ref={area}
      role="group"
      aria-label="Rehearsal"
      tabIndex={0}
      data-autofocus={big ? 'true' : undefined}
      data-size={big ? 'full' : 'sidebar'}
      onKeyDown={onKeyDown}
      data-testid="astrid-recorder-rehearse"
      // The area takes the keyboard, but it does not wear a ring for it: in the
      // sidebar a ring around the whole scroll area is clipped into a line across
      // the panel, and the keys are already spelled out beside the buttons.
      className={`flex min-h-0 flex-col px-3 py-3 focus:outline-none focus-visible:outline-none ${
        big ? 'gap-6 px-4 py-6' : ''
      }`}
    >
      <div className={`flex flex-col ${type.column}`}>
        <div className="flex items-center gap-2">
          <label className={`text-muted-foreground ${type.quiet}`} htmlFor={modeField}>
            Run
          </label>
          <select
            id={modeField}
            value={mode}
            onChange={(event) => onSpot({ mode: event.target.value === 'pickups' ? 'pickups' : 'script', index: 0 })}
            className={`rounded-sm border border-border bg-background focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring ${type.select}`}
          >
            <option value="script">The whole script</option>
            <option value="pickups">{`Open pickups (${openPickups(script).length})`}</option>
          </select>
        </div>

        {current === undefined ? (
          <p className={`leading-relaxed text-muted-foreground ${big ? 'text-base' : 'text-xs'}`}>
            {mode === 'pickups'
              ? 'No open pickups to read. Make one from a line in the Script view.'
              : 'Nothing to rehearse yet. Write the script first.'}
          </p>
        ) : (
          <>
            <div className={`flex items-baseline justify-between gap-2 text-muted-foreground ${type.quiet}`}>
              <span data-testid="rehearse-position">
                {index + 1} of {prompts.length}
              </span>
              <span data-testid="rehearse-elapsed">
                {clock(elapsed)}
                {current.target === null ? null : ` of ${clock(current.target * 1000)}`}
                {current.target !== null && elapsed > current.target * 1000 ? ' — over' : null}
              </span>
            </div>

            <div className={`border border-border bg-card ${type.card}`}>
              <p className={`uppercase tracking-wide text-muted-foreground ${type.quiet}`}>{current.label}</p>
              {current.title === '' ? null : (
                <p className={`mt-1 font-medium ${type.title}`}>{current.title}</p>
              )}
              {current.where === null ? null : (
                <p className={`mt-1 text-muted-foreground ${type.quiet}`}>
                  {current.where}
                  {current.own ? ' · your own words' : ' · the card’s words'}
                </p>
              )}
              <ul className={big ? 'mt-5 flex flex-col gap-4' : 'mt-3 flex flex-col gap-2'}>
                {current.lines.map((line) => (
                  <li key={`${line.label}-${line.text}`} className={type.words}>
                    {line.text}
                  </li>
                ))}
              </ul>
              {current.points.length > 0 ? (
                <ul className={`mt-4 list-disc pl-5 text-muted-foreground ${type.points}`}>
                  {current.points.map((point) => (
                    <li key={point.id}>{point.text}</li>
                  ))}
                </ul>
              ) : null}
              {current.direction === null ? null : (
                <p className={`mt-4 leading-snug text-muted-foreground ${type.direction}`}>{current.direction}</p>
              )}
            </div>

            {current.target === null ? null : (
              <div className={`w-full overflow-hidden rounded-full bg-muted ${big ? 'h-2' : 'h-1'}`}>
                <div
                  className="h-full bg-primary"
                  style={{ width: `${Math.min(100, (elapsed / (current.target * 1000)) * 100)}%` }}
                />
              </div>
            )}

            <div className="flex items-center gap-2">
              <button
                type="button"
                onClick={() => go(index - 1)}
                className={`rounded-sm border border-border hover:bg-accent focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring ${type.button}`}
              >
                Previous
              </button>
              <button
                type="button"
                onClick={() => go(index + 1)}
                className={`rounded-sm border border-border hover:bg-accent focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring ${type.button}`}
              >
                Next
              </button>
              <button
                type="button"
                onClick={() => setRun((count) => count + 1)}
                className={`rounded-sm border border-border hover:bg-accent focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring ${type.button}`}
              >
                Restart
              </button>
              <p className={`ml-auto text-muted-foreground ${type.quiet}`}>← → or Space</p>
            </div>
          </>
        )}
      </div>
    </div>
  );
}

/** The things to read, in the order they are read. */
function promptsFor(script: Script, mode: RehearseMode): readonly Prompt[] {
  if (mode === 'script') {
    return script.cards.map((card) => ({
      key: card.id,
      label: card.label,
      title: card.title,
      where: null,
      own: false,
      lines: card.lines.map((line) => ({ label: line.label, text: line.text })),
      points: card.points,
      direction: card.direction,
      target: card.target_seconds,
    }));
  }

  const prompts: Prompt[] = [];
  for (const pickup of openPickups(script)) {
    const read = readPickup(script, pickup.id);
    // A pickup whose line has gone has nothing to read; the Pickups view says so.
    if (read === undefined || !read.ready) continue;
    prompts.push({
      key: pickup.id,
      label: read.line.label,
      title: read.title,
      where: `Card ${read.card.label}${read.card.title === '' ? '' : ` — ${read.card.title}`}`,
      own: read.overridden,
      lines: [{ label: read.line.label, text: read.text }],
      points: read.points,
      direction: read.direction,
      target: read.target_seconds,
    });
  }
  return prompts;
}

/** True while the focus is in something a person types into, where Space and the arrows belong to the field. */
function inField(target: EventTarget | null): boolean {
  const element = target as HTMLElement | null;
  if (element === null || typeof element.tagName !== 'string') return false;
  const tag = element.tagName.toLowerCase();
  return tag === 'input' || tag === 'textarea' || tag === 'select' || element.isContentEditable === true;
}

/** True while the focus is on something Space would press, so it must not also move the rehearsal on. */
function isControl(target: EventTarget | null): boolean {
  const element = target as HTMLElement | null;
  if (element === null || typeof element.closest !== 'function') return false;
  return element.closest('button, a, summary') !== null;
}

/** Milliseconds as `m:ss`. */
function clock(milliseconds: number): string {
  const seconds = Math.max(0, Math.floor(milliseconds / 1000));
  return `${Math.floor(seconds / 60)}:${String(seconds % 60).padStart(2, '0')}`;
}
