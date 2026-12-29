# OH3-3 installed/GPU half — RAMP raw-path deletion (E07) + installed broker measurement (E06)

**Lane:** `open-h3` · **Release:** 19 · **Card:** `151/OH3-3` (installed/GPU half)
**Host:** `i-0f147bffe8386d24d` (`astrid-r19-open-h3`)
**Date:** 2026-12-29 · **Holder:** worker `Oh3InstalledHalf`
**Authority:** owner D5 GO `banodoco/astrid-dev#5678` comments `8201575056` + addendum `8201605824`; the one `$50`
Modal window already logged ONCE at `#5678/8201734137`. Bound: `$50 USD total, Modal (Linux + Windows),
shared #5142 + #5678; closes at $50, no widening.`
**Pin under test:** `banodoco/astrid-agent@e26129bf6efb6562e458385f84fec5c5079556a4` (`release/19/plan-151`) +
`banodoco/Steerable-Motion@8b79396f1f97e237ead7595dcb9d6cdf5d352b1b` (RAMP subpack, `release/19/plan-151`).
**Tooling:** `~/.local/bin/omp-modal` (Modal only). Zero RunPod, zero DIAL, zero `release/18/*` writes, zero new
permissions. `machine.py:DEPLOYMENT` left unset; branch `task/151/OH3-3-probe2` (`a104f8a7`) left unmerged.

---

## 1. E07 — RAMP raw path deletion (CPU, `$0`)

**Task text (OH3-3):** "Port RAMP as a `share` operator and delete its raw path — the
`optimized_attention_override` write *and* its block replacement — so nothing parallel survives."

### 1.1 Method

File+line grep across both pinned checkouts, then the focused suites that pin the deletion.
Raw grep output: [`grep-deletion-proof.txt`](grep-deletion-proof.txt).

Command:

```
grep -rn "optimized_attention_override" <repo> --include=*.py            # plus patches_replace / attn.forward
grep -rn "optimized_attention_override" astrid/ --include=*.py,*.json     # astrid-agent production tree
```

### 1.2 Result — paths searched and verdict

**Steerable-Motion `subpacks/ramp/` (the RAMP subpack source its raw path lived in):**

| path searched | hits | verdict |
| --- | --- | --- |
| `subpacks/ramp/ramp_paths.py` (production) | **0** | raw `optimized_attention_override` write — **deleted** |
| `subpacks/ramp/ramp_paths.py` (production) | **0** | block replacement (`blocks.N.attn.forward` monkey-patch / `patches_replace` write) — **deleted** |
| `subpacks/ramp/tests/test_ramp_paths.py` | 6 + 5 | only the *assertions* that the raw write and block replacement are **not** installed |
| `optimized_attention_override\s*=` anywhere in `*.py` source | **0** | no assignment exists in source; matches are only cache copies of the test |

**astrid-agent `astrid/` (production tree):**

| path:line | what | is it a raw write? |
| --- | --- | --- |
| `astrid/core/pack/provider_admission.py:62` | `ATTENTION_SURFACE = 'optimized_attention_override'` — the *surface name constant* | no |
| `astrid/packs/h3_av/extensions/points/provider.schema.json:113,416` | the admitted-surface name in the write grammar regex | no |
| `astrid/packs/h3_av/shared/attention_step.py:28` | docstring: "replacing a pack's raw `optimized_attention_override` write is this one call" | no |
| `astrid/packs/h3_av/shared/conformance.py:104` | refusal-reason regex that *names* the legacy surface | no |
| `astrid/packs/h3_av/shared/pack_testkit.py:323` | testkit fixture list of known surfaces | no |

**Verdict: the raw path is deleted, not parked.** No production file in either repository writes
`optimized_attention_override` or replaces `blocks.N.attn.forward` / `patches_replace`. The only
non-cache occurrences of the name are (a) the surface *name* constant/schema/regex the host keeps to
recognise a legacy write and refuse it, (b) a docstring, and (c) assertions that prove the write is
absent. Nothing parallel survives.

### 1.3 Focused tests that pin the deletion (raw output alongside)

