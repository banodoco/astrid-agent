"""RS1.10 — the operator's code digest covers its code and enters the projection key.

Plan 149 requires a pack operator's contribution digest to cover its **code**,
not just its manifest, and to enter the **projection key**; otherwise an edited
operator could reuse a stale result, and T27 and T28 cannot be shown.
``evidence/149-mod2-contract/extension-points.md`` records that contribution
digests cover manifest bytes only, and ``OperatorDeclaration`` carried no digest
at all.

The contract is settled here: an **operator is a pure contribution to an
extension point** — the plan's table calls it "a pure action" while MOD-2 calls
it an extension point; both hold, and the code digest is taken through the one
pack-digest custody that already pins a ``generation.machine`` driver, with no
point special-cased by id.

Three properties, CPU-only and deterministic:

* one changed byte of operator code changes the projection key;
* **T27** — a two-input pure operator recomputed under ``follow`` resolves both
  inputs against the current source after a song swap, not the stale grid;
* **T28** — a retry replays the frozen output with the pack uninstalled, while a
  regenerate refuses the operator by name.
"""

from __future__ import annotations

import hashlib
import shutil
from dataclasses import dataclass
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from astrid.core.extensions import registry as reg
from astrid.core.extensions.registry import ExtensionRegistry, ExtensionUnavailable
from astrid.core.extensions.scopes import Root
from astrid.core.pack.identity import pack_digest
from astrid.sdk import signals as sig
from astrid.sdk.resource_contract import ProjectionIdentity

PACK = "fixture_ops"

OPERATOR_POINT = """description: a pure operator over signals
version: 1
min_supported: 1
side: agent
cardinality: many
effects_allowed: [none, read]
protocol: operator_protocol.py:Operator
"""

OPERATOR_PROTOCOL = """from typing import Protocol


class Operator(Protocol):
    def apply(self, inputs):
        ...
"""

OPERATOR_CODE = '''def apply(inputs):
    """A pure two-input operator: no I/O, no undeclared randomness."""
    return dict(inputs)
'''

OPERATOR_CONTRIBUTION = """api: 1
summary: a pure two-input blend
example: blend a kick grid with a melodic curve
effects: read
entry: blend.py
"""

DATA_POINT = """description: a data-only point
version: 1
min_supported: 1
side: agent
cardinality: many
effects_allowed: [none]
protocol: data
"""

DATA_CONTRIBUTION = """api: 1
summary: data with no code at all
example: read it
effects: none
"""


@dataclass(frozen=True)
class _Record:
    """Shaped like ``astrid.core.pack.discovery.DiscoveredPack``."""

    id: str
    pack_dir: Path
    version: str = "1.0.0"

    @property
    def pack(self) -> SimpleNamespace:
        return SimpleNamespace(version=self.version)


def _write(path: Path, text: str) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")
    return path


def _operator_pack(collection: Path) -> Path:
    """One pack declaring a pure ``operator`` point and a data-only point beside it."""
    pack = collection / PACK
    _write(pack / "extensions/points/operator.yaml", OPERATOR_POINT)
    _write(pack / "extensions/points/operator_protocol.py", OPERATOR_PROTOCOL)
    _write(pack / "extensions/points/defaults.yaml", DATA_POINT)
    _write(pack / f"extensions/{PACK}.operator/blend.yaml", OPERATOR_CONTRIBUTION)
    _write(pack / f"extensions/{PACK}.operator/blend.py", OPERATOR_CODE)
    _write(pack / f"extensions/{PACK}.defaults/one.yaml", DATA_CONTRIBUTION)
    return pack


def _registry(tmp_path: Path, pack: Path) -> ExtensionRegistry:
    def discover(**_kwargs: Any) -> list[_Record]:
        return [_Record(PACK, pack)]

    return ExtensionRegistry(
        roots=[Root("installed", pack.parent, True, "--pack-root")],
        sdk_root=tmp_path / "no-sdk" / "extensions",
        discover=discover,
    ).load()


