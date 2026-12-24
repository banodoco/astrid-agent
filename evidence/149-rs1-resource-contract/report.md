# Plan 149 — pre-RS1 evidence bar: the T-case coverage table (RS1.2)

Proof receipt for the `149-RS1` evidence bar's **CPU/contract half**. It homes the
four host-neutral resource-contract probes and the `T31–T34` cases in
`tests/core/pack/test_resource_contract.py` (Plan 149 test inventory: *"The four
resource-contract probes join MOD-2 and RS1 and are carried by a new
`tests/core/pack/test_resource_contract.py`."*), and it replaces the earlier
"Unverified: None" note with the **T-case → pytest node id** table the bar asks
for. RS1.2's problem statement was that the report *claimed* `T01–T18`, `T22` and
`T23` were "carried by the signal, MOD-3 and MOD-4 tests" without naming the
nodes; every row below now names a node that passes here.

## Provenance

| | |
| --- | --- |
| Repository | `banodoco/astrid-agent` |
| Branch | `task/149/RS1.2-tcase-table` |
| Base commit | `d68b50fe67e3f5e1dbee52d68539c7086741f6cd` (head of `release/19/plan-149`) |
| Runtime pin | `759fa41ed83e8004abd610966379a6e942902c29` (`runtime.lock.json`) |
| Interpreter | CPython 3.12 (host venv; `pytest 9.0.2`) |
| Dependencies | Python standard library only |
| Host | CPU only — no GPU, no live rendering, no network, no browser |
| Core edits | **zero** product/schema/`astrid/...` edits — test files and this report only |

## Command

```
python3 -m pytest -q \
  tests/core/pack/test_signal_contract.py \
  tests/core/pack/test_resource_contract.py \
  tests/packs/rhythm/test_signal_sources.py \
  tests/packs/rendering/test_audio_reactive_colour.py \
  -m "not ffmpeg"
```

## Result — 160 passed, 1 deselected

```
160 passed, 1 deselected in 8.12s
```

The single deselection is `test_real_ffmpeg_render_has_exact_marker_frames_and_audio`,
which is `@pytest.mark.ffmpeg` (a live FFmpeg render) and is out of a CPU-only run;
CI's `unit-shard-ubuntu-latest` job runs it. No test is skipped or xfailed, and the
only warning is the harness's own (`PytestConfigWarning: Unknown config option:
timeout` — `pytest-timeout` is not installed on this host; CI installs it).

## T-case coverage table — every pre-freeze case (`149-RS1` evidence bar)

The bar's pre-freeze class is **T01–T05, T08–T14, T18, T22, T23 and the
resource-contract probes T31–T34**, plus **T15–T17 at schema level** and **T06/T07
by explicit refusal** (`tasks.md` §"149-RS1 evidence bar"; `plan.md` §"RS1"). Each
row names **one** passing pytest node id, or an explicit reasoned exclusion.

| T-case | Case (abbreviated) | Passing node id | Class |
| --- | --- | --- | --- |
| T01 | same WAV placed twice; the second occurrence is selected, never asset-only | `tests/core/pack/test_resource_contract.py::test_t01_two_occurrences_of_one_asset_are_two_distinct_projections` | added (RS1.2) |
| T02 | two independent rows over one provider/asset — separate identities | `tests/core/pack/test_resource_contract.py::test_t02_two_rows_over_one_target_keep_two_authored_identities` | added (RS1.2) |
| T03 | two assets through repeated lowering — no materialization collision | `tests/core/pack/test_resource_contract.py::test_t03_two_assets_keep_two_materializations` | added (RS1.2) |
| T04 | 48 kHz kicks 3000/8000/17000 → colour frames 3/8/17; 17000 → H3 frame 8 (`floor`), group lineage | `tests/packs/rendering/test_audio_reactive_colour.py::test_v1_fixture_decodes_colour_to_the_frames_the_ffmpeg_fixture_asserts` | existing |
| T05 | 44.1 kHz at `24000/1001` fps, boundary-adjacent events, no rounding | `tests/packs/rendering/test_audio_reactive_colour.py::test_t05_44100_at_24000_1001_places_boundary_events_without_rounding` | existing |
| T06 | compressed audio with a decoded start offset → explicit unsupported status | `tests/packs/rendering/test_audio_reactive_colour.py::test_an_authority_outside_the_admitted_set_is_refused_by_name` | existing (refusal) |
| T07 | VFR source with irregular presentation timestamps → refusal | `tests/packs/rendering/test_audio_reactive_colour.py::test_named_time_authorities_are_refused_by_name_with_one_remedy[vfr_video_frames-vfr_time_authority]` | existing (refusal) |
| T08 | slip without a duration change → reproject the moved region | `tests/packs/rhythm/test_signal_sources.py::test_t08_a_slipped_source_region_reprojects_without_a_duration_change` | added (RS1.2) |
| T09 | speed change (and trim) → transformed mapping, coverage-aware reuse | `tests/packs/rendering/test_audio_reactive_colour.py::test_speed_scales_the_placement_the_way_steerable_motion_does` | existing |
| T10 | HP-4 `[0,1,1,2]` — repeated scalar with no duplicated event | `tests/packs/rendering/test_audio_reactive_colour.py::test_shared_frame_map_vectors_agree_on_one_rule_and_one_code[declared-hold-hp4]` | existing |
| T11 | 120 visible → 124 sampled — exact reduction and explicit padding | `tests/packs/rendering/test_audio_reactive_colour.py::test_shared_vector_set_places_the_same_groups_lineage_and_values[padding-tail-event]` | existing |
| T12 | two events in one output frame — collision behaviour with lineage | `tests/packs/rendering/test_audio_reactive_colour.py::test_two_events_in_one_output_frame_advance_state_and_keep_lineage` | existing |
| T13 | constant scalar against an equivalent constant signal | `tests/core/pack/test_resource_contract.py::test_t13_a_constant_signal_and_a_constant_scalar_agree_on_the_coefficient` | added (RS1.2) |
| T14 | dynamic binding sent to a scalar-only operation → refusal | `tests/core/pack/test_signal_contract.py::test_dynamic_binding_on_scalar_operation_is_refused` | existing |
| T15 | parent song moved between preview and submit → stale resolution detected before execution | `tests/packs/rhythm/test_signal_sources.py::test_a_selection_declaring_another_source_is_refused_before_analysis` | existing (schema-level) |
| T16 | retry after a parent source change → the frozen resolution, or refusal | `tests/packs/rhythm/test_signal_sources.py::test_a_second_analysis_reuses_the_cache_under_the_analysis_key` | existing (schema-level) |
| T17 | regenerate after a parent source change → a new effective resolution | `tests/packs/rhythm/test_signal_sources.py::test_source_replacement_re_analyses_and_changes_the_frozen_provenance` | existing (schema-level) |
| T18 | producer removed after measurement → the retained observation stays inspectable | `tests/packs/rhythm/test_signal_sources.py::test_t18_the_retained_observation_outlives_the_producer` | added (RS1.2) |
| T22 | nested counting executor — `1,2,3` against `2,4,6` bounds | **excluded — see §"T22"** | exclusion |
| T23 | two blend fields, ordered A/B swap — one reducer, distinct identities | `tests/core/pack/test_resource_contract.py::test_t23_two_blend_fields_keep_one_reducer_and_distinct_identities` | added (RS1.2) |
| T31 | two attention writers over one span — named-policy arbitration | `tests/core/pack/test_resource_contract.py::test_t31_writers_share_a_named_policy_and_are_arrival_order_invariant` | existing |
| T32 | bound control on a skipped step → `scheduled`, not `fired` | `tests/core/pack/test_resource_contract.py::test_t32_skipped_step_is_scheduled_not_fired_and_claims_no_influence` | existing |
| T33 | one-to-many canvas-to-sampled map refused by name before sampling | `tests/core/pack/test_resource_contract.py::test_t33_one_to_many_map_is_refused_by_name_before_sampling` | existing |
| T34 | timed Dial stacked with Turbo — target-declared composition | `tests/core/pack/test_resource_contract.py::test_t34_declared_composition_applies_in_recorded_order` | existing |

Every node id above was collected and run on the stated base; none is skipped,
xfailed or deselected.

### Boundary notes (where a case is only half a wire case)

* **T01/T02/T03** — the *identity* half is the wire contract (an occurrence is a
  durable, non-positional identity; one writer per binding; a target resolves to
  *every* footprint entry). The *materialization/replay* half is host-side and is
  dispatched: `tasks.md` §"Plan 140 cases dispatched" sends **SM-5** "the same
  media used twice stays two occurrences", and the MOD-1 ledger records the
  materialization/replay path as unverified without the `vibecomfy` H3 graph
  (`evidence/149-mod1-dependency-ledger/ledger.md` §9, C1). MOD-5 owns it.
* **T06** — mapped to the refusal branch ("or explicit unsupported status"): a
  source whose decoded timeline is not declared has no admitted time authority and
  is refused by name (`test_an_authority_outside_the_admitted_set_is_refused_by_name`).
  The "matching decoded timeline" branch is the producer's already-decoded PCM
  fixture (`tests/packs/rhythm/test_signal_sources.py`), whose `DecodedFixture`
  carries the decoded `frames`/`sample_rate` as the only timeline it reads.
* **T09** — the speed half is the node above; the **trim** half is a host edit
  (MOD-5 request resolution) and is not a wire-freeze case.
* **T15–T17** — schema level, as the bar requires: the wire carries the source
  digest, the occurrence and the selection range, so a moved parent is refused
  before execution (T15), a retry is served from its frozen key (T16), and a
  replaced source re-analyses to a new key and provenance (T17). The end-to-end
  installed path stays in MOD-5/MOD-6 (bar: "the end-to-end T14–T17 run at
  implementation").

## T22 — excluded from the pre-freeze wire surface (reasoned)

T22 measures **worst-case inner-call counts** through nested wrappers (`1,2,3` with
Audio-CFG off against `2,4,6` with it on). That is *not* a wire-format property:
MOD-2 requires every signal to be a **stateless pure function of sigma or clip
time**, so "a skipped or repeated step is harmless and step call-counting is not
part of the contract" (`plan.md` §"One writer per artifact"; `tasks.md` MOD-2), and
the counting bound is explicitly owned by **MOD-9b** — "this is **wrapper and step
cost only (T22)**" — which runs the installed bound in
`tests/test_signal_cost.py` (Steerable Motion) after RS1.

* The contract-level half of T22 — a skipped step evaluates to the value a full run
  would have produced — is proven pre-freeze by
  `tests/core/pack/test_resource_contract.py::test_t32_stateless_signal_makes_a_skipped_step_equal_a_fired_one`.
* The counting bound itself already has disposable-probe evidence on the pinned
  modules: `evidence/149-mod1-dependency-ledger/t22-nested-counting/t22_nested_counting.py`
  (exit 0, bounds `1,2,3` / `2,4,6`; see that directory's `output.txt`).

So T22 is **moved to MOD-9b**, not silently dropped; its pre-freeze proof is T32's
node, and the counting bound is MOD-9b's installed case.

## T30 — moved to MOD-2b by a recorded decision

T30 (`draft` lifecycle / `pack check`) is **not** proven by a pytest node here, and
is **moved to MOD-2b** by the plan's recorded ownership decision:

* `plan.md` §"One writer per artifact" (22 Dec 2026 plan, revised against rulings
  D1–D3): "**`MOD-2b` owns the generic `draft` lifecycle**, while Plan 151's
  `OH3-5` supplies only H3-specific isolation and diagnostics on top."
* `tasks.md` Wave 2 and the MOD-2 card: "Parallel **MOD-2b** carries the SDK
  polish, the local `draft` trust tier … and `pack check` itself, so the wire
  format stays on the critical path."
* The draft's own rules are the owner's recorded answer to "How much proof does a
  local draft need?" (`inputs.md` §"Technical questions to resolve by experiment"):
  a draft runs immediately with an "application unobserved" warning, cannot be
  published, and promotion waits until `pack check` reports every requirement met —
  including the 40-character H3 node commit for an H3 draft.

No `draft`/`pack check` implementation or test exists in this checkout, so T30 is
recorded here as **deferred to MOD-2b**, named, rather than claimed.

## Resource-contract probes (`T31–T34` + RP1–RP4)

| Probe | Test ids | Proves |
| --- | --- | --- |
| **`Wan` temporal grouping** | `test_rp1_*` | A non-H3 resource groups temporally with the grouping carried as **data** (`group_size`/`group_mode` in `parameters`); a bad grouping is refused **by name**. |
| **`H3-AudioRefine` `hold`** | `test_rp2_*` | Video and audio hold **independently**; holds combine by elementwise **`min`** (a hard zero stays zero); a partly covered tick rounds **toward protection**; a claim that would freeze two domains is refused **by name**. |
| **`BFSNodes` spatial mask** | `test_rp3_*` | A spatial mask is a **distinct kind** from a temporal hold and is refused **cleanly in v1**; an unregistered kind is refused by name. |
| **Invented third-party resource** | `test_rp4_*` | An unseen resource name **composes deterministically** (arrival-order invariant) and a conflicting second writer is **refused by name**. |
| **`T31` arbitration** | `test_t31_*` | Two writers over one span dispatch to a **named policy**, invariant under arrival order, never silent last-writer-wins; conflicting policies and an unregistered policy are refused by name. |
| **`T32` scheduled vs fired** | `test_t32_*` | A bound control on a skipped step is `scheduled=True fired=False observed.influence=none`; the stateless signal makes the skipped step equal a fired one. |
| **`T33` host frame map** | `test_t33_*` | A well-formed 1:1 map is accepted and sampled; a one-to-many and a many-to-one map are refused by name **before sampling** (`sampler.calls == 0`). |
| **`T34` composition** | `test_t34_*` | A target's **declared** composition applies in recorded order with effective values and target-owned reducers; a target with no declared composition refuses the stack by name. |
| **Host-neutrality** | `test_core_grammar_*`, `test_sample_wires_*` | The core grammar and sample wires carry **0** of 22 blocklisted H3/pack terms (whole-token match). |

## Limits — what this does not claim

- **Fixtures, not the installed engine.** These prove the host-neutral resource
  contract *can express* and *behaves as specified* for these cases. They do not
  exercise the installed production adapters (MOD-5/6/7/10), which stay strictly
  after `RS1`.
- **No product code, no schema.** Zero core wire-format edits: the core grammar is
  the SDK module's own generic expression of the contract, as the plan's "private
  harness" wording allows.
- **No GPU, GUI or rendering.** No live-capability, timing-accuracy or
  onset-alignment claim is made.

## Unverified

| Item | Why it is not a pre-freeze pytest node |
| --- | --- |
| T22 counting bound | Owned by MOD-9b (installed `tests/test_signal_cost.py`); the pre-freeze half is T32's node. Disposable-probe evidence: `evidence/149-mod1-dependency-ledger/t22-nested-counting/`. |
| T30 `draft` / `pack check` | Owned by MOD-2b by the plan's recorded ownership decision (see §"T30"); no implementation exists in this checkout. |
| T01/T02/T03 materialization/replay half | Host-side (Plan 140 SM-5 / MOD-5); needs the `vibecomfy` H3 graph. Ledger §9, C1. |
| T06 decoded-offset timeline | Only the refusal branch is a wire case; the decoded timeline is the producer's PCM fixture. |
| T09 trim half | A host edit (MOD-5), not a wire-freeze case. |
| T14–T17 end-to-end | Run at implementation on the installed path (bar: T19–T21, T24–T26 and end-to-end T14–T17). |

No revision, node id or count in this report is inferred; every node id above was
collected and run on the stated base.
