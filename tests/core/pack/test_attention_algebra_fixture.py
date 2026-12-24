"""Disposable CPU fixture for the attention algebra — Plan 151 `E02` (finding RS1.5).

Test-only: the runtime broker belongs to `OH3-3`, and this file goes once the
broker carries its own analytical proof.

One softmax row, in the host-fixed order: hard exclusions on top of the existing
mask, then the summed pulls, then the one share, then a single normalization.
A ``pull`` adds its amount to the logits of its keys. A ``share`` follows RAMP's
pinned mass rule (``Steerable-Motion@6448b39b``,
``subpacks/ramp/ramp_paths.py::merge_weights``): below 1 its keys get ``gain * p``
of the mass, ``p`` being their mass after the pulls, and the other keys split the
rest in proportion; from 1 up it multiplies the weights of its keys. Selector
resolution is not modelled: terms arrive as key indices.
"""
from __future__ import annotations

from math import exp, inf, log

import pytest


def attend(logits, mask, excluded, terms):
    """``mask`` is additive (0 or -inf); ``terms`` are ``(verb, keys, amount)``."""
    pulls = [(keys, amount) for verb, keys, amount in terms if verb == 'pull']
    shares = [(keys, gain) for verb, keys, gain in terms if verb == 'share']
    assert len(pulls) + len(shares) == len(terms) and len(shares) <= 1
    weights = [0.0 if key in excluded else
               exp(logit + mask[key] + sum(amount for keys, amount in pulls if key in keys))
               for key, logit in enumerate(logits)]
    for keys, gain in shares:
        held = sum(w for key, w in enumerate(weights) if key in keys)
        rest = sum(w for key, w in enumerate(weights) if key not in keys)
        if rest:  # with no other live key there is no mass to move
            other = (held + rest - gain * held) / rest if gain < 1 else 1.0
            weights = [w * (gain if key in keys else other) for key, w in enumerate(weights)]
    total = sum(weights)
    return [w / total for w in weights]


# Unnormalized weights [1, 2, 1, 4, 5]. Key 3 is hard-excluded and key 4 is
# already masked, although a term below names each of them.
LOGITS = (0.0, log(2), 0.0, log(4), log(5))
MASK = (0.0, 0.0, 0.0, 0.0, -inf)
EXCLUDED = frozenset({3})

SHARE = ('share', {1, 3}, 0.5)
PULL_A = ('pull', {0, 1, 3}, log(2))
PULL_B = ('pull', {1, 2, 4}, log(3))


@pytest.mark.parametrize('order', [1, -1], ids=['declared', 'reversed'])
@pytest.mark.parametrize('terms,expected', [
    # Pulls give [2, 12, 3], total 17. The share keeps half of key 1's 12/17;
    # keys 0 and 2 split the other 11/17 as 2:3. Sharing before pulling would
    # give [2/9, 4/9, 1/3] instead.
    pytest.param([SHARE, PULL_A, PULL_B], [22 / 85, 30 / 85, 33 / 85], id='overlapping-spans'),
    # A gain above 1 doubles key 1's weight: [2, 24, 3].
    pytest.param([('share', {1, 3}, 2.0), PULL_A, PULL_B], [2 / 29, 24 / 29, 3 / 29],
                 id='share-above-one'),
    # Zero pulls leave [1, 2, 1]; the share halves key 1's 1/2.
    pytest.param([SHARE, ('pull', PULL_A[1], 0.0), ('pull', PULL_B[1], 0.0)], [3 / 8, 1 / 4, 3 / 8],
                 id='zero-pulls'),
    # A zero share empties its keys; keys 0 and 2 keep their 2:3.
    pytest.param([('share', {1, 3}, 0.0), PULL_A, PULL_B], [2 / 5, 0.0, 3 / 5], id='zero-share'),
])
def test_the_fixed_order_matches_the_hand_derived_row(terms, expected, order):
    row = attend(LOGITS, MASK, EXCLUDED, terms[::order])
    assert row[:3] == pytest.approx(expected)
    assert row[3:] == [0.0, 0.0]  # hard exclusion and existing mask both hold
