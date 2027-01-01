"""The second generator's recipe: deterministic and runnable without Astrid.

This module imports nothing from Astrid, so the same recipe runs standalone
(imported directly) and installed (through the workflow point's ``build``
adapter). The graph is a plain JSON document, which keeps the two runs
byte-comparable.
"""
from __future__ import annotations

from typing import Any, Mapping

#: The optional branch's dependency. It is declared only when the branch is on.
BRANCH_DEPENDENCY = {
    "repo": "https://github.com/banodoco/example-second-generator",
    "commit": "0123456789abcdef0123456789abcdef01234567",
}

#: The fixed graph's nodes; the branch appends one more.
NODES = ("LoadVideo", "Sample", "SaveVideo")

DEFAULT_PROMPT = "a red cube on a white tabletop"


def build_graph(inputs: Mapping[str, Any], files: Mapping[str, Any], out: Any) -> dict[str, Any]:
    """Build the graph, its bindings and its plan from the resolved inputs."""
    branch = bool(inputs.get("branch"))
    prompt = str(inputs.get("prompt") or DEFAULT_PROMPT)
    nodes = list(NODES)
    bindings: dict[str, Any] = {"prompt": prompt, "seed": 7}
    dependencies: list[dict[str, str]] = []
    if branch:
        nodes.append("Blend")
        bindings["strength"] = 0.5
        dependencies.append(dict(BRANCH_DEPENDENCY))
    plan = {"mode": "v2v", "nodes": nodes, "dependencies": dependencies, "branch": branch}
    return {"workflow": {"nodes": nodes, "prompt": prompt}, "bindings": bindings, "plan": plan}
