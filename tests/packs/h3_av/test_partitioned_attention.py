"""OH3-3 one-control share partitions. No GPU or model."""
from itertools import permutations
from math import inf, log

import pytest

from astrid.packs.h3_av.shared.attention_broker import AttentionTerm, PackedLayout, compose, plan_attention


def _part(rows, amount, **kwargs):
    return AttentionTerm("control", "share", rows, amount, partitioned=True, **kwargs)


def test_two_gains_share_a_baseline_only_on_explicit_opt_in():
    layout = PackedLayout(3)
    logits = (0.0, 0.0, 0.0)
    # Independent redistributions put some of the second group's freed mass
    # back into the first. Keep that existing behavior for unmarked terms.
    separate = [AttentionTerm("control", "share", (0,), 0.65),
                AttentionTerm("control", "share", (1,), 0.30)]
    ordinary = compose(layout, separate, logits=logits)
    assert ordinary == pytest.approx((0.3143150684931507, 0.1175, 0.5681849315068493))
    # For one partition, both retained masses come directly from 1/3.
    retained = compose(layout, [_part((0,), 0.65), _part((1,), 0.30)], logits=logits)
    assert retained == pytest.approx((0.65 / 3, 0.30 / 3, 2.05 / 3))


def test_one_control_reduces_disjoint_groups_against_one_baseline():
    terms = [_part((0,), 0.65), _part((1,), 0.30), _part((2,), 0.45), _part((3,), 0.50)]
    for order in permutations(terms):
        actual = compose(PackedLayout(5), order, logits=[0.0] * 5)
        assert actual == pytest.approx((0.13, 0.06, 0.09, 0.10, 0.62))


def test_hard_masks_and_pulls_are_applied_before_joint_redistribution():
    terms = [_part((0, 3), 0.65), _part((1, 4), 0.30), AttentionTerm("push", "pull", (0,), log(2))]
    actual = compose(PackedLayout(5), terms, logits=[0.0] * 5, mask=(0, 0, 0, -inf, 0), excluded=(4,))
    assert actual == pytest.approx((0.325, 0.075, 0.60, 0.0, 0.0))


def test_no_free_group_renormalizes_only_held_mass():
    terms = [_part((0,), 0.65), _part((1,), 0.30)]
    assert compose(PackedLayout(2), terms, logits=[0, 0]) == pytest.approx((0.65 / 0.95, 0.30 / 0.95))
    with pytest.raises(ValueError, match="nothing to normalize"):
        compose(PackedLayout(2), terms, logits=[0, 0], excluded=(0, 1))


@pytest.mark.parametrize("competitor", [
    AttentionTerm("other", "share", (1,), 0.2),
    AttentionTerm("other", "share", (1,), 0.2, partitioned=True),
    AttentionTerm("control", "share", (1,), 0.2),
    _part((0,), 0.2),
    _part((), 0.2),
])
def test_mixed_empty_and_intersecting_shares_refuse_before_loading(competitor):
    with pytest.raises(ValueError):
        plan_attention(PackedLayout(2), [_part((0,), 0.65), competitor])


@pytest.mark.parametrize("amount", [-1.0, 1.0, 1.1, float("nan"), True])
def test_only_finite_reductions_may_join_a_partition(amount):
    with pytest.raises(ValueError):
        _part((0,), amount)


def test_partition_cannot_mutate_an_existing_pull_or_joint_group():
    with pytest.raises(ValueError):
        _part((0,), 0.65, joint="previous")
    with pytest.raises(ValueError):
        AttentionTerm("one", "pull", (0,), 0.2, partitioned=True)
    with pytest.raises(ValueError):
        AttentionTerm("one", "share", (0,), 0.2, partitioned=1)
