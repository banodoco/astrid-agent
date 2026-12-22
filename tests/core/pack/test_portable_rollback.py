"""Plan 47 IP3: the installed action follows only published generations, and
upgrade, disable, removal and rollback each refuse or restore exactly."""
from __future__ import annotations

import hashlib
import json
import subprocess
import sys
import textwrap
import time
from pathlib import Path

import pytest
from PIL import Image

from astrid.core.execution.generic_host import GenericPackHost
from astrid.core.execution.host_errors import HostError
from astrid.core.foundation.paths import PACKAGE_ROOT
from astrid.core.pack.identity import pack_digest, read_pin
from astrid.core.pack.transaction import (
    install_group, read_group, read_retired_group, rollback_group,
)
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

    # The committed activation retired the complete pre-interruption generation,
    # so nothing was partially published and a job bound to it keeps its bytes.
    retired = read_retired_group(packs_root=root, transaction_id=update.transaction_id)
    assert retired.transaction_id == initial.transaction_id
    assert read_pin(retired.paths[ALPHA] / "PIN")["commit"] == v1_commit
    assert pack_digest(retired.paths[ALPHA]) == v1_digest
    assert tree_bytes(retired.paths[BETA]) == beta

    rollback = rollback_group(packs_root=root, pack_ids=(ALPHA,),
                              transaction_id=update.transaction_id, refresh=accepted_refresh)
    assert rollback.revision == update.revision + 1
    assert rollback.changed_ids == (ALPHA,)
    assert rollback.transaction_id not in {
        initial.transaction_id, staged["transaction_id"], update.transaction_id}
    assert check("restored", rollback, v1_commit, v1_digest, V1) == first


def _wait_for(path: Path, *, timeout: float = 120.0) -> None:
    """Wait for a rendezvous file a concurrent job writes."""
    deadline = time.monotonic() + timeout
    while not path.exists():
        if time.monotonic() > deadline:
            raise AssertionError(f"timed out waiting for {path}")
        time.sleep(0.02)


# One independently admitted job that stays live across activation and recovery.
# It admits once, then runs the same captured definition/admission at each
# rendezvous the caller opens, so a rebind or a partial generation is visible.
JOB = textwrap.dedent("""
    import hashlib, json, sys, time
    from pathlib import Path

    from astrid.core.execution.generic_host import GenericPackHost
    from astrid.core.execution.host_errors import HostError
    from astrid.core.foundation.paths import PACKAGE_ROOT

    root, control, results = sys.argv[1:]
    control = Path(control)

    def wait(name):
        marker = control / name
        while not marker.exists():
            time.sleep(0.02)

    host = GenericPackHost(pack_roots=[PACKAGE_ROOT / "packs", Path(root)])
    definition, admission = host.admit("executor", "portable_alpha.make_card")
    (control / "ready").write_text(admission["source_digest"], encoding="utf-8")

    outcomes = []
    for step in ("during", "restored"):
        wait(step + ".go")
        attempt = control / step
        output = attempt / "outputs"
        try:
            result = host.invoke_capability(
                capability_kind="executor", capability_id="portable_alpha.make_card",
                attempt=attempt, definition=definition, admission=admission,
                request={"inputs": {}, "out": str(output), "python_exec": sys.executable,
                         "invocation": "runtime", "project": "portable",
                         "project_was_auto_resolved": True},
            )
        except HostError as exc:
            outcomes.append({"step": step, "refused": str(exc)})
        else:
            card = output / "card.png"
            outcomes.append({"step": step, "ran": hashlib.sha256(card.read_bytes()).hexdigest(),
                             "image": result.payload["action_result"]["image"]})
        (control / (step + ".done")).write_text("", encoding="utf-8")
    Path(results).write_text(json.dumps(outcomes), encoding="utf-8")
""")


