"""Remotion implementation of Astrid's rendering protocol v1."""

from __future__ import annotations

from .run import BACKEND_ID, BACKEND_VERSION, support


def resize_frame_outputs(*args, **kwargs):
    """Resize captured frames through the Remotion renderer implementation."""
    from .run import _resize_frame_outputs

    return _resize_frame_outputs(*args, **kwargs)

__all__ = ["BACKEND_ID", "BACKEND_VERSION", "support", "resize_frame_outputs"]
