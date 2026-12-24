# Plan 151 `OH3-2` — flexible handles, the `clip` socket and the reference occurrence registry

**Repository** `banodoco/astrid-agent` · **branch** `task/151/OH3-2-occurrence-registry` ·
**base** `0433af4a6` (`release/19/plan-151`)

**Pull request** https://github.com/banodoco/astrid-agent/pull/1031
(`banodoco/astrid-agent`, base `release/19/plan-151`)

**Scope** Provider contract and pack fixtures: admit any host handle valid at its stage, return
several declared slots all-or-nothing, add `CLIP`/`VAE`/`VIDEO` as read-only sources, build the
occurrence registry with typed projections, and own the `hold` rule. CPU-only contract fixtures,
**zero core wire-format edits**, zero writes to `release/18/*`, no GPU, no browser, no ComfyUI,
nothing installed, nothing rendered.

## Red, then green

On the base revision the contract module does not exist, so the proof cannot even be collected.

| Run | Base `0433af4a6` | This branch |
| --- | --- | --- |
| `tests/core/pack/test_reference_occurrence_registry.py` | collection error: `No module named 'astrid.packs.h3_av.shared.references'` (`pytest-red.txt`) | **35 passed** (`pytest-green.txt`) |
| `red-green-scenarios.py` (the card's cases as one list) | **0/22** — module absent, 9 public symbols absent (`scenarios-red.txt`) | **22/22** (`scenarios-green.txt`) |

The one rule this card replaces is visible rather than asserted. The wire format still refuses an
asset bound to a non-`model` lowering — `fixture.pack.fixture.asset_in: asset input requires a
declared model socket parameter` — on **both** revisions (`legacy-rule.txt`), because `OH3-2` makes
zero wire-format edits; the new contract admits `E13`'s case beside it.

## What changed

| Path | Kind |
| --- | --- |
| `astrid/packs/h3_av/shared/references.py` | **new** — the host-neutral reference contract: sources, lowering slots, the occurrence registry with typed projections, and the `hold` rule |
| `tests/core/pack/test_reference_occurrence_registry.py` | **new** — the card's proof, 35 cases |
| `evidence/oh3-2-occurrence-registry/` | **new** — this bundle |

The module imports neither Astrid nor provider code; it is pure and importable with no wire-format
edit, so the fixtures import the contract instead of re-implementing it. It follows the sibling
`shared/contributions.py` (`OH3-1`) — same package, same shape — and owns four things, and nothing
else:

* **Source admission.** `admit_source(kind, stage)` admits any host handle valid **at that stage**
  and refuses one read earlier, naming the handle and the stage it becomes valid at.
  `CLIP`, `VAE` and `VIDEO` are `READ_ONLY_SOURCES`: a lowering may read them and may never declare
  one as an output.
* **Lowering slots, all-or-nothing.** `Lowering` declares its output slots; `lower()` returns
  exactly those. A missing declared slot refuses the whole lowering; a produced value that was not
  declared is refused as an arbitrary latent output. An asset is admitted on **any** lowering kind —
  the wire format's `model`-only rule is not part of this contract.
* **The occurrence registry with typed projections.** Identity is `asset~occurrence-label` and
  never an index, so it survives reorder, removal and retry. Each projection declares its mechanism,
  coordinate system, placement, ordering, token cost and collision domain, and the host resolves
  them by mechanism order (tokenizer edits before encode) then declared order — never by declaration
  order. The layout packs **once and freezes**; a declaration or claim after that refuses rather
  than rebuilding.
* **The `hold` rule.** `MaskClaim` is `{domain, hold}`; `region()` builds the dense `$region`; and
  `combine_holds()` combines claims by **elementwise `min`** per domain, so a hard zero stays zero,
  a partly covered tick rounds toward protection, no claim can un-hold another's region, and video
  and audio are held separately.

## What the tests prove

`pytest-green.txt`: **35 passed**. One case per card requirement:

* **`E08` three projections, one identity** — RefMod (conditioning), Timed References (tokenizer)
  and pinned Motion Context (host continuation) declared on **one** occurrence resolve to three
  projections carrying one identity, with the tokenizer edit ordered first (before encode). A
  projection that claims another mechanism's coordinate system is refused.
* **`E09` same asset declared twice** — two occurrence labels on one asset are **two identities**
  and two packed references; nothing collapses by asset.
* **`E10` duplicate assets, removal and retry** — a duplicate declaration is a retained **take**,
  not a truncation; removing one identity leaves the others and their takes intact; a retry after
  removal restores the same identity and appends a take, and the full history is still there.
* **`E11` equal timestamps in unrelated domains** — two references at `3.2 s` in `video` and
  `audio` are two identities and **two** temporal groups, because the group key carries the
  collision domain; equal timestamps in one domain do group.
* **`E12` multi-output lowering, all-or-nothing** — a three-slot lowering is admitted and returns
  its slots in declared order; a missing declared slot refuses the whole lowering; an undeclared
  output is refused as an arbitrary latent output; a lowering with no slot is refused.
* **`E13` an asset on a non-`model` lowering** — admitted for every non-`model` kind, while an
  unknown lowering kind is still refused, so the check is real rather than vacuous.
* **Read-only sources** — `CLIP`/`VAE`/`VIDEO` are admitted as read-only sources, a read-only
  source cannot be a declared output, a handle read before its stage is refused, and an unknown
  handle kind is refused.
* **The `hold`/`min` rule** — elementwise `min`; a hard zero stays zero; a permissive claim cannot
  lift a hold and order does not matter; a partly covered tick rounds toward protection; video and
  audio are held separately; a wrong-length claim, a hold outside `[0, 1]`, an unknown hold domain
  and a region outside its ticks are all refused.
* **Pack once and freeze** — declaration order does not change the packed layout (equal digests);
  token cost is declared per projection and summed per mechanism; declaring or claiming after the
  pack is refused.

## Evidence classes — what is proved here and what is not

* **Disposable-fixture contract proofs (this card).** `E08`–`E13`, the read-only sources, the
  `hold`/`min` combination rule and the pack-once/freeze behaviour are proved against the pure
  module on CPU fixtures. They prove the contract's shape and composition, not that any H3
  mechanism runs.
* **Installed projections remain gated on `151-RS1`.** Nothing here proves RefMod, Timed References
  or Motion Context really reach their readers, and nothing here renders or samples. The plan's
  evidence bar puts the installed `E08`–`E11` projections and the `E21`–`E22` weight proofs on the
  installed path, after `151-RS1` freezes the admission surface and the Tier 1 vocabulary. The
  weight algebra is explicitly **not** part of this card (it is `OH3-2`'s installed half, post-RS1).
* **Not written here.** The attention broker is `OH3-3` (post-RS1); no broker, no RAMP migration and
  no installed provider wiring is touched.

## Commands

See `commands.txt`. The scratch worktree `/tmp/oh32-red` is removed after the red run; `PYTHONPATH`
wins over the env's editable install, so each run exercises its own checkout.

## Remaining gaps

* The `E13` legacy row passes on **both** revisions: this card adds the admitting contract without
  editing the wire format, so the wire format's `model`-only rule is unchanged here. Retiring it in
  favour of the new contract is the installed half, gated on `151-RS1`.
* Timed edits are ordered before encode by mechanism rank and the layout freezes after packing, but
  the encode/pack boundary itself is a host call this card does not install.
* No existing assertion was loosened, skipped, xfailed or deleted.
