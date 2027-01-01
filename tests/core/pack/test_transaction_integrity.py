"""PK-9: the two transaction integrity cases no retained ref proves.

Uses the ``repo`` and ``packs_root`` fixtures of ``test_transaction.py``.
"""
from __future__ import annotations

import json
import subprocess
import sys
import time
from pathlib import Path
from types import SimpleNamespace

import pytest

from astrid.core.pack.identity import pack_digest, read_pin
from astrid.core.pack.install import PackInstallError, resolve_bundle
from astrid.core.pack.transaction import (
    install_bundle, install_group, read_group, read_retired_group, rollback_group,
)
from tests.core.pack.test_bundle_sources import Bundle
from tests.core.pack.test_transaction import (  # noqa: F401  (pytest fixtures)
    GROUP, Repository, accepted_refresh, install, packs_root, repo, tree_bytes,
)


def _pack_bytes(root: Path) -> dict[str, dict[str, bytes]]:
    snapshot = read_group(root)
    # PIN and .build/definitions.json (which records the source commit) change with a pin-only exchange.
    return {pack_id: {name: data for name, data in tree_bytes(path).items()
                      if name not in {"PIN", ".build/definitions.json"}}
            for pack_id, path in snapshot.paths.items()}


def _pins(root: Path) -> dict[str, bytes]:
    return {pack_id: (path / "PIN").read_bytes() for pack_id, path in read_group(root).paths.items()}


def read_pin_bytes_digest(raw: bytes) -> str:
    import json
    return json.loads(raw)["digest"]


def _commit_outside_packs(repo: Repository) -> str:
    (repo.work / "README.md").write_text("only the repository changed\n", encoding="utf-8")
    return repo.publish()


def test_pin_only_exchange_keeps_pack_bytes(repo: Repository, packs_root: Path) -> None:
    install(repo, packs_root, refresh=accepted_refresh)
    old_bytes, old_pins = _pack_bytes(packs_root), _pins(packs_root)
    old_tree = tree_bytes(packs_root)
    new_commit = _commit_outside_packs(repo)

    update = install_group(source=repo.bare, revision=new_commit, packs=GROUP, packs_root=packs_root,
                           python_packages={}, intent="update", refresh=accepted_refresh)
    # Only the PIN changed: every other byte is identical and the PIN names the new commit.
    assert _pack_bytes(packs_root) == old_bytes
    for pack_id, path in read_group(packs_root).paths.items():
        pin = read_pin(path / "PIN")
        assert pin["commit"] == new_commit and pin["digest"] == pack_digest(path)
        assert pin["digest"] == read_pin_bytes_digest(old_pins[pack_id])
    # The old generation is retained intact.
    retired = read_retired_group(packs_root=packs_root, transaction_id=update.transaction_id)
    assert {pack_id: (path / "PIN").read_bytes() for pack_id, path in retired.paths.items()} == old_pins
    assert tree_bytes(update.retired_root) == old_tree

    rollback_group(packs_root=packs_root, pack_ids=tuple(GROUP), refresh=accepted_refresh)
    assert _pins(packs_root) == old_pins
    assert _pack_bytes(packs_root) == old_bytes


def test_equal_byte_exchange_is_a_no_op_update(repo: Repository, packs_root: Path) -> None:
    first = install(repo, packs_root, refresh=accepted_refresh)
    before_tree = tree_bytes(packs_root)
    before = read_group(packs_root)

    result = install_group(source=repo.bare, revision=repo.commit, packs=GROUP, packs_root=packs_root,
                           python_packages={}, intent="update", refresh=accepted_refresh)
    after = read_group(packs_root)
    assert (after.transaction_id, after.revision) == (before.transaction_id, before.revision) == (
        first.transaction_id, first.revision)
    assert result.transaction_id == first.transaction_id
    assert tree_bytes(packs_root) == before_tree


# --- One attempt-bound companion confirmation, driven through the real group transaction. ---
#
# The host offers ``nkd`` and ``dials``. Each case commits (or fails to commit) the one
# confirmation ``ATTEMPT`` and reads back what survives in the collection: the group record,
# its attempt evidence and the retired generations. A retry is never read from memory.

