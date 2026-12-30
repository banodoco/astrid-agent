/**
 * Said once: a recording that was still going when its tab closed has been found
 * and kept. It is marked partial, with what was written up to then, and sits with
 * the other takes. The notice goes when the person has read it, and does not come
 * back for the same take.
 */
import type { RecordFlow, FlowState } from './flow';
import { length, when } from './run';

export function RecoveryNotice({
  recovered,
  flow,
  onShow,
}: {
  readonly recovered: FlowState['recovered'];
  readonly flow: RecordFlow;
  /** Take the person to the takes. */
  readonly onShow: () => void;
}) {
  if (recovered.length === 0) return null;
  return (
    <section
      role="status"
      className="m-3 rounded-md border border-border bg-card p-2"
      data-testid="astrid-recorder-recovered"
    >
      {recovered.map((found) => (
        <p key={found.id} className="text-xs leading-relaxed">
          {found.take === null
            ? `A recording was interrupted. ${found.note ?? 'Nothing could be kept.'}`
            : `A recording that was interrupted has been kept (${length(found.take.duration_seconds)}, started ${when(found.take.started_at)}). It is marked partial, with what was saved up to then.`}
        </p>
      ))}
      <div className="mt-2 flex items-center gap-2">
        <button
          type="button"
          className="rounded-sm border border-border px-1.5 py-0.5 text-xs text-foreground hover:bg-accent focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring"
          onClick={onShow}
        >
          See it under Takes
        </button>
        <button
          type="button"
          className="rounded-sm border border-border px-1.5 py-0.5 text-xs text-foreground hover:bg-accent focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring"
          onClick={() => flow.acknowledge(recovered.map((found) => found.id))}
        >
          Got it
        </button>
      </div>
    </section>
  );
}
