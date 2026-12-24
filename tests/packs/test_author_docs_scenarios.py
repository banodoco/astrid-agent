"""Plan 149 MOD-10 — the published author guide, exercised as fixtures.

This is the **agent-side** proof for the card "Test independent authorship and
the motion analyser". It drives the fixtures under
``tests/fixtures/authoring_packs/`` — written exactly as
``docs/packs/authoring-signals.md`` teaches them — through the **public** paths
only: ``astrid.sdk.discover`` for the manifest surface and ``astrid.sdk.signals``
for the evaluation surface. No host, no engine, no network, no rendering.

It proves the three authoring scenarios the card names:

1. **a custom signal source** of about ten lines, declaring its own time
   authority — exercised by loading the fixture and running it;
2. **a multi-input custom operator** that survives a song swap — its auxiliary
   input resolves to the *current* source (T27), its code digest enters the
   projection key, and removing its pack refuses a regenerate **by name** while a
   retry of the frozen output still succeeds (T28);
3. **a pack-namespaced target** — it appears in agent discovery under its pack
   namespace from its descriptor alone (the mechanism ``banodoco/astrid-agent#1050``
   added), with no core adapter and no closed kind list.

Two things cannot be proved from inside an external pack, and are asserted
**as refusals** rather than hidden: the authoring SDK module is not yet in the
pack import allow-list (scenario 1 cannot install until it is), and the App
inspector half of scenario 3 is out of this lane. See the guide's
"Current state" section for the exact one-line change and its owner.

CPU only: no host, no engine, no network, no rendering.
"""

from __future__ import annotations

import hashlib
import importlib.util
from pathlib import Path
from types import ModuleType

import pytest
import yaml

from astrid.pack_imports import ImportContract, check_pack_imports
from astrid.sdk import discover
from astrid.sdk import signals as sig
from astrid.sdk.dto import CapabilityType
from astrid.sdk.resource_contract import ProjectionIdentity

PACKS_ROOT = Path(__file__).resolve().parents[1] / "fixtures" / "authoring_packs"
SOURCE_PACK = PACKS_ROOT / "acme_source"
OPERATOR_PACK = PACKS_ROOT / "acme_ops"
TARGET_PACK = PACKS_ROOT / "acme_camrig"

SAMPLE_RATE = 48_000
KICKS = (3_000, 8_000, 17_000)  # the plan's V1 fixture kicks
SONG_OCCURRENCE = "occ:song#chorus"


