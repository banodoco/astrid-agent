# Portable Alpha fixture

## Card

Use `portable_alpha.make_card` before H3 when a plain swatch image is enough
for a CPU contract check. The action writes one deterministic PNG in its
assigned output directory. Bind that PNG as a normal reference item. H3 keeps
its ordinary prompt, conditioning, model and sampler behavior.

This fixture is useful for checking admission and provenance. It gives up
creative variation and makes no live render or exact output claim. It has no
H3 lowering, patches, hidden hooks or generation nodes.