ATTEMPT = "companion-attempt-1"
_ASIDE = ".astrid-retired"


@pytest.fixture
def offer(tmp_path: Path) -> SimpleNamespace:
    bundle = Bundle(tmp_path / "bundle")
    layout = resolve_bundle(bundle.bare, revision=bundle.commit)
    root = tmp_path / "home/Astrid/packs"
    # Only the host exists; the first release has chosen nothing about its companions.
    first = install_bundle(source=bundle.bare, revision=bundle.commit, packs_root=root,
                           pack_ids=(), python_packages={})
    return SimpleNamespace(bundle=bundle, layout=layout, root=root, first=first, approved=_approved(bundle, layout))


def _approved(bundle: Bundle, layout) -> dict:
    return {child: {"repo": str(bundle.bare), "commit": bundle.commit, "digest_rule": "pack-tree-v1",
                    "digest": layout.digests[child]} for child in ("nkd", "dials")}


def _choice(offer: SimpleNamespace, attempt: str = ATTEMPT, confirmed=("nkd",), declined=("dials",), **extra) -> dict:
    return {"attempt_id": attempt, "revision": offer.bundle.commit,
            "confirmed": {child: offer.layout.digests[child] for child in confirmed},
            "declined": {child: offer.layout.digests[child] for child in declined}, **extra}


def _decide(offer: SimpleNamespace, companions: dict, **options):
    return install_bundle(source=offer.bundle.bare, revision=offer.bundle.commit, packs_root=offer.root,
                          pack_ids=(), python_packages={}, approved_pins=offer.approved,
                          companions=companions, **options)


def _attempts(root: Path) -> dict:
    """The committed attempt evidence, wherever the group record keeps it."""
    state = json.loads((root / ".group.json").read_bytes())
    sidecar = root / ".group-attempts.json"
    return state.get("attempts") or (json.loads(sidecar.read_bytes())["attempts"] if sidecar.exists() else {})


def _custody(root: Path) -> dict[str, bytes]:
    """Every byte of the collection and of the generations retained beside it."""
    return {**{"live/" + k: v for k, v in tree_bytes(root).items()},
            **{"retired/" + k: v for k, v in tree_bytes(root.parent / _ASIDE).items() if not k.endswith(".lock")}}


def _fail_at(phase: str):
    def boundary(seen: str) -> None:
        if seen == phase:
            raise RuntimeError("interrupted at " + phase)
    return boundary


@pytest.mark.parametrize("phase", ["preparing", "validated", "built", "prepared", "before_swap"])
def test_a_failure_before_publication_records_no_attempt_and_the_retry_commits(offer, phase):
    before = _custody(offer.root)
    with pytest.raises(RuntimeError, match=phase):
        _decide(offer, _choice(offer), boundary=_fail_at(phase))
    # Nothing of the attempt survives: no attempt, no tombstone, no companion, no stray generation.
    assert _custody(offer.root) == before
    assert not _attempts(offer.root) and read_group(offer.root).removals == ()

    committed = _decide(offer, _choice(offer))
    assert not committed.replayed and committed.revision == offer.first.revision + 1
    assert set(read_group(offer.root).paths) == {"steerable_motion", "nkd"}
    assert read_group(offer.root).removals == ("dials",)
    assert set(_attempts(offer.root)) == {ATTEMPT}


@pytest.mark.parametrize("phase", ["swapped", "durable", "before_refresh"])
def test_a_failure_after_publication_is_replayed_by_the_retry_without_a_second_commit(offer, phase):
    with pytest.raises(RuntimeError, match=phase):
        _decide(offer, _choice(offer), boundary=_fail_at(phase))
    # The publication is final even though its caller never saw the result.
    published = read_group(offer.root)
    assert published.revision == offer.first.revision + 1 and published.removals == ("dials",)
    record = _attempts(offer.root)[ATTEMPT]
    assert (record["transaction_id"], record["revision"]) == (published.transaction_id, published.revision)
    assert (record["result"]["confirmed"], record["result"]["declined"]) == (["nkd"], ["dials"])
    stable = _custody(offer.root)

    retry = _decide(offer, _choice(offer))
    assert retry.replayed and (retry.transaction_id, retry.revision) == (published.transaction_id, published.revision)
    assert _custody(offer.root) == stable