@pytest.fixture(autouse=True)
def _no_real_config(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(reg, "disabled_ids", lambda: frozenset())


def _identity() -> ProjectionIdentity:
    return ProjectionIdentity(
        occurrence="occ:clip-3#layer-2",
        axis="frame",
        origin="clip_start",
        frame_map={"0": [0], "1": [1], "2": [2], "3": [3]},
        reducer="peak",
    )


def _projection_key(registry: ExtensionRegistry) -> sig.ProjectionKey:
    c = registry.resolve(f"{PACK}.operator", f"{PACK}.blend")
    return sig.ProjectionKey(
        identity=_identity(),
        operator=f"{c.id}@{c.version}",
        operator_digest=registry.code_digest(c),
        inputs=(
            sig.OperatorInput.following("rhythm.onset@1", "occ:song-a"),
            sig.OperatorInput.following("rhythm.grid@1", "occ:song-a"),
        ),
    )


def _blend_source(pack: Path) -> Path:
    return pack / f"extensions/{PACK}.operator/blend.py"


# ---------------------------------------------------------------------------
# The contribution digest covers the operator's code
# ---------------------------------------------------------------------------


def test_rs110_operator_code_digest_covers_its_code_not_its_manifest(tmp_path: Path) -> None:
    pack = _operator_pack(tmp_path / "packs")
    registry = _registry(tmp_path, pack)
    contribution = registry.resolve(f"{PACK}.operator", f"{PACK}.blend")
    manifest = pack / f"extensions/{PACK}.operator/blend.yaml"

    code_digest = registry.code_digest(contribution)
    assert code_digest == pack_digest(pack), "the code digest is the pack-digest custody"
    assert contribution.digest == hashlib.sha256(manifest.read_bytes()).hexdigest()[:12]
    assert code_digest != contribution.digest, "the manifest digest alone never covers the code"

    # Edit the operator's code only; the manifest is deliberately untouched.
    source = _blend_source(pack)
    source.write_text(OPERATOR_CODE.replace("dict(inputs)", "dict(inputs) "), encoding="utf-8")

    changed = _registry(tmp_path, pack).resolve(f"{PACK}.operator", f"{PACK}.blend")
    assert changed.digest == contribution.digest, "only the code moved, not the manifest"
    assert _registry(tmp_path, pack).code_digest(changed) != code_digest


def test_rs110_data_only_contribution_has_no_code_digest(tmp_path: Path) -> None:
    pack = _operator_pack(tmp_path / "packs")
    registry = _registry(tmp_path, pack)

    data = registry.resolve(f"{PACK}.defaults", f"{PACK}.one")
    assert data.entry is None
    assert registry.code_digest(data) is None


def test_rs110_one_byte_of_operator_code_changes_the_projection_key(tmp_path: Path) -> None:
    pack = _operator_pack(tmp_path / "packs")
    first = _projection_key(_registry(tmp_path, pack))
    assert first.to_dict()["identity"] == _identity().to_mapping()

    source = _blend_source(pack)
    source.write_bytes(source.read_bytes().replace(b"dict(inputs)", b"dict(inputs) "))
    second = _projection_key(_registry(tmp_path, pack))

    assert second.operator_digest != first.operator_digest
    assert second.to_dict() != first.to_dict()
    assert second.digest() != first.digest()


# ---------------------------------------------------------------------------
# T27 — a two-input operator recomputed under ``follow`` after a song swap
# ---------------------------------------------------------------------------


def test_t27_two_input_operator_recomputes_both_inputs_after_a_song_swap() -> None:
    bindings = {
        "primary": sig.OperatorInput.following("rhythm.onset@1", "occ:song-a"),
        "aux": sig.OperatorInput.following("rhythm.grid@1", "occ:song-a"),
    }
    song_a = {"rhythm.onset@1": "a" * 64, "rhythm.grid@1": "b" * 64}
    song_b = {"rhythm.onset@1": "d" * 64, "rhythm.grid@1": "e" * 64}

    before = sig.resolve_operator_inputs(bindings, sources=song_a)
    after = sig.resolve_operator_inputs(bindings, sources=song_b)

    assert before == {"primary": "a" * 64, "aux": "b" * 64}
    assert after == {"primary": "d" * 64, "aux": "e" * 64}
    assert after["aux"] != before["aux"], (
        "the auxiliary input is the current source, not a stale grid"
    )
    assert after != before, "both inputs are recomputed, not just the primary one"


def test_t27_the_declaration_names_its_inputs_and_the_key_carries_them(tmp_path: Path) -> None:
    pack = _operator_pack(tmp_path / "packs")
    registry = _registry(tmp_path, pack)
    c = registry.resolve(f"{PACK}.operator", f"{PACK}.blend")

    declaration = sig.OperatorDeclaration(
        name=c.id,
        version=c.version,
        inputs=("primary", "aux"),
        digest=registry.code_digest(c),
    )
    assert declaration.ref == f"{PACK}.blend@1.0.0"
    assert declaration.digest == pack_digest(pack)

    key = _projection_key(registry)
    assert key.operator == declaration.ref
    assert key.operator_digest == declaration.digest
    assert [ref.to_dict() for ref in key.inputs] == [
        {"signal": "rhythm.onset@1", "follow": "occ:song-a"},
        {"signal": "rhythm.grid@1", "follow": "occ:song-a"},
    ]
    # A pinned input is not recomputed, so the two spellings stay distinguishable.
    pinned = sig.resolve_operator_inputs(
        {"aux": sig.OperatorInput.pinned_to("f" * 64)}, sources={"rhythm.grid@1": "e" * 64}
    )
    assert pinned == {"aux": "f" * 64}

    with pytest.raises(sig.SignalContractError) as excinfo:
        sig.resolve_operator_inputs(
            {"aux": sig.OperatorInput.following("rhythm.grid@1", "occ:song-a")}, sources={}
        )
    assert excinfo.value.code == sig.UNRESOLVED_OPERATOR_INPUT
    assert excinfo.value.controls == ("aux", "rhythm.grid@1")


# ---------------------------------------------------------------------------
# T28 — retry from the frozen output; regenerate refuses the operator by name
# ---------------------------------------------------------------------------


def test_t28_retry_uses_the_frozen_output_after_the_pack_is_uninstalled(tmp_path: Path) -> None:
    pack = _operator_pack(tmp_path / "packs")
    registry = _registry(tmp_path, pack)
    key = _projection_key(registry)

    frozen = sig.freeze_operator_output(key, (0.25, 1.0, 0.25))
    assert frozen.key == key and frozen.values == (0.25, 1.0, 0.25)

    # The operator's pack is uninstalled after measurement.
    shutil.rmtree(pack)
    uninstalled = _registry(tmp_path, pack)
    with pytest.raises(ExtensionUnavailable) as caught:
        uninstalled.resolve(f"{PACK}.operator", f"{PACK}.blend")
    assert caught.value.reason == "unknown"
    assert f"{PACK}.operator" in str(caught.value)

    # A retry replays the frozen output and never resolves the operator again.
    assert sig.retry_from_frozen(frozen) == (0.25, 1.0, 0.25)


def test_t28_regenerate_refuses_the_uninstalled_operator_by_name(tmp_path: Path) -> None:
    pack = _operator_pack(tmp_path / "packs")
    registry = _registry(tmp_path, pack)
    key = _projection_key(registry)
    operator = key.operator
    assert operator is not None

    shutil.rmtree(pack)

    with pytest.raises(sig.SignalContractError) as excinfo:
        sig.regenerate_operator_output(key, installed=())
    assert excinfo.value.code == sig.OPERATOR_NOT_INSTALLED
    assert excinfo.value.controls == (operator,)
    assert operator in str(excinfo.value) and excinfo.value.fix

    # Installed again, the same regenerate resolves the current project.
    assert sig.regenerate_operator_output(key, installed=(operator,)) == operator


# ---------------------------------------------------------------------------
# The contract's own refusals
# ---------------------------------------------------------------------------


def test_rs110_a_bare_name_operator_input_is_refused_by_name() -> None:
    with pytest.raises(sig.SignalContractError) as excinfo:
        sig.OperatorInput(signal="sidechain", follow="occ:clip-3")
    assert excinfo.value.code == "bare_name_input"
    assert excinfo.value.controls == ("sidechain",)


def test_rs110_an_ambiguous_operator_input_is_refused() -> None:
    with pytest.raises(sig.SignalContractError) as excinfo:
        sig.OperatorInput(signal="rhythm.grid@1", follow="occ:clip-3", pinned="a" * 64)
    assert excinfo.value.code == sig.OPERATOR_INPUT_AMBIGUOUS

    with pytest.raises(sig.SignalContractError) as excinfo:
        sig.OperatorInput(pinned="not-a-digest")
    assert excinfo.value.code == sig.OPERATOR_INPUT_MALFORMED_DIGEST


def test_rs110_a_projection_key_without_a_code_digest_is_refused() -> None:
    with pytest.raises(sig.SignalContractError) as excinfo:
        sig.ProjectionKey(identity=_identity(), operator=f"{PACK}.blend@1")
    assert excinfo.value.code == sig.OPERATOR_CODE_DIGEST_MISSING

    with pytest.raises(sig.SignalContractError) as excinfo:
        sig.ProjectionKey(identity=_identity(), operator_digest="c" * 64)
    assert excinfo.value.code == sig.OPERATOR_CODE_DIGEST_MISSING


def test_rs110_a_malformed_operator_code_digest_is_refused() -> None:
    with pytest.raises(sig.SignalContractError) as excinfo:
        sig.OperatorDeclaration(name=f"{PACK}.blend", version="1", digest="not-a-digest")
    assert excinfo.value.code == sig.OPERATOR_CODE_DIGEST_MALFORMED
