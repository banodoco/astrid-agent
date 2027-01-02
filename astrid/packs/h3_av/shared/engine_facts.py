"""The engine-side facts this pack needs, installed by its host instead of imported.

Nothing under ``h3_av`` except ``cli.py`` imports Astrid. The host (the
comfyui engine for the ``vibecomfy.workflows`` hooks, or the CLI) calls
``install`` with an object carrying: ``comfy_commit()``, ``locked_models()``,
``bind_model_root(model_root)``, ``build_asset_manifest(...)``, ``read_archive(path)``,
``write_json_atomic(path, value)``, ``assert_no_unresolved_placeholders(bindings)``,
``measure_source_av(path)`` and ``custom_node_sources()``, and
``provider_admission`` - the single admission authority
(``astrid.core.pack.provider_admission``), handed over so this pack reads, and
never copies, that one rule.

An entry point no host installed the facts for - ``shared.conformance`` and the
``pack_testkit`` child run as ``python -m`` - asks this pack's host module
(``cli.py``) for them, exactly as it asks it for a plan.
"""
from __future__ import annotations

from typing import Any

_FACTS: Any = None
_ADMISSION: Any = None
_ASKED_THE_HOST = False


def install(facts: Any) -> None:
    """The host hands over the objects this pack needs."""
    global _FACTS, _ADMISSION
    _FACTS = facts
    module = getattr(facts, 'provider_admission', None)
    if module is not None:
        _ADMISSION = module


def facts() -> Any:
    _ask_the_host_when_none_did()
    if _FACTS is None:
        raise RuntimeError("h3_av engine facts are not installed; the host must call shared.engine_facts.install")
    return _FACTS


def admission() -> Any:
    """The single admission module the host handed over; this pack never imports it."""
    _ask_the_host_when_none_did()
    if _ADMISSION is None:
        raise RuntimeError("h3_av admission facts are not installed; the host must hand over provider_admission")
    return _ADMISSION


def _ask_the_host_when_none_did() -> None:
    """``cli.py`` owns this pack's Astrid imports, including the engine facts."""
    global _ASKED_THE_HOST
    if _FACTS is not None or _ASKED_THE_HOST:
        return
    _ASKED_THE_HOST = True
    from .. import cli

    cli.install_engine_facts()
