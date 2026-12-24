# Plan 149 MOD-2 — where pack-owned `operator` / `target` extension points live today

Checkout: `/tmp/astrid-agent` @ `release/19/plan-149`, HEAD `6ad208bee`. Read-only; no code edited. Revised 24 Dec 2026: the §4 code-digest `[GAP]` is cleared against `release/19/plan-149@d68b50fe67` (`149/RS1.10`, #1027).

## Verdict

**needs new `generation.mapping`: no** — extension points are discovered by directory scan and `_check_protocol` dispatches generically; its only id-specific branch is `generation.machine` (`astrid/core/extensions/registry.py:535-539`), which a pack-owned `operator`/`target` point never hits. The plan never uses the term `generation.mapping`; the card says “no new `generation.machine`-style branch” (tasks.md MOD-2 row; `plans/149-.../plan.md:57`). Code-digest custody (item 4), previously a `[GAP]`, was **closed by `149/RS1.10`** at `d68b50fe67` (#1027); the only residual note is the ownership-tuple condition in §4.

## 1. Discovery — `sidecar.py` (directory scan; no entry points, no manifest list)

- `iter_extension_manifests(pack_root)` walks fixed folders only — `astrid/core/extensions/sidecar.py:74-85`.
- `_extension_manifests()` maps `<pack>/extensions/points/*.yaml` -> kind `point`, and every other `<pack>/extensions/<point>/*.yaml` -> kind `contribution` (folder name = point id); no recursion below those levels — sidecar.py:60-72.
- `iter_sdk_manifests(sdk_root)` repeats the same walk over the SDK folder (`astrid/sdk/timeline/extensions`, owner `timeline`) — sidecar.py:87-92; `SDK_OWNER`/`_DEFAULT_SDK_ROOT` — `astrid/pack_validation.py:336-338`.
- `_inside()` skips any symlink that resolves outside the pack root — sidecar.py:33-39. Legacy `visualize_layers/*.py` are found but dropped by the registry — registry.py:246-252.
- Consequence: a new point is a new directory + YAML file; there is no code-side point list to edit.

## 2. `_check_protocol` — `astrid/core/extensions/registry.py:527-575`

Quoted (registry.py:527-539):

```python
    def _check_protocol(
        self, point: ExtensionPoint, obj: Any, *, contribution: Contribution | None = None
    ) -> Any:
        assert point.protocol is not None
        proto = self._protocols.get(point.id)
        if proto is None:
            proto = _import_ref(point.protocol)
            self._protocols[point.id] = proto
        if point.id == "generation.machine":
            # Only the point is shared. Adapt each admitted entry separately,
            # even if two manifests target the same Python object.
            try:
                return proto._adapt(obj, contribution)
```

- The generic path (registry.py:546-575) enforces exactly the public callables the *protocol itself* declares: `_protocol_members()` (registry.py:162-186) lists every non-underscore callable defined on the protocol class/object, and each must exist, be callable, and satisfy `sig.bind(**{n: None for n in names})` — registry.py:548-566. Names in `proto.__optional__` may be absent — registry.py:547-550.
- So the enforced attribute set is **whatever the point's own protocol file declares**, not a core-fixed set.
- `generation.mapping` is **not** part of any protocol: no occurrence anywhere in the repo (`grep -r 'generation\.mapping'` -> 0 hits). The only special case is the literal `point.id == "generation.machine"`. Data-only points (`protocol: data`) skip the check entirely, since `point.protocol is None` — registry.py:513-514, `model.py:382-385`.

## 3. `pack/` — how `operator`/`target` are declared and validated today

- Manifest keys that exist: top-level `pack.extensions` sections = {generation, elements, timeline, rendering, editor, schemas, artifact_types, astrid} — `astrid/core/pack/permissions.py:126-146`; `extensions.generation` sub-keys = {backends, features, modes, verbs} — permissions.py:285-289. Canonical v3 `extensions` is an unconstrained object in schema (`astrid/core/pack/schemas/v3/pack.json:94-96`) but is validated through `_optional_pack_extensions` — `astrid/core/pack/validate.py:589-593`. `pack/registry.py:282-465` reads only rendering/editor/elements/timeline/artifact_types.
- No `operator`/`target` key exists in either surface -> `[GAP]`: a pack **cannot** declare them in `pack.yaml` today.
- The only manifest-declared pack *code* extension today is `extensions.generation.verbs` (`name`/`module`/`handler`) — `astrid/core/generation/verbs.py:56-110`.
- The extension-point route already admits both: point manifests take `protocol: <file>:<Class>` or `protocol: data` — `astrid/core/extensions/model.py:382-385`; contribution envelopes are validated by `astrid/core/extensions/schema/contribution.json` (api, name, summary, example, entry, version, status, deprecated, budget, effects, compatibility), and point-specific fields against the point's own JSON Schema — model.py:585-596. `entry` is required unless `effects: none` — model.py:530-537; data-only points reject `entry` — model.py:580-584.
- Therefore a pure `operator` (protocol-checked, `entry` present) and a namespaced `target` (data-only `protocol: data` carrying its sampling/lowering schema) are expressible as a point + contribution **using files only**.

## 4. What must change to admit them

- Discovery/parse/registry: **nothing**. Points are generic.
- Ownership rule: a contribution may target a point owned by its own pack, by the SDK owner `timeline`, or by a core point — `astrid/pack_validation.py:553-566`; the core exemption tuple is hardcoded to `("generation", "vibecomfy")` — pack_validation.py:533-537 (docstring 518-522); `core_points` is built from core packs with `extensions/points/` — `astrid/core/pack/transaction.py:762-768`. Declaring the host-neutral `operator`/`target` points under the built-in `generation` pack (or the SDK) needs **zero code edits**; a new core owner id would require editing that tuple `[GAP]`. Otherwise a contributing pack needs `dependencies.packs`.
- Reserved owners: a pack literally named `timeline`/`astrid` cannot declare points — pack_validation.py:336-337, 408-419.
- **Code digest — closed by `149/RS1.10` (24 Dec 2026, astrid-agent `release/19/plan-149` @ `d68b50fe67`, #1027).** A contribution's manifest `digest = sha256(manifest bytes)[:12]` — model.py:603-604 — covers only its manifest, so the operator digest now also covers the contribution's **code** and enters the projection key through the existing pack-digest custody (`pack_digest` + `_require_digest_covered_path`) — registry.py:456-500, `astrid/core/pack/imports.py:17-24`; `model.contribution_code_digest`, `registry.ExtensionRegistry.code_digest`, `OperatorDeclaration.digest` and `ProjectionKey` (T27/T28). No new extension-point branch was needed.
- Plan/table discrepancy: plan.md:54 calls the modulation operator “a pure action”, while the MOD-2 card calls it an extension point — two different surfaces; RS1 should pin one.
