"""The ``cloud_tools`` pack's own reference prices (Plan 146, F9).

The deployment pin lives under ``resolve_runtime_data_root()/deployments``, a directory
the plan itself treats as agent-writable. A price card read from there can be edited
down, so it can never be the only number a budget cap is checked against. This table is
pack source: the pack digest covers it exactly like every other constant the pack ships,
so recording, redeploying or editing a pin never moves it, and no writer of the runtime
data root can lower it. The spend boundary prices a call on ``max(pinned, reference)`` —
the pin's operator-recorded card beside this reference — and refuses when this pack
prices no such GPU (fail closed, never a zero).

The operator recorded these values when the release was qualified: Modal's published
list rate for the L40S worker this pack deploys, rounded up so the reference never
understates a call. A list-price change is a pack change, reviewed like any other.
"""

from __future__ import annotations

from typing import Any

from astrid.core.generation.placement import price_card_ceiling

#: The longest call this pack bounds, in seconds: the deployed worker's own timeout
#: (``modal_worker.TIMEOUT_S``). A reference ceiling covers any call this pack places.
MAX_RUN_SECONDS = 600

#: USD micros per second, plus the one-off setup, storage and transfer prices, per GPU as
#: ``build_identity['gpu']`` names it. The pack prices only the GPU its worker deploys.
PRICE_CARDS: dict[str, dict[str, int]] = {
    "L40S": {"usd_micros_per_second": 542, "setup_usd_micros": 0,
             "storage_usd_micros": 0, "transfer_usd_micros": 0},
}


def card_for(gpu: Any) -> dict[str, int] | None:
    """The pack's own price card for one GPU, or ``None`` when the pack prices no such GPU."""
    card = PRICE_CARDS.get(gpu) if isinstance(gpu, str) else None
    return dict(card) if card is not None else None


def run_seconds(max_run_seconds: Any = None) -> int:
    """The pack's own run bound, floored at the pin's declared limit.

    The pin's ``max_run_seconds`` is the call's own deadline; an edited pin can therefore
    only ever raise this reference's run length, never lower it below the pack's.
    """
    seconds = MAX_RUN_SECONDS
    if isinstance(max_run_seconds, (int, float)) and not isinstance(max_run_seconds, bool):
        seconds = max(seconds, int(max_run_seconds))
    return seconds


def unpriced_summary(max_run_seconds: Any = None) -> dict[str, Any]:
    """The honest unknown: no reference price, never a zero."""
    return {"priced": False, "conservative_ceiling_usd_micros": None,
            "conservative_ceiling_usd": None, "max_run_seconds": run_seconds(max_run_seconds)}


def reference_summary(gpu: Any, *, max_run_seconds: Any = None) -> dict[str, Any]:
    """The ``deployment_pricing()`` reference for the GPU one pin names, from pack source alone.

    A GPU this pack ships no price for stays explicitly unknown (``None``), never zero, so
    the spend boundary refuses rather than pricing the call from the pinned card alone.
    """
    card = card_for(gpu)
    if card is None:
        return unpriced_summary(max_run_seconds)
    ceiling = price_card_ceiling(card, run_seconds(max_run_seconds))
    return {"priced": True, "conservative_ceiling_usd_micros": ceiling,
            "conservative_ceiling_usd": round(ceiling / 1_000_000, 6),
            "max_run_seconds": run_seconds(max_run_seconds)}


__all__ = ["MAX_RUN_SECONDS", "PRICE_CARDS", "card_for", "reference_summary", "run_seconds",
           "unpriced_summary"]