_FRESH_PROCESS = """
import json, sys, time
from pathlib import Path
from astrid.core.pack.install import PackInstallError
from astrid.core.pack.transaction import install_bundle

request = json.loads(sys.argv[1])

def boundary(phase):
    if phase == request.get("hold_at"):
        Path(request["marker"]).write_text(phase)
        time.sleep(request["hold"])

try:
    result = install_bundle(source=request["source"], revision=request["revision"], packs_root=request["root"],
                            pack_ids=(), python_packages={}, approved_pins=request["approved"],
                            companions=request["companions"], boundary=boundary)
    print(json.dumps({"transaction_id": result.transaction_id, "revision": result.revision,
                      "replayed": result.replayed}))
except PackInstallError as exc:
    print(json.dumps({"error": exc.code}))
"""


def _process(offer: SimpleNamespace, companions: dict, **extra) -> subprocess.Popen:
    request = {"source": str(offer.bundle.bare), "revision": offer.bundle.commit, "root": str(offer.root),
               "approved": offer.approved, "companions": companions, **extra}
    return subprocess.Popen([sys.executable, "-B", "-c", _FRESH_PROCESS, json.dumps(request)],
                            stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)


def _outcome(process: subprocess.Popen) -> dict:
    out, err = process.communicate(timeout=180)
    assert process.returncode == 0, err
    return json.loads(out)


def test_a_fresh_process_replays_the_attempt_and_refuses_changed_input(offer):
    committed = _decide(offer, _choice(offer))
    stable = _custody(offer.root)

    # A restart replays the identical request from the committed evidence alone.
    again = _outcome(_process(offer, _choice(offer)))
    assert again == {"transaction_id": committed.transaction_id, "revision": committed.revision, "replayed": True}

    # The same attempt ID with a different decision is a conflict, never a second publication.
    swapped = _choice(offer, confirmed=("dials",), declined=("nkd",))
    assert _outcome(_process(offer, swapped)) == {"error": "attempt_conflict"}
    # A changed released payload (new commit, new digest) is changed input as well.
    offer.bundle.write_child("nkd", "nkd v2\n")
    offer.bundle.publish()
    moved = resolve_bundle(offer.bundle.bare, revision=offer.bundle.commit)
    request = {"source": str(offer.bundle.bare), "revision": offer.bundle.commit, "root": str(offer.root),
               "approved": _approved(offer.bundle, moved),
               "companions": {"attempt_id": ATTEMPT, "revision": offer.bundle.commit,
                              "confirmed": {"nkd": moved.digests["nkd"]}, "declined": {"dials": moved.digests["dials"]}}}
    changed = subprocess.run([sys.executable, "-B", "-c", _FRESH_PROCESS, json.dumps(request)],
                             capture_output=True, text=True, timeout=180)
    assert changed.returncode == 0, changed.stderr
    assert json.loads(changed.stdout) == {"error": "attempt_conflict"}
    assert _custody(offer.root) == stable
    assert read_group(offer.root).revision == committed.revision


