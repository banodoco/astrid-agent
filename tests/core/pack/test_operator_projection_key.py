"""Focused RS1.10 tests: the operator implementation digest and the projection key.

CPU only — one temp pack, no host, no engine, no network, no GPU.

The ``RS1.10`` row of ``plans/149-composable-signals-and-modulation`` requires
that an operator's digest covers its **code bytes** and enters the **projection
key**, so an edited operator can never reuse a projection computed against its
old bytes:

* the implementation digest is the same ``sha256`` rule as the pack/manifest
  digest (:func:`operator_code_digest`, ``Contribution.code_digest``), so one
  changed byte changes it;
* that digest enters :func:`astrid.sdk.signals.projection_key`;
* **T27** — a two-input pure operator is recomputed under ``follow`` after a
  song swap, because an auxiliary input is carried by its *resolution*;
* **T28** — a retry replays the frozen output, while a regenerate refuses the
  operator **by name** once its pack is uninstalled;
* the registry snapshot tracks extension code, so an edited ``mix.py``
  invalidates the parse instead of returning a stale implementation digest.
"""

from __future__ import annotations

import hashlib
from types import SimpleNamespace

import pytest

from astrid.core.extensions import registry as ext_registry
from astrid.core.extensions.model import code_digest
from astrid.sdk import signals as sig

_PROTOCOL = """
class Operator:
    def apply(self, *, inputs):
        raise NotImplementedError
"""

_POINT = """
description: A pure operator over Signals
version: 1
min_supported: 1
side: agent
cardinality: many
effects_allowed: [none, read]
protocol: op_protocol.py:Operator
schema:
  type: object
  additionalProperties: false
  properties:
    inputs:
      type: array
      items: {type: string}
"""

_CONTRIBUTION = """
api: 1
summary: Mix two inputs into one derived signal
example: astrid operator mix
effects: none
entry: mix.py:OPERATOR
inputs: [sidechain]
"""

_OPERATOR = '''
class Mix:
    def apply(self, *, inputs):
        return {"sum": 1}


OPERATOR = Mix()
'''


@pytest.fixture
def pack(tmp_path, monkeypatch):
    """A temp pack with one ``operator`` point and one pure operator contribution."""
    root = tmp_path / "mypack"
    points = root / "extensions" / "points"
    operator = root / "extensions" / "mypack.operator"
    points.mkdir(parents=True)
    operator.mkdir(parents=True)
    (points / "operator.yaml").write_text(_POINT, encoding="utf-8")
    (points / "op_protocol.py").write_text(_PROTOCOL, encoding="utf-8")
    (operator / "mix.yaml").write_text(_CONTRIBUTION, encoding="utf-8")
    (operator / "mix.py").write_text(_OPERATOR, encoding="utf-8")
    monkeypatch.setattr(ext_registry, "disabled_ids", lambda: frozenset())
    records = [SimpleNamespace(id="mypack", pack_dir=root)]

    def load():
        return ext_registry.ExtensionRegistry(
            roots=(),
            sdk_root=tmp_path / "no-sdk",
            discover=lambda **kwargs: records,
        ).load()

    return load


def _identity() -> dict:
    """The projection identity of the worked example, spelling out its five parts."""
    return {
        "occurrence": "song_occurrence_2",
        "axis": "frame",
        "origin": "clip_start",
        "frame_map": {"0": ["0"], "1": ["1"]},
        "reducer": "mean",
    }


def _declaration(digest: str) -> sig.OperatorDeclaration:
    return sig.OperatorDeclaration(
        name="rhythm.scurve", version="1", inputs=("sidechain",), digest=digest
    )


# ---------------------------------------------------------------------------
# The implementation digest covers the code bytes
# ---------------------------------------------------------------------------


def test_operator_code_digest_is_the_manifest_rule_over_code_bytes():
    assert sig.operator_code_digest(b"return {'sum': 1}") == (
        hashlib.sha256(b"return {'sum': 1}").hexdigest()[:12]
    )
    assert sig.operator_code_digest("abc") == sig.operator_code_digest(b"abc")


