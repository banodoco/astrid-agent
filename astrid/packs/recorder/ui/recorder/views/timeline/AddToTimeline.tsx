/**
 * Put a take that is in Astrid on the timeline at the playhead. One button, and one sentence after it:
 * where it went and how to undo it, or what stopped it. Not shown where the editor offers no way to
 * place stored media. Pressing twice quickly places one clip: the adder ignores a press while one is under way.
 */
import { canPlace, type AstridHost } from '../../addToAstrid';
import type { RecorderServices } from '../../services';
import type { TakeRecord } from '../../takes';
import { useAdder } from '../add/useAdder';

const BUTTON =
  'rounded-sm border border-border px-2 py-1 text-xs text-foreground hover:bg-accent focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring disabled:opacity-60 disabled:hover:bg-transparent';

export function AddToTimeline({
  services,
  host,
  record,
}: {
  readonly services: RecorderServices;
  readonly host: AstridHost;
  readonly record: TakeRecord;
}) {
  const { adder } = services;
  const state = useAdder(adder).places.get(record.documentId);
  if (!canPlace(host)) return null;
  const working = state?.kind === 'working';

  return (
    <>
      <button
        type="button"
        className={BUTTON}
        disabled={working}
        aria-busy={working}
        onClick={() => void adder.place(record, host)}
      >
        Add to timeline
      </button>
      {state === undefined || state.kind === 'working' ? null : (
        <p
          className="basis-full text-xs leading-relaxed text-foreground"
          role={state.kind === 'refused' ? 'alert' : 'status'}
          data-testid="astrid-recorder-place-note"
        >
          {state.message}
        </p>
      )}
    </>
  );
}
