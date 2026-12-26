# Portable author fixture — the unchanged PG17-4 tree on three transports

This is the fixture README for `tests/integrations/test_portable_author_cpu.py`
(Plan 47 card **IP4**). It records what the case installs, the identity it records,
and the three machine transports it settles one request through. Read it with the
pack's own author documents: `tests/fixtures/portable_generation/short_video/`
(`PROVENANCE.md`, `docs/SKILL.md`).

## What a fresh author got

The pack under `tests/fixtures/portable_generation/short_video` is the **PG17-4
tree**: authored by an independent author from the public guide
(`docs/packs/workflows-point.md`) and generated media alone, with no host code, no
private imports and no edits by this case. `test_portable_author_cpu.py` copies it
out unchanged into a temporary bare Git origin, then installs it through the **real
customer route** — `astrid.core.pack.transaction.install_group` with `intent="explicit"`
and ordinary consent, exactly what `astrid packs add` runs. Nothing is edited between
the author's tree and the installed tree.

The pack declares one joined tool, `short_video` (`kind: video`, `modes: [t2v]`), with
two implementations and only the public extension points:

| Public point | Declares |
| --- | --- |
| `extensions/generation.grouped_entries/tools.yaml` | tool `short_video`; impl `comfyui` → entry `short_video_comfy`; impl `wan2gp` → entry `wan2gp.generate_video`; inputs `prompt`, `seed`, `frames` |
| `extensions/vibecomfy.workflows/short_video.yaml` | the ComfyUI entry `short_video_comfy` and its own workflow bundle |
| `extensions/generation.defaults/defaults.yaml` | offers `short_video` as the `video`/`t2v` default |

## Recorded identity

| Fact | Value |
| --- | --- |
| Fixture tree | `tests/fixtures/portable_generation/short_video` |
| Tree ID (`pack-tree-v1` over the authored tree) | `4a110cba2631b4639a8230f3119d67545143406192b18ca31d8d6ce9bba5be3b` |
| Installed digest (the installer's `PIN.digest`) | `4a110cba2631b4639a8230f3119d67545143406192b18ca31d8d6ce9bba5be3b` |
| Pack id / managed root | `short_video_pack` → `<packs_root>/short_video_pack` |
| Revision | the temporary origin's own commit (created per run; recorded as `PIN.commit`) |

The test asserts both digests are the pinned constant, so a drift in the PG17-4 tree
fails here and must be reconciled rather than re-pinned.

### Installed inventory

Every authored file installs byte for byte (SHA-256 of the fixture file = SHA-256 of
the installed file). The installer adds only `PIN` and its own build record
`.build/definitions.json`; `pack-tree-v1` excludes both, so the tree ID stays the
author's.

| Authored file | SHA-256 |
| --- | --- |
| `pack.yaml` | `b7ca9907b1074c4d9948b208fce6ffe2cfc122ffa220a132af05c9a1b6315133` |
| `PROVENANCE.md` | `31de63d1a16104d12a57b26e4def1b85433e31e912bc79d8e78b3afd9d2cc625` |
| `docs/SKILL.md` | `c94d34df1282b44f6b3be6fdcfc06ba63785d35ef3d7a6ea479c5f6caacdb0ff` |
| `extensions/vibecomfy.workflows/short_video.yaml` | `3de1905e2d3df004f20edb38db3f3b20fb5a04c67e31ff3653d0b601b27cf3cb` |
| `extensions/generation.grouped_entries/tools.yaml` | `44550e8c5c54aa1d1474a7d6f066d5a8cdb26c5f572c7088bf70fa6f56e89a42` |
| `extensions/generation.defaults/defaults.yaml` | `cd551b6890051846fa7f890ecd111d8210777795fde2949cb833cf098e374d35` |
| `workflows/short_video/workflow.json` | `b75547eb28b565f239cc3eb194bbfe0401d8f4b336dab86386309542d896c7fb` |
| `workflows/short_video/source.json` | `57c7ae15bf7b94c02a7122546782f8a0bce19abbd9d28c063dbd7943478a73a7` |

## One request, three transports

One unchanged installed tool, one prompt, one seed and one compatible frame count
travel through all three cases — the author's own deterministic example,
`{"prompt": "a paper boat drifting across a still puddle", "seed": 17, "frames": 33}`
(`docs/SKILL.md`) — renamed onto the selected target's own ports by the joined
selection (`astrid.core.generation.entries.select_grouped` / `selection_inputs`).

| Case | Implementation | Transport |
| --- | --- | --- |
| `comfyui-runpod` | `comfyui` → `short_video_comfy` | a fake RunPod pod |
| `wan2gp-runpod` | `wan2gp` → `wan2gp.generate_video` | a fake RunPod pod |
| `wan2gp-modal` | `wan2gp` → `wan2gp.generate_video` | M5's offline Modal transport |

Real: the customer install transaction, pack discovery and validation, the joined
tool/implementation selection and its input binding, and the signed output manifest
each transport publishes. Doubled: the engines (they write real bytes and make no
model call) and the transports themselves — `$0` CPU only, no GPU, no paid provider
and no outbound network.

The two doubles are built from the repository's own contracts:

- **Fake RunPod** writes the pod-side contract of `astrid.packs.runpod.remote_placement`
  — `out/artifacts/<name>`, `out/manifest.json` and `result.json`, fetched against the
  SHA-256 in `wrapper-manifest.json`.
- **Offline Modal** runs M5's shipped worker functions
  (`astrid.packs.cloud_tools.modal_worker`: `pack_payload`, `stage_job`,
  `result_document`) so the manifest the host would import is the worker's own, and
  checks the result document's bundled bytes against it.

Each case asserts the transport received exactly the installed tool's resolved entry,
engine and bindings; that exactly one `video/mp4` output was produced, of the declared
port and ordinal; and that its published bytes hash to the digest the manifest declares.

## Running it

```bash
bash scripts/worker-env/agent-pytest.sh -m integration \
  tests/integrations/test_portable_author_cpu.py::test_installed_short_video
```

Expect three passed cases, no skips and no xfails. The case is marked
`pytest.mark.integration` at module level.

## Limits

This is the CPU, source-checkout fixture: it proves the customer install and the
joined selection on the three transports with doubled engines. It is not the
installed-path GPU qualification — no model runs, so it makes no claim about
generated-video quality, model weights, or provider billing.
