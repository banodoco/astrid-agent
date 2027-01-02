import {useCallback, useEffect, useMemo} from 'react';
import {cancelRender, continueRender, delayRender} from 'remotion';
// The Three.js Worlds pack owns the live scene surface. This module resolves it
// through selected-world-surface, which degrades to a surface that reports an
// error at once when the pack is absent: the bundle still builds, and this gate
// fails the render immediately instead of waiting out its 35-second timeout.
import {SceneSurface, type SceneStatus} from './selected-world-surface';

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
