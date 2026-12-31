import {useEffect} from 'react';
// The Three.js Worlds pack owns the live scene surface. The delivery renderer
// resolves it through this single module so that a checkout with
// astrid/packs/threejs_worlds/ removed still builds: webpack-alias.mjs rewrites
// the pack imports below to an empty module when the pack is absent, and the
// exported surface then reports that absence as an error at once. A surface that
// stayed silent would leave LiveSceneClip's frame gate waiting out its timeout.
// @ts-ignore resolved from the checkout beside the Remotion project; an absent pack degrades.
import * as worldSurface from '../../astrid/packs/threejs_worlds/ui/threejs-live-editor/SceneSurface';
// @ts-ignore resolved from the checkout beside the Remotion project; an absent pack degrades.
import type {SceneStatus as PackSceneStatus} from '../../astrid/packs/threejs_worlds/ui/threejs-live-editor/runtime';

export type SceneStatus = PackSceneStatus;

export const WORLD_PACK_MISSING =
  'The Three.js Worlds pack (threejs_worlds) is not installed or is disabled. Restore it and render again; the saved world is untouched.';

const revisionOf = (source: unknown): string => {
  const revision = (source as {package?: {revision?: unknown}} | null)?.package?.revision;
  return typeof revision === 'string' ? revision : '';
};

/** Surface for a checkout without the Three.js Worlds pack: draws nothing and reports the error. */
const UnavailableWorldSurface = ({source, onStatus}: {
  source: unknown; onStatus?: (status: SceneStatus) => void; [prop: string]: unknown;
}): null => {
  useEffect(() => {
    onStatus?.({phase: 'error', revision: revisionOf(source), error: WORLD_PACK_MISSING});
  }, [source, onStatus]);
  return null;
};

export const SceneSurface = worldSurface.SceneSurface ?? UnavailableWorldSurface;
