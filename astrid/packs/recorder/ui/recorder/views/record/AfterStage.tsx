/**
 * The screen after Stop: the take plays right there, with its cards as jump
 * points, and says plainly what was kept.
 *
 * A complete take says so. A partial one says what was kept and why it stopped; a
 * take whose cards could not be matched to the recording says that too. Nothing
 * recorded says nothing was kept. "Record again" and "Done" are the two ways on.
 *
 * Recording a pickup never marks it recorded: the person listens, and then each
 * pickup the take read offers "Mark recorded", which is the pack's own edit like
 * any other and can be undone from Pickups.
 */
import { useState } from 'react';
import type { TakeResult } from '../../engine';
import { openPickups } from '../../pickups';
import type { RecorderSession } from '../../session';
import { TakePlayer } from './TakePlayer';
import { length } from './run';
import type { RecorderState } from './useRecorder';

const BUTTON =
  'rounded-sm border border-border px-3 py-1.5 text-sm text-foreground hover:bg-accent focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring';
const PRIMARY =
  'rounded-sm bg-primary px-3 py-1.5 text-sm font-medium text-primary-foreground hover:opacity-90 focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring';

export function AfterStage({
  recorder,
  result,
  session,
  onAgain,
  onDone,
}: {
  readonly recorder: RecorderState;
  readonly result: TakeResult;
  readonly session: RecorderSession;
  readonly onAgain: () => void;
  readonly onDone: () => void;
}) {
  const { services } = recorder;
  const { take } = result;
  const run = recorder.flow.run;
  const [marked, setMarked] = useState<ReadonlySet<string>>(new Set());
  const [refused, setRefused] = useState<readonly string[]>([]);

  // The pickups this take read that are still open in the script, to be marked by the person:
  // only the ones it reached, which its card marks say when it has them.
  const open = new Set(session.script === null ? [] : openPickups(session.script).map((pickup) => pickup.id));
  const reached = new Set(
    take === null ? [] : (take.marks.length > 0 ? take.marks.map((m) => m.prompt_id) : take.prompts.map((p) => p.id)),
  );
  const offered = (run?.cards ?? []).filter(
    (card) =>
      card.pickupId !== null && reached.has(card.promptId) && (open.has(card.pickupId) || marked.has(card.pickupId)),
  );

  function mark(pickupId: string): void {
    const reasons = session.edit({ op: 'set-pickup-status', pickupId, status: 'recorded' });
    setRefused(reasons);
    if (reasons.length === 0) setMarked((now) => new Set(now).add(pickupId));
  }

  return (
    <section className="mx-auto flex w-full max-w-[40rem] flex-col gap-3 px-3 py-3" data-testid="astrid-recorder-after">
      {take === null ? (
        <p className="text-sm" role="status">
          Nothing was recorded, so no take was kept.
        </p>
      ) : result.outcome === 'complete' ? (
        <p className="text-sm font-medium">{`Your take is saved on this device (${length(take.duration_seconds)}).`}</p>
      ) : (
        <div className="rounded-md border border-border bg-card p-2">
          <p className="text-sm font-medium">{`This take stopped early. ${length(take.duration_seconds)} of it was kept.`}</p>
          {result.reason === null ? null : (
            <p className="mt-1 text-xs leading-relaxed text-muted-foreground">{result.reason.message}</p>
          )}
        </div>
      )}
      {take === null && result.reason !== null ? (
        <p className="text-xs leading-relaxed text-muted-foreground">{result.reason.message}</p>
      ) : null}
      {result.cards === null ? null : (
        <p className="text-xs leading-relaxed text-muted-foreground">{result.cards}</p>
      )}
      {result.lengthNote === null ? null : (
        <p className="text-xs leading-relaxed text-muted-foreground">{result.lengthNote}</p>
      )}

      {take === null ? null : (
        <TakePlayer take={take} takes={services.takes} files={services.files} script={session.script} />
      )}

      {offered.length === 0 ? null : (
        <div className="flex flex-col gap-1 rounded-md border border-border bg-card p-2" data-testid="astrid-recorder-mark">
          <p className="text-xs leading-relaxed text-muted-foreground">
            Recording a pickup does not mark it recorded. Listen first, then mark it if you are happy with it.
          </p>
          {offered.map((card) => {
            const id = card.pickupId as string;
            const done = marked.has(id);
            return (
              <div key={id} className="flex items-center gap-2">
                <p className="min-w-0 flex-1 truncate text-xs">{card.pickupTitle ?? card.title}</p>
                {done ? (
                  <p className="text-xs text-muted-foreground">Marked recorded</p>
                ) : (
                  <button
                    type="button"
                    className={BUTTON}
                    aria-label={offered.length === 1 ? 'Mark recorded' : `Mark recorded: ${card.pickupTitle ?? card.title}`}
                    onClick={() => mark(id)}
                  >
                    Mark recorded
                  </button>
                )}
              </div>
            );
          })}
          {refused.length === 0 ? null : (
            <p className="text-xs text-foreground" role="alert">
              {refused.join(' ')}
            </p>
          )}
        </div>
      )}

      <div className="flex items-center gap-2">
        <button type="button" className={PRIMARY} onClick={onAgain}>
          Record again
        </button>
        <button type="button" className={BUTTON} onClick={onDone}>
          Done
        </button>
      </div>
    </section>
  );
}
