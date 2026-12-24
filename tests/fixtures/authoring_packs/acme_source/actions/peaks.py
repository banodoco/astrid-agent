"""A custom ``events`` signal source, written from the published guide alone.

About ten lines of authoring code. It declares its time authority
(``decoded_audio``) rather than letting a consumer infer one, and it makes no
onset-accuracy claim: it reports the sample index of every peak above
``THRESHOLD``, at most one per 10 ms refractory window.

See ``docs/packs/authoring-signals.md`` for the published spelling of this
import; ``astrid.sdk.signals`` is part of the frozen public surface.
"""

from __future__ import annotations

import struct

from astrid.sdk import signals as sig

THRESHOLD = 30_000


@sig.signal(kind="events", quantity="kick_onset", time_authority="decoded_audio")
def peaks(pcm: bytes, *, sample_rate: int) -> list[int]:
    """Return the sample index of each 16-bit peak, one per refractory window."""
    gap = sample_rate // 100
    hits = [i // 2 for i in range(0, len(pcm) - 1, 2)
            if abs(struct.unpack_from("<h", pcm, i)[0]) >= THRESHOLD]
    return [hit for index, hit in enumerate(hits) if index == 0 or hit - hits[index - 1] >= gap]
