"""Acknowledged-lease scheduling for a host that waits on the Runtime.

A Runtime that delivers work and results itself (SP-15) has already granted a
fresh lease at claim time. Renewing that lease immediately would be a redundant
transaction on the warm path, so renewal is scheduled from the *acknowledged*
expiry the Runtime returned and never inferred from a task read.
"""
from __future__ import annotations

from datetime import datetime, timezone


def renewal_delay(expiry, margin=5.0):
    """Seconds until renewal is due; missing or untrusted time requires renewal."""
    try:
        deadline = datetime.fromisoformat(str(expiry).replace("Z", "+00:00"))
        if deadline.tzinfo is None:
            return 0.0
        return max(0.0, (deadline - datetime.now(timezone.utc)).total_seconds() - margin)
    except (AttributeError, TypeError, ValueError, OverflowError):
        return 0.0


def renewal_margin(expiry):
    """Reserve half the acknowledged lease for a stalled renewal request.

    Freeze this at claim/heartbeat acknowledgement; a later observation must not
    keep moving the renewal deadline.
    """
    return max(0.05, renewal_delay(expiry, margin=0.0) / 2)
