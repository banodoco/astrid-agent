---
name: rendering
description: Render timelines, inspect render output, author worlds and effects, and add generated visual elements.
---

Editing a timeline? Load the `timeline` skill.

# Rendering

Use `rendering.render` for a published timeline render, only when asked. Inspect renders with the [rendering guide](references/render-inspect-transfer.md), which covers playback and transfer.

An installed host started directly with `--register` refuses startup if its personal collection adds a Remotion-capable pack outside the supplied `--pack-root` roots (`installed Remotion workers require product-owned pack roots`); remove that pack from the collection or start the host through Runtime with its approved pack roots.

## Worlds

Explorable Three.js worlds (live scenes) are owned by the `threejs_worlds` pack, which carries the world authoring guide, the Three.js Live Editor and the bundled Lantern Valley sample. Load that pack's skill for world work. This pack still provides the renderer backends that draw a world into a film.

## Effects and generated elements

Use the [generated elements guide](references/generated-elements-authoring.md) to author effects and reusable visual elements. Effects live in one project pack (init, validate, admit); then stage placements and related edits in one `Timeline.commit` with `Clip.set_element(element)` on existing clips, or `Timeline.add_element(element, ...)` to insert a new clip directly. Keep `timelines place-element` for a single-target placement. Never edit built-in or other packs' elements; fork them under a new id. No core or vendored code change is ever needed for an effect. Use the `threejs_worlds` pack for live scene work.
