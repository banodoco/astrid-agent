"""Readiness probes for optional packages that must never abort registration.

A closed import map raises ``ModuleNotFoundError`` for any name outside its
mapping. That refusal is a missing optional package for the capability asking,
so it is scoped to that capability's readiness instead of escaping the probe.
"""
from __future__ import annotations

import importlib.util
from collections.abc import Iterable


def unavailable_packages(required: Iterable[str]) -> list[str]:
    """Package names this interpreter cannot import, refusing nothing else."""
    missing: list[str] = []
    for package in required:
        try:
            spec = importlib.util.find_spec(str(package))
        except ModuleNotFoundError:
            spec = None
        if spec is None:
            missing.append(package)
    return missing