```
# Steerable-Motion @ 8b79396f  (the RAMP subpack its raw path lived in)
$ python3 -m pytest -q -p no:cacheprovider subpacks/ramp/tests/test_ramp_paths.py
....................                                                     [100%]
20 passed in 0.09s

# astrid-agent @ e26129bf6  (the OH3-3 attention surface)
$ PYTHONPATH=<agent>:<runtime> ASTRID_RUNTIME_CHECKOUT=<runtime> ASTRID_RUNTIME_SOURCE_ROOT=<runtime> \
  /home/ec2-user/work/rs1.3-agent.env/venv/bin/python -m pytest -q -p no:cacheprovider \
    tests/packs/h3_av/test_attention_broker.py \
    tests/packs/h3_av/test_attention_broker_wiring.py \
    tests/packs/h3_av/test_attention_broker_share_budget.py \
    tests/packs/h3_av/test_attention_broker_carry_phrase.py \
    tests/packs/h3_av/test_attention_terms.py \
    tests/packs/h3_av/test_partitioned_attention.py \
    tests/packs/h3_av/test_partitioned_ramp_parity.py \
    tests/packs/h3_av/test_attention_step_partition.py
113 passed in 6.53s
```

Key deletion assertions already present and green:

- `test_ramp_paths.py::test_declaration_is_ramps_own_share_through_the_host_broker` — RAMP's `wrapper`
  publishes a declaration on the broker slot and leaves a pre-existing `optimized_attention_override`
  value **exactly where it was** (`assert opts["optimized_attention_override"] is later`).
- `test_ramp_paths.py::test_the_declaration_is_present_during_the_run_and_taken_back` — `patches_replace`
  is **left alone, never replaced** (`captured["blocks"] == {"dit": {"x": 1}}`), and `optimized_attention_override`
  is **not installed** during the run; the declaration is taken back on exit.
- `test_ramp_paths.py::test_restoration_on_exception` — on a raised error, blocks/override are untouched and the
  declaration is cleared (`opts["optimized_attention_override"] == "patch"`, `CONTEXT_KEY not in opts`).
- astrid-agent `test_attention_broker_wiring.py::test_the_broker_reads_the_declaration_in_order_and_ignores_other_slots`
  — the host broker reads only the `was_ramp` declaration slot and never the legacy surface.

**No new test was added.** The deletion and the mask-present stand-down (E07, plan text) are already asserted
by the focused files above — `test_a_hard_zero_row_stays_zero_after_composition` pins the mask behaviour and
`test_attention_broker_wiring.py` pins the declaration-only path — so an added test would be redundant or a
source-text check (which the run contract forbids).

---

## 2. E06 — installed broker on GPU (measured, bounded)

**Task text (E06):** "RAMP alone through the broker versus its R18 behaviour — parity, and its raw write
deleted." Plus the assignment ask: peak VRAM and step latency for (a) stock H3, (b) standalone RAMP (its raw
dense-bias path), (c) the broker, at `12,287` and `12,288` tokens; refusal-before-sampling for a combination
that cannot meet the frozen D5 budget; and a clean unpatch.

### 2.1 Method

Harness: [`oh3-3-installed-probe.py`](oh3-3-installed-probe.py) (generated by [`build.py`](build.py) from
[`probe_template.py`](probe_template.py)), modelled on `probe2-gpu-rerun/probe2r.py`. It embeds the pinned
`astrid-agent@e26129bf6` `astrid/packs/h3_av/shared/{attention_broker,engine_facts,errors,request}.py`
**verbatim** (base64) and re-checks each **sha256 inside the container before import**; the host facts shim
stands in for `cli.install_engine_facts()` and `provider_admission.py` supplies `ATTENTION='attention'`,
`ATTENTION_MODES=('pull','share')`. Nothing is hand-vendored.

```
$ omp-modal container list            # pre-flight: 0 active containers (confirmed)
$ omp-modal run evidence/oh3-3-installed/oh3-3-installed-probe.py
```

### 2.2 Run identification

| Item | Value |
| --- | --- |
| App | `astrid-r19-oh3-3-installed` |
| Run | `ap-dNBIXHl7HmCeYIExNnIMYT` — https://modal.com/apps/peteromallet/main/ap-dNBIXHl7HmCeYIExNnIMYT |
| Image | `debian_slim` py3.12 + `torch==2.14.1+cu130` (cached from the probe2 rerun; no new image build) |
| Function | `probe`, `gpu="L40S"`, `cpu=8`, `memory=65536`, `timeout=600`, `retries=0`, `min/max_containers=0/1`, `scaledown_window=2` |
| Environment read in-container | NVIDIA L40S, 45,508 MiB, torch `2.14.1+cu130`, CUDA `13.0` |
| Raw result | [`oh3-3-installed-result.json`](oh3-3-installed-result.json) · [`run-raw.log`](run-raw.log) |

