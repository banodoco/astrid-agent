import {useCallback, useEffect, useMemo} from 'react';
import {cancelRender, continueRender, delayRender} from 'remotion';
// The Three.js Worlds pack owns the live scene surface. The renderer bundles it
// from the checkout the delivery renderer already runs in (ASTRID_REMOTION_PROJECT_DIR
// is <checkout>/remotion), never through the rendering pack alias.
import {SceneSurface} from '../../astrid/packs/threejs_worlds/ui/threejs-live-editor/SceneSurface';
import type {SceneStatus} from '../../astrid/packs/threejs_worlds/ui/threejs-live-editor/runtime';

/** Uses the existing Remotion frame gate and capture; no second export clock. */
export function LiveSceneClip({source, sourceTime, width, height, alpha = false}: {
  source: unknown; sourceTime: number; width: number; height: number;
  /** Layer-stack top segment: leave the surface transparent for the alpha base. */
  alpha?: boolean;
}) {
  const gate = useMemo(() => delayRender(`Live scene ${sourceTime}s`, {timeoutInMilliseconds: 35000}), [source, sourceTime, width, height]);
  useEffect(() => () => continueRender(gate), [gate]);
  const onStatus = useCallback((status: SceneStatus) => {
    if (status.phase === 'ready' && status.sourceTime === sourceTime) continueRender(gate);
    if (status.phase === 'error') cancelRender(new Error(status.error));
  }, [gate, sourceTime]);
  return <SceneSurface source={source} sourceTime={sourceTime} width={width} height={height} showStatus={false} onStatus={onStatus} background={alpha ? 'transparent' : undefined} />;
}