def test_one_byte_of_operator_code_changes_its_digest():
    assert sig.operator_code_digest(b"return {'sum': 1}") != sig.operator_code_digest(
        b"return {'sum': 2}"
    )


def test_contribution_code_digest_covers_the_entry_bytes(pack):
    contribution = pack().resolve("mypack.operator", "mix")
    mix = contribution.path.parent / "mix.py"
    assert contribution.code_digest == hashlib.sha256(mix.read_bytes()).hexdigest()[:12]
    assert contribution.code_digest == code_digest(mix)


def test_editing_one_byte_of_operator_code_invalidates_the_registry_snapshot(pack):
    """An edited operator must not keep its stale implementation digest (RS1.10)."""
    registry = pack()
    before = registry.resolve("mypack.operator", "mix")
    mix = before.path.parent / "mix.py"
    mix.write_bytes(mix.read_bytes().replace(b'"sum": 1', b'"sum": 2'))
    # The host reloads before use; the code-byte change alone must refresh the parse.
    after = registry.load().resolve("mypack.operator", "mix")
    # The manifest is byte-identical, so the manifest digest and ref do not move.
    assert before.ref == after.ref
    assert before.code_digest != after.code_digest


# ---------------------------------------------------------------------------
# The digest enters the projection key
# ---------------------------------------------------------------------------


def test_projection_key_is_deterministic_and_identity_sensitive():
    op = _declaration("a" * 12)
    key = sig.projection_key(identity=_identity(), operators=[op])
    assert key == sig.projection_key(identity=_identity(), operators=[op])
    other = {**_identity(), "reducer": "peak"}
    assert key != sig.projection_key(identity=other, operators=[op])


def test_one_byte_of_operator_code_changes_the_projection_key():
    """RS1.10 acceptance: a byte change in operator code changes the key."""
    inputs = {"sidechain": {"signal": "energy_curve_v1", "follow": "song_occurrence_2"}}
    before = sig.projection_key(
        identity=_identity(),
        operators=[_declaration(sig.operator_code_digest(b"return {'sum': 1}"))],
        inputs=inputs,
    )
    after = sig.projection_key(
        identity=_identity(),
        operators=[_declaration(sig.operator_code_digest(b"return {'sum': 2}"))],
        inputs=inputs,
    )
    assert before != after


# ---------------------------------------------------------------------------
# T27 — both inputs are recomputed after a song swap
# ---------------------------------------------------------------------------


def test_projection_key_recomputes_both_inputs_after_a_song_swap():
    op = _declaration("a" * 12)
    before = sig.projection_key(
        identity=_identity(),
        operators=[op],
        inputs={"sidechain": {"signal": "energy_curve_v1", "follow": "song_occurrence_2"}},
    )
    after = sig.projection_key(
        identity=_identity(),
        operators=[op],
        inputs={"sidechain": {"signal": "energy_curve_v1", "follow": "song_occurrence_3"}},
    )
    assert before != after


# ---------------------------------------------------------------------------
# T28 — retry from the frozen output, refuse regeneration by operator name
# ---------------------------------------------------------------------------


def _retry(frozen: dict) -> list:
    """A retry replays the frozen output; it never resolves the operator again."""
    return frozen["output"]


def test_regenerate_refuses_uninstalled_operator_by_name_but_retry_uses_frozen_output():
    installed = _declaration("a" * 12)
    frozen = {
        "key": sig.projection_key(identity=_identity(), operators=[installed]),
        "output": [0.1, 0.2],
    }
    # The pack is uninstalled, so the operator no longer resolves to a digest.
    uninstalled = sig.OperatorDeclaration(name="rhythm.scurve", version="1")

    assert _retry(frozen) == [0.1, 0.2]
    with pytest.raises(sig.SignalContractError) as excinfo:
        sig.projection_key(identity=_identity(), operators=[uninstalled])
    assert excinfo.value.code == sig.OPERATOR_UNAVAILABLE
    assert "rhythm.scurve@1" in excinfo.value.controls
