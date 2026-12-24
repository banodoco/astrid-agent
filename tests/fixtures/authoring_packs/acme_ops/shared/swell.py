"""A multi-input pure operator, written from the published guide alone.

It takes two named inputs, ``primary`` and ``sidechain``, does no I/O and uses
no randomness, so it is a legal ``operator`` extension point. Its declaration
lives in this pack's ``pack.yaml`` (``extensions.operator.operators``), which is
the surface agent discovery reads; the code below is the pure implementation
the host binds to it.

The bodies are pure Python with no Astrid import, so the pack installs under the
pack import policy without an exemption. (The ``@operator`` decorator in the
authoring SDK declares the same thing for local use, but the SDK module is not
yet reachable from pack code — see ``docs/packs/authoring-signals.md``.)
"""

from __future__ import annotations

from collections.abc import Sequence


def swell(primary: Sequence[float], sidechain: Sequence[float]) -> list[float]:
    """Return ``primary`` ducked by the sidechain, one output per primary sample.

    Every input is a full typed signal reference resolved by the caller before
    this runs, so after a song swap the auxiliary ``sidechain`` is the *current*
    source rather than a stale grid.
    """
    return [round(p * (1.0 - s) + s, 6) for p, s in zip(primary, sidechain, strict=False)]