Provenance — every embedded sha256 re-checked in-container before import (`match: true` for all five):

| file | sha256 (verified in-container) |
| --- | --- |
| `attention_broker.py` | `895eeee3004fcf00983ee9669c7011ca9bb8c55ee9723821b5945ca356835cad` |
| `engine_facts.py` | `6663e5540a849dfa68f2fb87f638b98d217df5d6b8b214db27bc17f5edcb4d71` |
| `errors.py` | `5216ddf1b67f41ca697edb6b733b47736816cda50effd016bf1292d6a441fd92` |
| `request.py` | `aa2d12d5320d9ec41d6a36b68cbb9772356502cd6c66212ebc6f96699531fbf5` |
| `provider_admission.py` | `b68fb18430b142793084b2b90d469619894b2195ff74e4f0dc2c2117a46d4122` |

### 2.3 Measured VRAM and step latency — `B=1, H=8, D=128`, bf16

Each backend warmed twice and timed over three reps (minimum reported); per-call peak-allocated VRAM from
`torch.cuda.max_memory_allocated()`. Arms: **stock** = plain SDPA, no mask; **RAMP dense** = standalone RAMP's
R18 raw path (a dense `[B,1,Q,Q]` additive bias as the SDPA `attn_mask`, dispatched through an installed
`optimized_attention_override`); **broker** = pinned `redistribute(kernel=fused-span-mass)` then SDPA with **no**
dense bias.

| Q | arm | backend | step (s) | peak VRAM (B) |
| --- | --- | --- | --- | --- |
| 12,287 | stock | cudnn | 0.002763 | 25,164,800 |
| 12,287 | stock | flash | 0.002815 | 25,560,064 |
| 12,287 | stock | efficient | 0.004443 | 25,166,848 |
| 12,287 | RAMP dense | cudnn | 0.008049 | 25,164,800 |
| 12,287 | RAMP dense | efficient | 0.009054 | 327,156,736 |
| 12,287 | RAMP dense | flash | **refused by torch** — "Flash Attention does not support non-null attn_mask" | — |
| 12,287 | broker | cudnn | 0.004397 | 25,164,800 |
| 12,287 | broker | efficient | 0.005906 | 25,166,848 |
| 12,287 | broker | flash | **refused by torch** (same diagnostic) | — |
| 12,288 | stock | cudnn | 0.003462 | 25,166,848 |
| 12,288 | stock | flash | 0.003548 | 25,560,064 |
| 12,288 | stock | efficient | 0.005203 | 25,166,848 |
| 12,288 | RAMP dense | cudnn | 0.005507 | 25,166,848 |
| 12,288 | RAMP dense | efficient | 0.006771 | 25,166,848 |
| 12,288 | RAMP dense | flash | **refused by torch** | — |
| 12,288 | broker | cudnn | 0.004333 | 25,166,848 |
| 12,288 | broker | efficient | 0.006347 | 25,166,848 |
| 12,288 | broker | flash | **refused by torch** | — |

`math` backend also ran (worst dense: stock 0.0780 s / 11.07 GB at 12,288); omitted above for brevity, present
in the JSON.

`d5_versus_ramp` (min over backends): broker peak **−** RAMP-dense peak = **0 B** at both lengths
(≤ 256 MiB ceiling). The RAMP dense path additionally *requires* a **288 MiB** `[B,1,Q,Q]` bias allocation that
the broker's fused path never materialises; per probe2r's caveat that allocation is kept outside the timing
window, so the broker's reading is the worst case, not the flattering one.

Note the structural win: RAMP's dense additive bias **excludes flash attention outright** (torch logs
"Flash Attention does not support non-null attn_mask"), while the broker's fused path runs flash cleanly —
the same finding probe2r recorded.

### 2.4 Refusal before sampling + clean unpatch (raw from the run)

Pinned `admit_kernel` / `select_kernel` / `sample_under_guard`:

