/**
 * One take that is in Astrid: when it was recorded, camera or voice, how long, which cards it covers,
 * whether it is complete, and Add to timeline. It is read from the project's own take document, so it
 * says what the take kept, never what is on this device.
 *
 * A take that was added but whose copy on this device has not been cleared yet is shown here once, with
 * a way to finish clearing it.
 */
import type { AstridHost } from '../../addToAstrid';
import type { LocalTake } from '../../localTakes';
import type { Script } from '../../script';
import type { RecorderServices } from '../../services';
import type { TakeRecord } from '../../takes';
import { AddToAstrid } from '../add/AddToAstrid';
import { coverage, length, when } from '../record/run';
import { AddToTimeline } from './AddToTimeline';

export function AstridTakeRow({
  services,
  host,
  record,
  script,
  local,
}: {
  readonly services: RecorderServices;
  readonly host: AstridHost;
  readonly record: TakeRecord;
  readonly script: Script | null;
  /** The copy still on this device, when adding finished but clearing it did not. */
  readonly local: LocalTake | null;
}) {
  const { take } = record;
  return (
    <li data-take-document={record.documentId} className="rounded-md border border-border bg-card p-2">
      <p className="text-sm">
        {when(take.recorded_at)} · {take.capture === 'camera' ? 'Camera' : 'Voice only'} · {length(take.duration_seconds)}{' '}
        <span className="text-xs text-muted-foreground">In Astrid</span>
      </p>
      <p className="mt-0.5 text-xs text-muted-foreground">
        {coverage(take, script)} · {take.completion === 'complete' ? 'Complete' : 'Partial'}
      </p>
      {take.completion === 'partial' && take.partial_reason !== undefined ? (
        <p className="mt-1 text-xs leading-relaxed text-muted-foreground">{take.partial_reason}</p>
      ) : null}
      {take.cards_note === undefined ? null : (
        <p className="mt-1 text-xs leading-relaxed text-muted-foreground">{take.cards_note}</p>
      )}
      <div className="mt-2 flex flex-wrap items-center gap-1">
        <AddToTimeline services={services} host={host} record={record} />
        {local === null ? null : (
          <AddToAstrid services={services} host={host} take={local} label="Clear the copy on this device" />
        )}
      </div>
      {local === null ? null : (
        <p className="mt-1 text-xs leading-relaxed text-muted-foreground">
          A copy of this take is still on this device.
        </p>
      )}
    </li>
  );
}
