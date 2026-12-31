/**
 * The engine and the flow, as the panel reads them: both are outside any view, so
 * this only subscribes, tells the engine who the person and project are, and says
 * whether recording is under way.
 */
import { useEffect, useSyncExternalStore } from 'react';
import type { PanelScope } from '@astrid/editor-sdk';
import type { EngineSnapshot } from '../../engine';
import type { RecorderServices } from '../../services';
import type { FlowState } from './flow';

export interface RecorderState {
  readonly services: RecorderServices;
  readonly engine: EngineSnapshot;
  readonly flow: FlowState;
  /**
   * True from the click on Record until the take is stopped and saved: the script
   * is being stored, the count is running, or the devices are recording. The other
   * views are closed, and nothing is edited, for as long as this holds.
   */
  readonly busy: boolean;
  /**
   * `busy`, or a take that has stopped and is still on screen waiting for Done. The Record
   * view is shown for as long as this holds, whatever view the panel last had.
   */
  readonly holding: boolean;
}

export function useRecorder(
  services: RecorderServices,
  scope: PanelScope | undefined,
  visible: boolean,
): RecorderState {
  const { engine, flow } = services;
  const snapshot = useSyncExternalStore(engine.subscribe, engine.getSnapshot);
  const state = useSyncExternalStore(flow.subscribe, flow.getSnapshot);

  const person = scope?.person;
  const workspace = scope?.workspace;
  const project = scope?.project;
  useEffect(() => {
    void engine.setScope(
      person === undefined || workspace === undefined || project === undefined
        ? undefined
        : { person, workspace, project },
    );
  }, [engine, person, workspace, project]);

  const live =
    snapshot.phase === 'starting' ||
    snapshot.phase === 'recording' ||
    snapshot.phase === 'stopping' ||
    (snapshot.phase === 'asking' && state.run !== null);
  const busy = state.saving || state.count !== null || live;

  // A panel that is hidden turns the camera off and calls off a count that has not
  // finished. A take that is under way is not touched: hiding the panel never stops it.
  useEffect(() => {
    if (visible) return;
    flow.cancel();
    if ((snapshot.phase === 'asking' || snapshot.phase === 'preview') && state.run === null) void engine.stop();
  }, [visible, flow, engine, snapshot.phase, state.run]);

  const holding = busy || (state.run !== null && snapshot.phase === 'finished');

  return { services, engine: snapshot, flow: state, busy, holding };
}
