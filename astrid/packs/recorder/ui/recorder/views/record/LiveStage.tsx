/**
 * The screen from the click on Record to Stop: the count, then the take.
 *
 * The words to read are the biggest thing on it, and they come from the frozen
 * run, never the live script. In full screen they sit at the top centre, close to
 * the lens, in a narrow column so the eyes barely move; the title, points and
 * direction are smaller below them, and the preview is small in the corner of the
 * bar. In the sidebar the preview is above the words. The bar says what is
 * happening in words — a red dot and "Recording", the time on this card and in
 * the take — and holds Previous, Next and Stop. Nothing on this screen edits,
 * changes view or opens a pop-up. Escape does not stop a take.
 *
 * The rehearsal keys work the same here: the arrows and Space move to the
 * previous and next card, except in a field or on a button.
 *
 * In lens view (`lens.tsx`) the words are at the very top of the window with the
 * person's own picture behind them, and the bar is the panel's one bar at the bottom.
 * The take is the same: only where things are drawn changes.
 */
import { useEffect, useRef, useState, type KeyboardEvent } from 'react';
import type { RecorderEngine } from '../../engine';
import { LensEnterButton, LensStage, LensWords, useLens } from '../../lens';
import { clock, editorKey, readingKey } from '../../readingKeys';
import { LevelMeter, LivePreview } from './Widgets';
import type { RecorderState } from './useRecorder';
import type { Run, RunCard } from './run';

const BUTTON =
  'rounded-sm border border-border px-3 py-1.5 text-sm text-foreground hover:bg-accent focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring disabled:opacity-50';
const STOP =
  'rounded-sm bg-destructive px-4 py-1.5 text-sm font-medium text-destructive-foreground hover:opacity-90 focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring disabled:opacity-50';

/** What the stage is doing, in the order a take goes through it. */
export type LiveKind = 'countdown' | 'starting' | 'recording' | 'stopping';

export function LiveStage({
  recorder,
  run,
  kind,
  big,
  visible,
}: {
  readonly recorder: RecorderState;
  readonly run: Run;
  readonly kind: LiveKind;
  readonly big: boolean;
  readonly visible: boolean;
}) {
  const { engine, flow } = recorder.services;
  const card = run.cards[recorder.flow.index] ?? run.cards[0]!;
  const area = useRef<HTMLDivElement | null>(null);
  const now = useNow(kind === 'recording' && visible);
  const lens = useLens();

  // The keyboard is on the reading from the first moment, so the keys work at once.
  const counting = kind === 'countdown';
  useEffect(() => {
    area.current?.focus();
  }, [counting]);

  // On the whole stage, buttons included: the keys work from Next as they do from the words.
  function onKeyDown(event: KeyboardEvent<HTMLDivElement>): void {
    if (event.key === 'Escape' && kind === 'countdown') {
      // Only the count is called off by Escape; a take that is recording never is.
      event.preventDefault();
      flow.cancel();
      return;
    }
    // In lens view the window's own way out (Escape) leaves it, and never the take.
    if (event.key === 'Escape' && lens.bare) return;
    if (kind === 'recording' || kind === 'starting') {
      const key = readingKey(event);
      if (key !== null) {
        event.preventDefault();
        flow.go(recorder.flow.index + (key === 'next' ? 1 : -1));
        return;
      }
    }
    // Everything else the editor would act on — play, seek, split, delete, undo — is not for this screen.
    if (editorKey(event)) event.preventDefault();
  }

  const preview =
    run.capture === 'camera' ? (
      <LivePreview
        engine={engine}
        label="Your camera, mirrored"
        className={big ? 'h-24 w-auto rounded-md border border-border bg-muted object-cover' : 'aspect-video max-h-40 w-full rounded-md bg-muted object-cover'}
      />
    ) : null;

  if (lens.bare) {
    return (
      <LensStage
        engine={run.capture === 'camera' ? engine : null}
        cardKey={card.promptId}
        label="What to read"
        testId="astrid-recorder-live"
        areaRef={area}
        onKeyDown={onKeyDown}
        bar={
          <>
            <Status recorder={recorder} run={run} card={card} kind={kind} now={now} />
            <Controls recorder={recorder} run={run} engine={engine} kind={kind} />
            {run.capture === 'voice' ? (
              <div className="w-28">
                <LevelMeter engine={engine} />
              </div>
            ) : null}
          </>
        }
      >
        <LensWords card={card} />
      </LensStage>
    );
  }

  return (
    <div
      className="relative flex min-h-0 flex-1 flex-col"
      data-testid="astrid-recorder-live"
      data-size={big ? 'full' : 'sidebar'}
      onKeyDown={onKeyDown}
    >
      <div
        ref={area}
        role="group"
        aria-label="What to read"
        tabIndex={0}
        data-autofocus={big ? 'true' : undefined}
        className={`flex min-h-0 flex-1 flex-col overflow-y-auto focus:outline-none focus-visible:outline-none ${
          big ? 'px-6 pb-4 pt-6' : 'gap-2 px-3 py-3'
        }`}
      >
        {big ? null : preview}
        <Words card={card} big={big} />
      </div>

      <div className="flex shrink-0 flex-wrap items-center gap-x-4 gap-y-2 border-t border-border bg-background px-3 py-2">
        <Status recorder={recorder} run={run} card={card} kind={kind} now={now} />
        <Controls recorder={recorder} run={run} engine={engine} kind={kind} />
        <div className="ml-auto flex min-w-0 items-center gap-2">
          <LensEnterButton />
          {run.capture === 'voice' ? (
            <div className="w-28">
              <LevelMeter engine={engine} />
            </div>
          ) : big ? (
            preview
          ) : null}
        </div>
      </div>
    </div>
  );
}

