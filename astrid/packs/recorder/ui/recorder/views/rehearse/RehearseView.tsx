/**
 * The Rehearse view: one card at a time, large, with a timer to read it against.
 *
 * It runs the whole script, card by card, or only the open pickups — a pickup
 * shows the words to read, which are its own when it has them and the card's
 * line otherwise. Previous and Next move through it, the position says where the
 * reader is, and the timer runs from the moment the current card appeared against
 * that card's target, so a card that has no target is simply timed.
 *
 * Arrow keys and Space do the same as Next and Previous. The area takes the
 * keyboard as soon as the view opens, so they work at once, but they are ignored
 * in a field or on a button: typing space into a control must not move the
 * rehearsal on. Leaving the view, or the host hiding the panel, stops the timer.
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

export function RehearseView({ script, visible, spot, onSpot }: RehearseViewProps) {
  const modeField = useId();
  const [elapsed, setElapsed] = useState(0);
  const [run, setRun] = useState(0);
  const area = useRef<HTMLDivElement | null>(null);
  const mode = spot.mode;
  const prompts = promptsFor(script, mode);
  const index = Math.min(spot.index, Math.max(0, prompts.length - 1));
  const current = prompts[index];

  // The keys belong to this view, so they work the moment it opens.
  useEffect(() => {
    area.current?.focus();
  }, []);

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
      onKeyDown={onKeyDown}
      data-testid="astrid-recorder-rehearse"
      className="flex flex-col gap-3 px-3 py-3 focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring"
    >
      <div className="flex items-center gap-2">
        <label className="text-[11px] text-muted-foreground" htmlFor={modeField}>
          Run
        </label>
        <select
          id={modeField}
          value={mode}
          onChange={(event) => onSpot({ mode: event.target.value === 'pickups' ? 'pickups' : 'script', index: 0 })}
          className="rounded-sm border border-border bg-background px-1 py-0.5 text-[11px] focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring"
        >
          <option value="script">The whole script</option>
          <option value="pickups">{`Open pickups (${openPickups(script).length})`}</option>
        </select>
      </div>

      {current === undefined ? (
        <p className="text-xs leading-relaxed text-muted-foreground">
          {mode === 'pickups'
            ? 'No open pickups to read. Make one from a line in the Script view.'
            : 'Nothing to rehearse yet. Write the script first.'}
        </p>
      ) : (
        <>
          <div className="flex items-baseline justify-between gap-2 text-[11px] text-muted-foreground">
            <span data-testid="rehearse-position">
              {index + 1} of {prompts.length}
            </span>
            <span data-testid="rehearse-elapsed">
              {clock(elapsed)}
              {current.target === null ? null : ` of ${clock(current.target * 1000)}`}
              {current.target !== null && elapsed > current.target * 1000 ? ' — over' : null}
            </span>
          </div>

          <div className="rounded-md border border-border bg-card p-3">
            <p className="text-[11px] uppercase tracking-wide text-muted-foreground">{current.label}</p>
            {current.title === '' ? null : <p className="mt-0.5 text-sm font-medium">{current.title}</p>}
            {current.where === null ? null : (
              <p className="mt-0.5 text-[11px] text-muted-foreground">
                {current.where}
                {current.own ? ' · your own words' : ' · the card’s words'}
              </p>
            )}
            <ul className="mt-3 flex flex-col gap-2">
              {current.lines.map((line) => (
                <li key={`${line.label}-${line.text}`} className="text-base leading-relaxed">
                  {line.text}
                </li>
              ))}
            </ul>
            {current.points.length > 0 ? (
              <ul className="mt-3 list-disc pl-5 text-xs text-muted-foreground">
                {current.points.map((point) => (
                  <li key={point.id}>{point.text}</li>
                ))}
              </ul>
            ) : null}
            {current.direction === null ? null : (
              <p className="mt-3 text-xs leading-snug text-muted-foreground">{current.direction}</p>
            )}
          </div>

          {current.target === null ? null : (
            <div className="h-1 w-full overflow-hidden rounded-full bg-muted">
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
              className="rounded-sm border border-border px-2 py-1 text-[11px] hover:bg-accent focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring"
            >
              Previous
            </button>
            <button
              type="button"
              onClick={() => go(index + 1)}
              className="rounded-sm border border-border px-2 py-1 text-[11px] hover:bg-accent focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring"
            >
              Next
            </button>
            <button
              type="button"
              onClick={() => setRun((count) => count + 1)}
              className="rounded-sm border border-border px-2 py-1 text-[11px] hover:bg-accent focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring"
            >
              Restart
            </button>
            <p className="ml-auto text-[11px] text-muted-foreground">← → or Space</p>
          </div>
        </>
      )}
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