@pytest.mark.timeout(600)
def test_job_live_across_activation_is_refused_then_restored_after_rollback(
        installed_baseline, tmp_path, monkeypatch):
    """A job admitted before activation is never rebound to the new generation:
    its own generation is complete, it refuses while v2 is live and it produces
    the exact v1 output again once the committed rollback restores v1."""
    monkeypatch.delenv("ASTRID_PACKS_PATH", raising=False)
    root = installed_baseline["root"]
    alpha = installed_baseline["origins"][ALPHA]
    initial = read_group(root)
    v1_commit, v1_digest = alpha.commit, alpha.digest()
    assert initial.pins[ALPHA]["commit"] == v1_commit
    first = _make_card(root, tmp_path / "before", v1_digest, V1)

    control = tmp_path / "control"
    control.mkdir()
    outcomes_file = control / "outcomes.json"
    job = tmp_path / "job.py"
    job.write_text(JOB, encoding="utf-8")
    child = subprocess.Popen(
        [sys.executable, str(job), str(root), str(control), str(outcomes_file)],
        stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True,
    )
    try:
        _wait_for(control / "ready")
        assert (control / "ready").read_text(encoding="utf-8") == v1_digest

        script = alpha.dir / "actions/make_card.py"
        source = script.read_text(encoding="utf-8")
        assert source.count(str(V1)) == 1
        script.write_text(source.replace(str(V1), str(V2)), encoding="utf-8")
        v2_commit, v2_digest = alpha.publish(), alpha.digest()
        assert v2_digest != v1_digest
        update = install_origin(alpha, root, intent="update", refresh=accepted_refresh)
        assert update.transaction_id != initial.transaction_id

        (control / "during.go").write_text("", encoding="utf-8")
        _wait_for(control / "during.done")
        assert read_group(root).pins[ALPHA]["commit"] == v2_commit

        rollback = rollback_group(packs_root=root, pack_ids=(ALPHA,),
                                  transaction_id=update.transaction_id, refresh=accepted_refresh)
        assert rollback.transaction_id != update.transaction_id
        (control / "restored.go").write_text("", encoding="utf-8")
        output, _ = child.communicate(timeout=300)
        assert child.returncode == 0, output
    finally:
        if child.poll() is None:
            child.kill()
            child.wait(timeout=30)

    during, restored = json.loads(outcomes_file.read_text(encoding="utf-8"))
    assert during["step"] == "during"
    # Replaced live bytes refuse the live job instead of rebinding it to v2; the
    # refusal is at admission, before the job can be executed or billed.
    assert "source digest changed" in during["refused"]
    assert restored == {"step": "restored", "ran": first, "image": "card.png"}


@pytest.mark.timeout(600)
def test_removal_disables_action_preserving_media_and_re_add_restores_it(
        installed_baseline, tmp_path, monkeypatch):
    """Removal is its own transition: the collection loses exactly one pack, its
    action refuses before any execution, prior media is untouched, and an
    explicit re-add restores the identical tree."""
    monkeypatch.delenv("ASTRID_PACKS_PATH", raising=False)
    root = installed_baseline["root"]
    alpha = installed_baseline["origins"][ALPHA]
    initial = read_group(root)
    beta_bytes = tree_bytes(initial.paths[BETA])
    beta_pin = initial.pins[BETA]
    v1_commit, v1_digest = alpha.commit, alpha.digest()
    first = _make_card(root, tmp_path / "before", v1_digest, V1)
    media = tmp_path / "before/outputs/card.png"

    removal = install_group(source=".", packs={}, packs_root=root, python_packages={},
                            remove=(ALPHA,), refresh=accepted_refresh)
    after = read_group(root)
    assert (after.transaction_id, after.revision) == (removal.transaction_id, removal.revision)
    assert removal.changed_ids == (ALPHA,)
    assert set(after.paths) == {BETA}
    assert after.removals == (ALPHA,)
    assert not (root / ALPHA).exists()
    assert after.pins[BETA] == beta_pin
    assert tree_bytes(after.paths[BETA]) == beta_bytes
    assert hashlib.sha256(media.read_bytes()).hexdigest() == first

    # The removed pack is disabled: discovery no longer offers its action and
    # admission refuses, so nothing falls back to another implementation.
    host = GenericPackHost(pack_roots=[PACKAGE_ROOT / "packs", root])
    assert ACTION not in {record.id for record in host.discover()}
    with pytest.raises(HostError, match="capability not discovered"):
        host.admit("executor", ACTION)

    restored = install_origin(alpha, root, intent="explicit", refresh=accepted_refresh)
    assert restored.transaction_id not in {initial.transaction_id, removal.transaction_id}
    snapshot = read_group(root)
    assert snapshot.removals == ()
    assert set(snapshot.paths) == {ALPHA, BETA}
    pin = read_pin(snapshot.paths[ALPHA] / "PIN")
    assert pin["commit"] == v1_commit and pin["digest"] == v1_digest
    assert pack_digest(snapshot.paths[ALPHA]) == v1_digest
    assert tree_bytes(snapshot.paths[BETA]) == beta_bytes
    assert _make_card(root, tmp_path / "after", v1_digest, V1) == first
