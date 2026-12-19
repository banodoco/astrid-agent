"""PK-8: an explicit confirmed subset admits exactly the staged companions.

A synthetic four-child bundle exercises all 16 subsets a caller may confirm
against the pure soft selector, binding the choice to the staged exact pins.
"""
from __future__ import annotations

import itertools

from astrid.core.pack.defaults import select_default_addons

_SOURCE = "https://example.invalid/fixture.git"
_REVISION = "1" * 40
_CHILDREN = ("child_a", "child_b", "child_c", "child_d")


def _manifest(pack_id, *addons):
    return {"id": pack_id, "default_addons": list(addons)}


def _pins(*pack_ids):
    return {
        pack_id: {
            "repo": _SOURCE, "commit": _REVISION,
            "digest_rule": "pack-tree-v1", "digest": f"{index:064x}",
        }
        for index, pack_id in enumerate(sorted(pack_ids), start=1)
    }


def _select(confirmed):
    hosts = {"bundle_host": _manifest("bundle_host", *_CHILDREN)}
    candidates = {child: _manifest(child) for child in _CHILDREN}
    pins = _pins(*candidates)
    return select_default_addons(
        requested=("bundle_host",), hosts=hosts, approved_pins=pins,
        staged={key: (manifest, pins[key]) for key, manifest in candidates.items()},
        source=_SOURCE, revision=_REVISION, origin="default", installed_origins={},
        confirmed=confirmed,
    )


def _subsets():
    for size in range(len(_CHILDREN) + 1):
        for combo in itertools.combinations(_CHILDREN, size):
            yield frozenset(combo)


def test_confirmed_subset_selects_exactly_the_admitted_companions():
    seen = set()
    for confirmed in _subsets():
        seen.add(confirmed)
        result = _select(confirmed)
        assert result.pack_ids == tuple(sorted(("bundle_host", *confirmed)))
        assert result.skipped == tuple(
            ("bundle_host", child, "declined")
            for child in _CHILDREN if child not in confirmed
        )
        assert result.soft_cycles == ()
    assert len(seen) == 16


def test_absent_confirmed_keeps_legacy_all_reachable_selection():
    result = _select(None)
    assert result.pack_ids == tuple(sorted(("bundle_host", *_CHILDREN)))
    assert result.skipped == ()
