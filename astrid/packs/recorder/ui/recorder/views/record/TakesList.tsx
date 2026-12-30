/**
 * The takes on this device, newest first: the ones of the open script, then the
 * ones of other scripts, including a script that has since been deleted, which
 * stay reachable here.
 *
 * Each row says when it was recorded, camera or voice, how long it is, which
 * cards or pickups it covers and whether it is complete or partial and why.
 * Play, Download and Delete are the only things done to a take here; Delete asks
 * first and says it cannot be undone. A take that another tab is still recording
 * is shown and left alone.
 *
 * Takes stay on this device until they are added to Astrid, and that is all this
 * list promises: there is no button for adding here.
 */
import { useEffect, useState } from 'react';
import type { LocalTake, TakeScope } from '../../localTakes';
import type { Script } from '../../script';
import type { RecorderServices } from '../../services';
import { TakePlayer, playable } from './TakePlayer';
import { coverage, fileName, length, when } from './run';

const BUTTON =
  'rounded-sm border border-border px-2 py-1 text-xs text-foreground hover:bg-accent focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring';
const DANGER =
  'rounded-sm bg-destructive px-2 py-1 text-xs font-medium text-destructive-foreground hover:opacity-90 focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring';

export interface TakesListProps {
  readonly services: RecorderServices;
  readonly scope: TakeScope;
  /** The open script's document, or `null` when none is open. */
  readonly scriptId: string | null;
  readonly script: Script | null;
  /** Every script's name, so takes of the others are labelled; a script missing from it is gone. */
  readonly titles: ReadonlyMap<string, string>;
  /** Changes whenever the takes may have: a take finished, one was recovered. */
  readonly refresh: string;
}

export function TakesList({ services, scope, scriptId, script, titles, refresh }: TakesListProps) {
  const { takes, files } = services;
  const [list, setList] = useState<readonly LocalTake[] | null>(null);
  const [problem, setProblem] = useState<string | null>(null);
  const [playing, setPlaying] = useState<string | null>(null);
  const [asking, setAsking] = useState<string | null>(null);
  const [version, setVersion] = useState(0);
  const { personId, workspaceId, projectId } = scope;

  useEffect(() => {
    let live = true;
    takes.list({ personId, workspaceId, projectId }).then(
      (found) => {
        if (!live) return;
        setList([...found].sort((left, right) => right.started_at.localeCompare(left.started_at)));
        setProblem(null);
      },
      (error: unknown) => {
        if (live) setProblem(`The takes on this device could not be read: ${error instanceof Error ? error.message : String(error)}`);
      },
    );
    return () => {
      live = false;
    };
  }, [takes, personId, workspaceId, projectId, refresh, version]);

  async function download(take: LocalTake): Promise<void> {
    try {
      const blob = await playable(takes, take);
      const title = titles.get(take.scriptId) ?? 'take';
      files.download(blob, fileName(take, title, blob.type || take.mime));
    } catch (error) {
      setProblem(`That take could not be downloaded: ${error instanceof Error ? error.message : String(error)}`);
    }
  }

  async function remove(take: LocalTake): Promise<void> {
    try {
      await takes.remove(take.id);
      setAsking(null);
      if (playing === take.id) setPlaying(null);
      setVersion((count) => count + 1);
    } catch (error) {
      setProblem(`That take could not be deleted: ${error instanceof Error ? error.message : String(error)}`);
    }
  }

  const mine = (list ?? []).filter((take) => take.scriptId === scriptId);
  const others = (list ?? []).filter((take) => take.scriptId !== scriptId);
  const groups = [...new Set(others.map((take) => take.scriptId))];

  const row = (take: LocalTake, from: Script | null) => (
    <li key={take.id} data-take={take.id} className="rounded-md border border-border bg-card p-2">
      <p className="text-sm">
        {when(take.started_at)} · {take.capture === 'camera' ? 'Camera' : 'Voice only'} · {length(take.duration_seconds)}
      </p>
      <p className="mt-0.5 text-xs text-muted-foreground">
        {coverage(take, from)} · {take.state === 'complete' ? 'Complete' : take.state === 'partial' ? 'Partial' : 'Still recording in another tab'}
      </p>
      {take.state === 'partial' && take.partial_reason !== null ? (
        <p className="mt-1 text-xs leading-relaxed text-muted-foreground">{take.partial_reason}</p>
      ) : null}
      {take.state !== 'recording' && take.cards_note !== null ? (
        <p className="mt-1 text-xs leading-relaxed text-muted-foreground">{take.cards_note}</p>
      ) : null}
      {take.state === 'recording' ? null : (
        <div className="mt-2 flex flex-wrap items-center gap-1">
          <button
            type="button"
            className={BUTTON}
            aria-expanded={playing === take.id}
            onClick={() => setPlaying(playing === take.id ? null : take.id)}
          >
            {playing === take.id ? 'Close player' : 'Play'}
          </button>
          <button type="button" className={BUTTON} onClick={() => void download(take)}>
            Download
          </button>
          <button type="button" className={BUTTON} onClick={() => setAsking(asking === take.id ? null : take.id)}>
            Delete
          </button>
        </div>
      )}
      {asking === take.id ? (
        <div className="mt-2 rounded-md border border-destructive/60 p-2" role="alertdialog" aria-label="Delete this take">
          <p className="text-xs leading-relaxed">Delete this take? It is only on this device, so it cannot be undone.</p>
          <div className="mt-2 flex items-center gap-1">
            <button type="button" className={DANGER} onClick={() => void remove(take)}>
              Delete take
            </button>
            <button type="button" className={BUTTON} onClick={() => setAsking(null)}>
              Keep it
            </button>
          </div>
        </div>
      ) : null}
      {playing === take.id ? <TakePlayer take={take} takes={takes} files={files} script={from} /> : null}
    </li>
  );

  return (
    <section className="flex flex-col gap-2 px-3 pb-4" aria-label="Takes" data-testid="astrid-recorder-takes">
      <div>
        <p className="text-sm font-medium">Takes</p>
        <p className="text-xs text-muted-foreground">Takes stay on this device until you add them to Astrid.</p>
      </div>
      {problem === null ? null : (
        <p className="text-xs leading-relaxed text-foreground" role="alert">
          {problem}
        </p>
      )}
      {list === null ? null : mine.length === 0 ? (
        <p className="text-xs text-muted-foreground">No takes of this script on this device yet.</p>
      ) : (
        <ul className="flex flex-col gap-2">{mine.map((take) => row(take, script))}</ul>
      )}
      {groups.length === 0 ? null : (
        <details open={mine.length === 0} className="text-xs">
          <summary className="cursor-pointer rounded-sm py-1 text-muted-foreground focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring">
            {`Takes of other scripts (${others.length})`}
          </summary>
          <div className="mt-1 flex flex-col gap-3">
            {groups.map((id) => (
              <div key={id} className="flex flex-col gap-2">
                <p className="text-xs font-medium">{titles.get(id) ?? 'A script that is no longer in this project'}</p>
                <ul className="flex flex-col gap-2">
                  {others.filter((take) => take.scriptId === id).map((take) => row(take, null))}
                </ul>
              </div>
            ))}
          </div>
        </details>
      )}
    </section>
  );
}
