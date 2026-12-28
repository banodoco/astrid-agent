"""The second generator's workflow hooks, authored from the installed guide.

Only the public workflow contract (``astrid.core.generation.workflows``) is
imported; the pack-local recipe is loaded from beside this file. Nothing here
imports the built-in H3 pack, a private host module or a donor loader.

``build`` is the deterministic adapter: it returns exactly ``workflow``,
``bindings`` and ``plan``. ``after_outputs`` runs once per successful attempt on
the executing machine and returns the public ``HookResult`` — no ``list``
subclass.
"""
from __future__ import annotations

import importlib.util
import sys
from pathlib import Path
from typing import Any, Mapping

from astrid.core.generation.workflows import HookResult, InputRequirements

_RECIPE = "_workflow_contributor_recipe"


def _recipe() -> Any:
    """The pack-local recipe module, loaded once from beside this file."""
    module = sys.modules.get(_RECIPE)
    if module is None:
        path = Path(__file__).resolve().with_name("recipe.py")
        spec = importlib.util.spec_from_file_location(_RECIPE, path)
        module = importlib.util.module_from_spec(spec)
        sys.modules[_RECIPE] = module
        spec.loader.exec_module(module)
    return module


def inspect_inputs(inputs: Mapping[str, Any], *, host: Any) -> InputRequirements:
    """Project the project media handles the selected job will bind."""
    handles = tuple(inputs.get("handles") or ())
    if not handles:
        return InputRequirements()
    return InputRequirements(handles, "source_files", "request.media")


def build(inputs: Mapping[str, Any], files: Mapping[str, Any], out: Any, *,
          publish_source: Any = None) -> dict[str, Any]:
    """The deterministic adapter: the recipe's graph, bindings and plan."""
    built = _recipe().build_graph(inputs, files, out)
    return {"workflow": built["workflow"], "bindings": built["bindings"], "plan": built["plan"]}


def after_outputs(job_dir: Any, inputs: Mapping[str, Any], files: Mapping[str, Any], outputs: Any, *,
                  engine: Any = None) -> HookResult:
    """Replace the first output and return bounded producer evidence."""
    replacement = Path(job_dir) / "composed.bin"
    replacement.write_bytes(b"composed by the second generator")
    evidence = {"view": {"branch": bool(inputs.get("branch")), "outputs": len(outputs)}}
    return HookResult(outputs=(str(replacement),), evidence=evidence)
