// The Three.js Worlds pack owns the live scene surface. The delivery renderer
// resolves it through this single module so that a checkout with
// astrid/packs/threejs_worlds/ removed still builds and renders: webpack-alias.mjs
// rewrites the pack imports below to an empty module when the pack is absent, so
// the exported surface degrades to one that renders nothing.
// @ts-ignore resolved from the checkout beside the Remotion project; an absent pack degrades.
import * as worldSurface from '../../astrid/packs/threejs_worlds/ui/threejs-live-editor/SceneSurface';
// @ts-ignore resolved from the checkout beside the Remotion project; an absent pack degrades.
import type {SceneStatus as PackSceneStatus} from '../../astrid/packs/threejs_worlds/ui/threejs-live-editor/runtime';

export type SceneStatus = PackSceneStatus;

/** No-op surface for a checkout without the Three.js Worlds pack: renders nothing. */
const unavailableWorldSurface = (): null => null;

export const SceneSurface = worldSurface.SceneSurface ?? unavailableWorldSurface;
