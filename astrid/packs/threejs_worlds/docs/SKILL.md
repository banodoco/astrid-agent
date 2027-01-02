---
name: threejs-worlds
description: Author, preview and edit explorable Three.js worlds (live scenes), their shots and camera moves, including the Lantern Valley sample.
---

Editing a timeline? Load the `timeline` skill. Rendering a film? Load the `rendering` skill.

# Three.js Worlds

A world is one self-contained Three.js live-scene package (a `haus.astrid.liveScene`
clip): a single HTML entry that implements `window.astridScene`. Its living state is
evaluated from time alone, and it can be viewed from anywhere inside its bounds. The
authored shots are camera moves placed inside that world.

This pack owns world authoring, the Three.js Live Editor (which also contributes the
World Explorer panel) and the bundled [Lantern Valley](references/worlds-authoring.md)
sample world. The renderer backends and the FFmpeg assembly remain in the `rendering`
pack; the host resolves the world renderer by declared capability, never by a package
name, filename or UI label.

## Worlds

Build and inspect live scenes with the [world authoring guide](references/worlds-authoring.md).
It covers the scene interface, shots and views, the Three.js Live Editor, the
Lantern Valley sample and importing a world into a timeline.

A world's HTML, data, immutable objects and revisions belong to project storage.
Editing a world does not rebuild the editor. Never edit a checkout database, generated
catalog, private store or mutable dev URL.