def test_racing_confirmations_publish_once_and_every_other_answer_is_exact(offer, tmp_path):
    marker = tmp_path / "winner-holds-custody"
    winner = _process(offer, _choice(offer), hold_at="before_swap", marker=str(marker), hold=8)
    deadline = time.monotonic() + 120
    while not marker.exists():
        assert winner.poll() is None and time.monotonic() < deadline, "the first confirmation never reached publication"
        time.sleep(0.05)
    # Everything below starts while the winner still holds exclusive custody of the collection.
    identical = _process(offer, _choice(offer))
    changed = _process(offer, _choice(offer, confirmed=("dials",), declined=("nkd",)))
    another_attempt = _process(offer, _choice(offer, attempt="companion-attempt-2"))
    won = _outcome(winner)
    assert won["replayed"] is False and won["revision"] == offer.first.revision + 1
    assert _outcome(identical) == {**won, "replayed": True}
    assert _outcome(changed) == {"error": "attempt_conflict"}
    # The offer is spent: a second attempt cannot decide it again, and records nothing.
    assert _outcome(another_attempt) == {"error": "invalid_request"}

    published = read_group(offer.root)
    assert (published.transaction_id, published.revision) == (won["transaction_id"], won["revision"])
    assert set(published.paths) == {"steerable_motion", "nkd"} and published.removals == ("dials",)
    assert set(_attempts(offer.root)) == {ATTEMPT}


def test_simultaneous_identical_confirmations_commit_exactly_once(offer):
    processes = [_process(offer, _choice(offer)) for _ in range(3)]
    outcomes = [_outcome(process) for process in processes]
    assert sorted(outcome["replayed"] for outcome in outcomes) == [False, True, True]
    assert len({outcome["transaction_id"] for outcome in outcomes}) == 1
    assert read_group(offer.root).revision == offer.first.revision + 1
    assert set(_attempts(offer.root)) == {ATTEMPT}


def test_user_pins_are_independent_of_a_companion_decision_its_update_and_its_rollback(offer):
    # The user installed dials themself: it is no companion to confirm or decline.
    install_group(source=offer.bundle.bare, revision=offer.bundle.commit, packs=offer.layout.roots(("dials",)),
                  bundle=offer.layout, packs_root=offer.root, python_packages={}, origin="user")
    user = tree_bytes(offer.root / "dials")
    commit, decision = offer.bundle.commit, _choice(offer, declined=())
    assert read_pin(offer.root / "dials/PIN")["origin"] == "user"
    before = read_group(offer.root)

    with pytest.raises(PackInstallError) as unoffered:
        _decide(offer, _choice(offer))  # also declines dials
    assert unoffered.value.code == "invalid_request"
    assert read_group(offer.root).transaction_id == before.transaction_id and not _attempts(offer.root)

    decided = _decide(offer, decision)
    assert set(read_group(offer.root).paths) == {"steerable_motion", "nkd", "dials"}
    assert read_group(offer.root).removals == ()
    assert tree_bytes(offer.root / "dials") == user

    offer.bundle.write_child("nkd", "nkd v2\n")
    offer.bundle.publish()
    updated = resolve_bundle(offer.bundle.bare, revision=offer.bundle.commit)
    receipts = []
    changed = install_group(source=offer.bundle.bare, revision=offer.bundle.commit, packs=updated.roots(("nkd",)),
                            bundle=updated, packs_root=offer.root, python_packages={}, intent="update",
                            on_prepared=receipts.append)
    assert (offer.root / "nkd/payload.txt").read_text() == "nkd v2\n"
    assert tree_bytes(offer.root / "dials") == user and read_pin(offer.root / "dials/PIN")["origin"] == "user"

    record, = receipts
    rollback_group(packs_root=offer.root, transaction_id=changed.transaction_id, pack_ids=record["pack_ids"],
                   expected_pins=record["pins"], expected_previous=(decided.transaction_id, decided.revision))
    assert (offer.root / "nkd/payload.txt").read_text() == "nkd payload\n"
    assert tree_bytes(offer.root / "dials") == user and read_pin(offer.root / "dials/PIN")["origin"] == "user"
    # The decision's evidence outlives the update and its rollback: the identical retry still replays it.
    assert _attempts(offer.root)[ATTEMPT]["transaction_id"] == decided.transaction_id
    stable = _custody(offer.root)
    replay = install_bundle(source=offer.bundle.bare, revision=commit, packs_root=offer.root,
                            pack_ids=(), python_packages={}, approved_pins=offer.approved, companions=decision)
    assert replay.replayed and replay.transaction_id == decided.transaction_id
    assert _custody(offer.root) == stable
