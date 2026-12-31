/**
 * The takes of one script that the project holds in Astrid, read from its `recorder.take` documents.
 * Read again whenever a take was added or removed, and when asked to.
 */
import { useEffect, useState } from 'react';
import type { AstridHost, TakeAdder } from '../../addToAstrid';
import type { TakeRecord } from '../../takes';

export interface AstridTakesState {
  /** `null` until the first read, and when there is nothing to read from. */
  readonly records: readonly TakeRecord[] | null;
  /** Takes of this script that Astrid holds but this pack cannot read. */
  readonly unreadable: number;
  readonly problem: string | null;
}

const NOTHING: AstridTakesState = { records: null, unreadable: 0, problem: null };

export function useAstridTakes(
  adder: TakeAdder,
  host: AstridHost,
  projectId: string,
  scriptId: string | null,
  changes: number,
  refresh: string,
): AstridTakesState {
  const [state, setState] = useState<AstridTakesState>(NOTHING);

  useEffect(() => {
    const documents = host.documents();
    if (documents === undefined || scriptId === null) {
      setState(NOTHING);
      return undefined;
    }
    let live = true;
    adder.listInAstrid(documents, scriptId).then(
      (found) => {
        if (live) setState({ records: found.records, unreadable: found.unreadable, problem: null });
      },
      (error: unknown) => {
        if (live) {
          setState({
            records: null,
            unreadable: 0,
            problem: `The takes in Astrid could not be read: ${error instanceof Error ? error.message : String(error)}`,
          });
        }
      },
    );
    return () => {
      live = false;
    };
  }, [adder, host, projectId, scriptId, changes, refresh]);

  return state;
}