| Q | `admit_kernel(dense-bias)` | `select_kernel` | `sample_under_guard(dense-bias)` | sampling step entered | `sample_under_guard(fused-span-mass)` |
| --- | --- | --- | --- | --- | --- |
| 12,287 | ADMITTED | `dense-bias` | ADMITTED | **true** | ADMITTED |
| 12,288 | **REFUSED** — *"the 'dense-bias' kernel serves at most 12287 tokens, not 12288; run a kernel that reaches 12288 tokens, or lower the token length to 12287"* | **`fused-span-mass`** | **REFUSED** | **`false`** | ADMITTED |

Dense attention bias at ≥ 12,288 tokens is refused **before the sampling step is entered** — the request is not
absorbed; it moves to the fused kernel or is refused, exactly as D5 / E04 require.

**Clean unpatch** — the raw `optimized_attention_override` is dropped and the identical dispatch re-measured;
it returns to the stock path on every backend that ran (`clean: true`, peak VRAM within 5 % of stock):

| Q | backend | stock step (s) | unpatch step (s) | Δ step | stock peak (B) | unpatch peak (B) | clean |
| --- | --- | --- | --- | --- | --- | --- | --- |
| 12,287 | cudnn | 0.002763 | 0.002746 | −0.63 % | 25,164,800 | 25,164,800 | **true** |
| 12,287 | efficient | 0.004443 | 0.004447 | +0.09 % | 25,166,848 | 25,166,848 | **true** |
| 12,287 | math | 0.077663 | 0.075541 | −2.73 % | 11,073,049,088 | 11,073,044,992 | **true** |
| 12,288 | cudnn | 0.003462 | 0.003034 | −12.35 % | 25,166,848 | 25,166,848 | **true** |
| 12,288 | efficient | 0.005203 | 0.005230 | +0.53 % | 25,166,848 | 25,166,848 | **true** |
| 12,288 | math | 0.078904 | 0.073437 | −6.93 % | 11,073,061,376 | 11,073,061,376 | **true** |

---

## 3. Cost and teardown

| Item | Value |
| --- | --- |
| Run id | `ap-dNBIXHl7HmCeYIExNnIMYT` |
| App lifetime | created `2026-12-29 22:38:04Z`, stopped `2026-12-29 22:38:18Z` (**14 s**) |
| Tasks after stop | **0** (`omp-modal app list -e main --json`: `"state": "stopped", "tasks": "0"`) |
| `omp-modal container list` (post-run) | **0 active containers** |
| Measured cost | **not yet attributed** — Modal's billing API reports full intervals only; as of this run no `ap-dNBIXHl7HmCeYIExNnIMYT` row appears in `omp-modal billing report --for today -r h`. Bound: L40S ≈ $1.10/hr × 14 s + setup ≪ **$0.05** (the two probe2 rerun apps rolled up to $0.026824 combined). Well inside the $50 cap. |

No pre-existing app and no volume was touched; `release/18/*` untouched; no RunPod.

---

## 4. Claims left (not proven here)

- **Not the ComfyUI engine / `h3_av` graph.** The measurement is one real attention block on a real L40S
  running the **pinned broker bytes**, the same scope as probe2r. The ComfyUI engine, the `h3_av` graph and the
  `--placement modal` route were not exercised (that is `OH3-6` live qualification).
- **One GPU type, one region, one dtype (bf16), `B=1, H=8`.** Not a performance qualification.
- **Cost not yet rolled up.** Stated above; bounded, not measured to the cent.
- Non-goals untouched: `OH3-4`, `OH3-6`, `R`, every Plan 149 `MOD-*` row; `machine.py:DEPLOYMENT` left unset;
  branch `task/151/OH3-3-probe2` (`a104f8a7`) unmerged; the 7 fail-closed assertions in
  `tests/packs/cloud_tools/test_modal_worker.py` / `test_submit.py` untouched.

## 5. Files

| File | What |
| --- | --- |
| `build.py` | generator that embeds the pinned bytes and writes the probe |
| `probe_template.py` | the probe template (`build.py` substitutes PIN/blobs/manifest) |
| `oh3-3-installed-probe.py` | the harness as launched, with the pinned sources embedded |
| `oh3-3-installed-result.json` | verbatim result payload returned by the run (also in the Modal Dict) |
| `run-raw.log` | full `omp-modal run` stdout/stderr |
| `grep-deletion-proof.txt` | raw E07 grep output |
| `pytest-steerable-motion.txt` / `pytest-astrid-agent.txt` | raw focused-test output |