/** The card's words, largest; then what it is called, what to land and how to say it. */
function Words({ card, big }: { readonly card: RunCard; readonly big: boolean }) {
  return (
    <div
      data-testid="astrid-recorder-words"
      className={big ? 'mx-auto flex w-full max-w-[30rem] flex-col gap-6 text-center' : 'flex w-full flex-col gap-3'}
    >
      <ul className={`flex flex-col ${big ? 'gap-5' : 'gap-3'}`}>
        {card.lines.map((line) => (
          <li key={`${line.label}-${line.text}`} className={big ? 'text-[2.5rem] font-medium leading-[1.25]' : 'text-xl font-medium leading-snug'}>
            {line.text}
          </li>
        ))}
      </ul>
      <div className={`flex flex-col gap-1 text-muted-foreground ${big ? 'text-sm' : 'text-xs'}`}>
        <p className="uppercase tracking-wide">
          {card.label}
          {card.title === '' ? '' : ` · ${card.title}`}
        </p>
        {card.where === null ? null : <p>{card.where}</p>}
        {card.points.length > 0 ? (
          <ul className={`list-disc ${big ? 'list-inside' : 'pl-5'}`}>
            {card.points.map((point) => (
              <li key={point.id}>{point.text}</li>
            ))}
          </ul>
        ) : null}
        {card.direction === null ? null : <p className="leading-snug">{card.direction}</p>}
      </div>
    </div>
  );
}

function Status({
  recorder,
  run,
  card,
  kind,
  now,
}: {
  readonly recorder: RecorderState;
  readonly run: Run;
  readonly card: RunCard;
  readonly kind: LiveKind;
  readonly now: number;
}) {
  const { flow } = recorder;
  if (kind === 'countdown') {
    return (
      <p className="flex items-baseline gap-2 text-sm" data-testid="astrid-recorder-countdown">
        Starting in <span className="text-2xl font-semibold tabular-nums">{flow.count}</span>
      </p>
    );
  }
  if (kind === 'starting') return <p className="text-sm">Starting…</p>;
  if (kind === 'stopping') return <p className="text-sm">Saving the take…</p>;
  const since = flow.takeSince ?? now;
  const cardSince = flow.cardSince ?? now;
  return (
    <div className="flex flex-wrap items-center gap-x-4 gap-y-1">
      <p className="flex items-center gap-2 text-sm font-medium" data-testid="astrid-recorder-recording">
        <span aria-hidden="true" className="h-3 w-3 rounded-full bg-destructive" />
        Recording
      </p>
      <p className="text-xs tabular-nums text-muted-foreground">
        <span data-testid="astrid-recorder-card-time">
          {`Card ${clock(now - cardSince)}`}
          {card.target === null ? '' : ` of ${clock(card.target * 1000)}`}
        </span>
        {' · '}
        <span data-testid="astrid-recorder-take-time">{`Take ${clock(now - since)}`}</span>
        {' · '}
        <span data-testid="astrid-recorder-position">{`${flow.index + 1} of ${run.cards.length}`}</span>
      </p>
    </div>
  );
}

function Controls({
  recorder,
  run,
  engine,
  kind,
}: {
  readonly recorder: RecorderState;
  readonly run: Run;
  readonly engine: RecorderEngine;
  readonly kind: LiveKind;
}) {
  const { flow } = recorder.services;
  const index = recorder.flow.index;
  if (kind === 'countdown') {
    return (
      <button type="button" className={BUTTON} onClick={() => flow.cancel()}>
        Cancel
      </button>
    );
  }
  if (kind === 'starting') {
    return (
      <button type="button" className={BUTTON} onClick={() => void engine.stop()}>
        Cancel
      </button>
    );
  }
  const stopping = kind === 'stopping';
  return (
    <div className="flex items-center gap-2">
      <button type="button" className={BUTTON} disabled={stopping || index === 0} onClick={() => flow.go(index - 1)}>
        Previous
      </button>
      <button
        type="button"
        className={BUTTON}
        disabled={stopping || index >= run.cards.length - 1}
        onClick={() => flow.go(index + 1)}
      >
        Next
      </button>
      <button type="button" className={STOP} disabled={stopping} onClick={() => void engine.stop()}>
        Stop
      </button>
      {stopping ? null : <p className="text-xs text-muted-foreground">← → or Space</p>}
    </div>
  );
}

/** The time now, drawn a few times a second while something on screen runs against it. */
function useNow(running: boolean): number {
  const [now, setNow] = useState(() => Date.now());
  useEffect(() => {
    setNow(Date.now());
    if (!running) return;
    const tick = window.setInterval(() => setNow(Date.now()), 250);
    return () => window.clearInterval(tick);
  }, [running]);
  return now;
}
