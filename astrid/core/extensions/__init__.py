"""Astrid-wide extension points and contributions: the data model and manifest parsing (M-Core, X-1)."""

from .model import (
    ENVELOPE_KEYS,
    KEY_RE,
    TOUCHES,
    Contribution,
    Deprecation,
    Effects,
    ExtensionPoint,
    ManifestError,
    Quarantined,
    parse_contribution,
    parse_effects,
    parse_point,
)
from .refs import Ref, parse_ref

__all__ = [
    "ENVELOPE_KEYS",
    "KEY_RE",
    "TOUCHES",
    "Contribution",
    "Deprecation",
    "Disabled",
    "ExtensionRegistry",
    "ExtensionUnavailable",
    "Effects",
    "ExtensionPoint",
    "ManifestError",
    "Quarantined",
    "Ref",
    "Shadowed",
    "parse_contribution",
    "parse_effects",
    "parse_point",
    "parse_ref",
]


def __getattr__(name: str):
    # Metadata consumers must not initialize registry discovery through this facade.
    if name in {"Disabled", "ExtensionRegistry", "ExtensionUnavailable", "Shadowed"}:
        from . import registry

        return getattr(registry, name)
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")


def __dir__() -> list[str]:
    return sorted(set(globals()) | set(__all__))
