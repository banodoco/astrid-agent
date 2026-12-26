from __future__ import annotations

import re
from pathlib import Path


CORE = Path(__file__).resolve().parents[1] / "astrid" / "core"
# Owner ruling, 12 Nov 2026: core neutrality is an aspiration; no early
# generalisation while there is one provider and one engine. M11: a neutral
# machine interface when a second provider arrives. The counts were held at
# 306/1206 by cb5de6f23 ("Hold boundary baseline under owner neutrality ruling").
#
# Core has since taken the portable-engine work on purpose, so the recorded
# line moves with it and the ratchet keeps its shape: a mention above the
# count below still fails. The modules that carry the growth are first-party
# and documented as such —
#   astrid/core/generation/comfy_portable.py   Windows ComfyUI Portable consent
#                                              and resumable installs (R16-P94-06/07)
#   astrid/core/generation/desktop_install.py  read-only ComfyUI Desktop
#                                              registration (R93-B)
#   astrid/core/generation/baked_preparation.py  sealed pre-baked engine
#                                              preparation (efdf369a0, Plan 133)
#   astrid/core/generation/preflight.py        local generation readiness
#                                              (VibeComfy-managed ComfyUI).
BASELINE = {"runpod": 318, "comfy": 1701}


def test_provider_and_engine_mentions_in_core_do_not_grow():
    counts = {term: 0 for term in BASELINE}
    for path in CORE.rglob("*.py"):
        source = path.read_text(encoding="utf-8")
        for term in counts:
            counts[term] += len(re.findall(re.escape(term), source, flags=re.IGNORECASE))
    print(f"core provider/engine mention counts: {counts}")
    assert all(counts[term] <= baseline for term, baseline in BASELINE.items())