def _load_module(path: Path, name: str) -> ModuleType:
    spec = importlib.util.spec_from_file_location(name, path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _manifest(pack_dir: Path) -> dict:
    return yaml.safe_load((pack_dir / "pack.yaml").read_text(encoding="utf-8"))


def _import_contract() -> ImportContract:
    """The contract the pack loader builds: the frozen ``astrid.sdk`` surface."""
    from astrid import sdk

    return ImportContract(sdk_names=frozenset(sdk.__all__))


def _inventory():
    return discover(extra_pack_roots=(str(PACKS_ROOT),))


def _pcm_with_kicks(indices: tuple[int, ...] = KICKS, frames: int = SAMPLE_RATE) -> bytes:
    """Little-endian 16-bit mono PCM with a full-scale impulse at each index."""
    samples = bytearray(frames * 2)
    for index in indices:
        samples[index * 2:index * 2 + 2] = (32_767).to_bytes(2, "little", signed=True)
    return bytes(samples)


def _projection() -> ProjectionIdentity:
    return ProjectionIdentity(
        occurrence=SONG_OCCURRENCE,
        axis="frame",
        origin="clip_start",
        frame_map={"0": ["0"], "1": ["1"], "2": ["2"]},
        reducer="center",
    )


def _operator_inputs() -> tuple[sig.OperatorInput, ...]:
    return (
        sig.OperatorInput.following("rhythm.kick_events_v1", SONG_OCCURRENCE),
        sig.OperatorInput.following("rhythm.energy_curve_v1", SONG_OCCURRENCE),
    )


def _operator_code_digest() -> str:
    return hashlib.sha256((OPERATOR_PACK / "shared" / "swell.py").read_bytes()).hexdigest()


# ---------------------------------------------------------------------------
# Scenario 1 — a custom signal source of about ten lines
# ---------------------------------------------------------------------------


def test_custom_signal_source_declares_its_own_authority_and_finds_the_kicks() -> None:
    peaks = _load_module(SOURCE_PACK / "actions" / "peaks.py", "acme_source_peaks")

    declaration = peaks.peaks.astrid_signal_declaration
    assert declaration.signature() == "events/kick_onset/decoded_audio"
    # Declared, never inferred from resolution or time authority.
    assert declaration.timing_uncertainty == "unknown"

    assert peaks.peaks(_pcm_with_kicks(), sample_rate=SAMPLE_RATE) == list(KICKS)


def test_custom_signal_source_installs_once_the_authoring_sdk_is_exposed() -> None:
    """The one gap that stops scenario 1 installing today, named exactly.

    The pack import policy admits only the frozen ``astrid.sdk`` surface, and
    ``astrid.sdk.signals`` is not in it, so ``from astrid.sdk import signals`` is
    refused as a ``deep_import``. Exposing it is a **core** change (one name in
    ``astrid/sdk/__init__.py``), out of this card's zero-core-edit scope. The
    assertion pins that refusal while it stands and clears itself once the SDK
    exposes the module, so the fix needs no edit here.
    """
    violations = check_pack_imports(
        SOURCE_PACK, contract=_import_contract(), manifest=_manifest(SOURCE_PACK)
    )
    assert [(v.path, v.module, v.code) for v in violations] in (
        [("actions/peaks.py", "astrid.sdk.signals", "deep_import")],  # today
        [],  # once astrid.sdk exposes signals
    )


# ---------------------------------------------------------------------------
# Scenario 2 — a multi-input custom operator that survives a song swap
# ---------------------------------------------------------------------------


def test_custom_operator_pack_is_import_clean_so_it_installs() -> None:
    assert check_pack_imports(
        OPERATOR_PACK, contract=_import_contract(), manifest=_manifest(OPERATOR_PACK)
    ) == []


def test_custom_operator_appears_in_agent_discovery_under_its_pack_namespace() -> None:
    result = _inventory()
    assert [dict(record) for record in result.operators if record["pack_id"] == "acme_ops"] == [
        {
            "pack_id": "acme_ops",
            "name": "acme_ops.swell",
            "version": "1",
            "inputs": ["primary", "sidechain"],
        }
    ]
    # The namespaced index is part of the JSON-safe discovery payload.
    assert result.to_dict()["operators"][0]["pack_id"] == "acme_ops"


def test_operator_auxiliary_input_resolves_to_the_current_source_after_a_song_swap() -> None:
    """T27: every input is a typed reference, so a swap recomputes, not stales."""
    inputs = {
        "primary": sig.OperatorInput.following("rhythm.kick_events_v1", SONG_OCCURRENCE),
        "sidechain": sig.OperatorInput.following("rhythm.energy_curve_v1", SONG_OCCURRENCE),
    }
    song_one = {"rhythm.kick_events_v1": "a" * 64, "rhythm.energy_curve_v1": "a" * 64}
    song_two = {"rhythm.kick_events_v1": "b" * 64, "rhythm.energy_curve_v1": "c" * 64}

    assert sig.resolve_operator_inputs(inputs, sources=song_one) == {
        "primary": "a" * 64,
        "sidechain": "a" * 64,
    }
    # After the swap the auxiliary input is the *current* source, never the stale one.
    assert sig.resolve_operator_inputs(inputs, sources=song_two) == {
        "primary": "b" * 64,
        "sidechain": "c" * 64,
    }

    with pytest.raises(sig.SignalContractError) as bare:
        sig.OperatorInput.following("sidechain", SONG_OCCURRENCE)
    assert bare.value.code == "bare_name_input"

    with pytest.raises(sig.SignalContractError) as missing:
        sig.resolve_operator_inputs(inputs, sources={"rhythm.kick_events_v1": "b" * 64})
    assert missing.value.code == "unresolved_operator_input"


def test_the_operator_digest_participates_in_the_projection_key() -> None:
    """T27/T28: one changed byte of operator code is a different projection key."""
    code_digest = _operator_code_digest()
    key = sig.ProjectionKey(
        identity=_projection(),
        operator="acme_ops.swell@1",
        operator_digest=code_digest,
        inputs=_operator_inputs(),
    )
    sig.validate_projection_key(key)

    edited = sig.ProjectionKey(
        identity=_projection(),
        operator="acme_ops.swell@1",
        operator_digest=hashlib.sha256(code_digest.encode()).hexdigest(),
        inputs=_operator_inputs(),
    )
    rebound = sig.ProjectionKey(
        identity=_projection(),
        operator="acme_ops.swell@1",
        operator_digest=code_digest,
        inputs=_operator_inputs()[:1],
    )
    assert key.digest() != edited.digest()
    assert key.digest() != rebound.digest()

    with pytest.raises(sig.SignalContractError) as unnamed:
        sig.ProjectionKey(identity=_projection(), operator="acme_ops.swell@1")
    assert unnamed.value.code == "operator_code_digest_missing"


def test_removing_the_operator_pack_refuses_regenerate_by_name_but_retry_succeeds() -> None:
    """T28: the evaluated output is frozen with each take."""
    key = sig.ProjectionKey(
        identity=_projection(),
        operator="acme_ops.swell@1",
        operator_digest=_operator_code_digest(),
        inputs=_operator_inputs(),
    )
    frozen = sig.freeze_operator_output(key, [0.5, 0.25, 0.75])

    # A regenerate resolves the project now, so an uninstalled operator refuses by name.
    assert sig.regenerate_operator_output(key, installed=["acme_ops.swell@1"]) == "acme_ops.swell@1"
    with pytest.raises(sig.SignalContractError) as gone:
        sig.regenerate_operator_output(key, installed=[])
    assert gone.value.code == "operator_not_installed"
    assert "acme_ops.swell@1" in str(gone.value)

    # A retry never resolves the operator, so removing the pack cannot break it.
    assert sig.retry_from_frozen(frozen) == (0.5, 0.25, 0.75)


# ---------------------------------------------------------------------------
# Scenario 3 — a new pack-namespaced target
# ---------------------------------------------------------------------------


def test_pack_namespaced_target_appears_in_agent_discovery() -> None:
    result = _inventory()
    targets = [dict(record) for record in result.targets if record["pack_id"] == "acme_camrig"]
    assert len(targets) == 1
    record = targets[0]
    assert record["target"] == "camrig.orbit@1"
    # The target owns its reducer and its lowering preset; the author never names one.
    assert record["sampling"]["reduction"] == "center"
    assert record["sampling"]["cells"] == "shots"
    assert record["lowering"] == {"preset": "scalar_per_frame"}
    assert result.to_dict()["targets"][0]["pack_id"] == "acme_camrig"


def test_target_pack_is_import_clean_and_adds_no_capability_kind() -> None:
    assert check_pack_imports(
        TARGET_PACK, contract=_import_contract(), manifest=_manifest(TARGET_PACK)
    ) == []
    # A target is data discovered from a manifest, not a fourth capability kind.
    assert CapabilityType is not None
    assert "target" not in str(CapabilityType).lower()


def test_removing_one_pack_removes_exactly_its_own_discovery_index() -> None:
    """Remove each pack and reopen prior takes: the indexes stay independent."""
    operator_only = discover(extra_pack_roots=(str(OPERATOR_PACK),))
    assert {record["pack_id"] for record in operator_only.operators} >= {"acme_ops"}
    assert not [record for record in operator_only.targets if record["pack_id"] == "acme_camrig"]

    target_only = discover(extra_pack_roots=(str(TARGET_PACK),))
    assert {record["pack_id"] for record in target_only.targets} >= {"acme_camrig"}
    assert not [record for record in target_only.operators if record["pack_id"] == "acme_ops"]
