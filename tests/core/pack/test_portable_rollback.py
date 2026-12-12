"""Plan 47 IP3A: the installed action follows only published generations."""
from __future__ import annotations

import hashlib
import json
import sys
from pathlib import Path

import pytest
from PIL import Image

from astrid.core.execution.generic_host import GenericPackHost
from astrid.core.foundation.paths import PACKAGE_ROOT
from astrid.core.pack.identity import pack_digest, read_pin
from astrid.core.pack.transaction import read_group, rollback_group
from tests.core.extensions.test_portable_install import (  # noqa: F401 (pytest fixtures)
    install_origin, installed_baseline, packs_root,
)
from tests.core.pack.test_transaction import accepted_refresh, tree_bytes

ALPHA = "portable_alpha"
BETA = "portable_beta"
ACTION = "portable_alpha.make_card"
V1 = (30, 130, 140)
V2 = (200, 80, 40)


def _make_card(root: Path, attempt: Path, source_digest: str, rgb: tuple[int, int, int]) -> str:
    host = GenericPackHost(pack_roots=[PACKAGE_ROOT / "packs", root])
    # Single-action admission performs scoped discovery. Global registration
    # applies the bundled capability matrix to an entire host instead.
    definition, admission = host.admit("executor", ACTION)
    records = host.capabilities
    assert records[ACTION].source_root == (root / ALPHA).resolve()
    assert records[ACTION].source_digest == source_digest
    assert records["portable_beta.make_strip"].source_root == (root / BETA).resolve()
    assert admission["source_digest"] == source_digest

    output = attempt / "outputs"
    result = host.invoke_capability(
        capability_kind="executor", capability_id=ACTION, attempt=attempt,
        definition=definition, admission=admission,
        request={"inputs": {}, "out": str(output), "python_exec": sys.executable,
                 "invocation": "runtime", "project": "portable", "project_was_auto_resolved": True},
    )
    assert result.ok, result
    assert result.payload["action_result"] == {"image": "card.png"}
    card = output / "card.png"
    with Image.open(card) as image:
        assert image.format == "PNG" and image.mode == "RGB"
        assert image.size == (64, 64)
        assert image.tobytes() == bytes(rgb) * 64 * 64
    digest = hashlib.sha256(card.read_bytes()).hexdigest()
    receipt = json.loads((output / "manifest.json").read_text(encoding="utf-8"))
    assert receipt["outputs"][0]["content_hash"] == f"sha256:{digest}"
    return digest


@pytest.mark.timeout(600)
def test_installed_action_follows_interrupted_update_and_rollback(
        installed_baseline, tmp_path, monkeypatch):
    monkeypatch.delenv("ASTRID_PACKS_PATH", raising=False)
    root = installed_baseline["root"]
    alpha = installed_baseline["origins"][ALPHA]
    initial = read_group(root)
    beta = tree_bytes(initial.paths[BETA])
    prior_media = {}

    def check(stage, transaction, commit, digest, rgb):
        active = read_group(root)
        assert active.transaction_id
        assert (active.transaction_id, active.revision) == (
            transaction.transaction_id, transaction.revision)
        assert set(active.paths) == {ALPHA, BETA}
        pin = read_pin(active.paths[ALPHA] / "PIN")
        assert active.pins[ALPHA] == pin
        assert active.pins[BETA] == initial.pins[BETA]
        assert pin["commit"] == commit
        assert pin["digest"] == digest == pack_digest(active.paths[ALPHA])
        attempt = tmp_path / stage
        image_hash = _make_card(root, attempt, digest, rgb)
        assert tree_bytes(active.paths[BETA]) == beta
        for path, expected in prior_media.items():
            assert hashlib.sha256(path.read_bytes()).hexdigest() == expected
        prior_media[attempt / "outputs/card.png"] = image_hash
        return image_hash

    v1_commit, v1_digest = alpha.commit, alpha.digest()
    first = check("initial", initial, v1_commit, v1_digest, V1)

    # Publish only a color change in IP1's temporary Git origin.
    script = alpha.dir / "actions/make_card.py"
    source = script.read_text(encoding="utf-8")
    assert source.count(str(V1)) == 1
    script.write_text(source.replace(str(V1), str(V2)), encoding="utf-8")
    v2_commit, v2_digest = alpha.publish(), alpha.digest()
    assert v2_digest != v1_digest

    def interrupt(phase):
        if phase == "before_swap":
            raise RuntimeError("interrupted before publication")

    prepared = []
    with pytest.raises(RuntimeError, match="interrupted before publication"):
        install_origin(alpha, root, intent="update", boundary=interrupt,
                       on_prepared=prepared.append, refresh=accepted_refresh)
    staged, = prepared
    assert staged["transaction_id"] and staged["transaction_id"] != initial.transaction_id
    assert staged["previous_transaction_id"] == initial.transaction_id
    assert staged["pins"][ALPHA]["commit"] == v2_commit
    assert staged["pins"][ALPHA]["digest"] == v2_digest
    assert check("interrupted", initial, v1_commit, v1_digest, V1) == first

    update = install_origin(alpha, root, intent="update", refresh=accepted_refresh)
    assert update.revision == initial.revision + 1
    assert update.changed_ids == (ALPHA,)
    assert update.transaction_id not in {initial.transaction_id, staged["transaction_id"]}
    assert check("updated", update, v2_commit, v2_digest, V2) != first

    rollback = rollback_group(packs_root=root, pack_ids=(ALPHA,),
                              transaction_id=update.transaction_id, refresh=accepted_refresh)
    assert rollback.revision == update.revision + 1
    assert rollback.changed_ids == (ALPHA,)
    assert rollback.transaction_id not in {
        initial.transaction_id, staged["transaction_id"], update.transaction_id}
    assert check("restored", rollback, v1_commit, v1_digest, V1) == first
