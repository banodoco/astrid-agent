/**
 * The one line under a finished take that says what became of its copy to the
 * person's Downloads folder.
 *
 * Drawing this is not what makes the copy: the copy is asked for once per take and
 * its outcome kept outside every view (see `downloadsCopy`), so the panel being
 * drawn again, hidden or pointed at another project says the same thing instead of
 * sending a second file. Nothing is said while the copy is under way — there is
 * nothing true to say yet — and nothing at all when the person has turned the copy
 * off, or when the take is one that was recovered after a crash, which keeps its
 * own Download button.
 */
import { useCallback, useEffect, useMemo, useSyncExternalStore } from 'react';
import type { LocalTake } from '../../localTakes';
import {
  COPY_FAILED,
  COPY_SENT,
  copyAfterEachTake,
  copyOutcome,
  copyTake,
  subscribeCopies,
  type CopyDeps,
  type CopyOutcome,
} from './downloadsCopy';
import type { RecorderState } from './useRecorder';

export function CopyNotice({
  recorder,
  take,
  scriptTitle,
}: {
  readonly recorder: RecorderState;
  readonly take: LocalTake;
  /** The title of the script the take was read from, as the file name uses it. */
  readonly scriptTitle: string;
}) {
  const { takes, files } = recorder.services;
  const deps = useMemo<CopyDeps>(() => ({ takes, files }), [takes, files]);
  const outcome = useSyncExternalStore(
    useCallback((listener: () => void) => subscribeCopies(deps, listener), [deps]),
    useCallback((): CopyOutcome | null => copyOutcome(deps, take.id), [deps, take.id]),
  );

  useEffect(() => {
    if (copyAfterEachTake()) copyTake(deps, take, scriptTitle);
  }, [deps, take, scriptTitle]);

  if (outcome === 'sent') {
    return (
      <p className="text-xs leading-relaxed text-muted-foreground" data-testid="astrid-recorder-copy">
        {COPY_SENT}
      </p>
    );
  }
  if (outcome === 'failed') {
    return (
      <p className="text-xs leading-relaxed text-foreground" role="alert" data-testid="astrid-recorder-copy">
        {COPY_FAILED}
      </p>
    );
  }
  return null;
}
