"""Plan 41 card 41-4: the agent tool-authoring loop, end to end, on the real seams.

One v3 project pack is scaffolded, dependency-checked, compiled, admitted,
resolved, broken and rolled back through the product entry points
(``astrid elements ...`` and ``astrid ... project-pack ...``). Nothing under test
is hand-rolled: the pack, its declaration, the module compiler's staging and the
content-addressed admission/selection are the shipping code.

The host has no renderer Node v20.19.4 / ``remotion/node_modules``, so only the
third-party module compiler (``project_packs._renderer_compiler`` plus
``astrid.pack_build.compile_element_module``) is stubbed -- exactly the repo's
own pattern in ``tests/core/test_elements_cli.py``. Everything else runs for real.
"""
from __future__ import annotations

import hashlib
import json
from contextlib import contextmanager
from importlib import metadata
from pathlib import Path
from unittest import mock

import yaml

from astrid.core.element import cli
from astrid.core.element import project_packs as packs
from tests.core import test_project_packs
from tests.helpers.cli_runner import run_cli

# Autouse in its own module; imported here as an ordinary fixture (the pattern in
# tests/core/test_project_pack_inputs.py).
configured = test_project_packs.configured

COMPILED = b"export default function Spark(){return null;}\n"


@contextmanager
def _renderer():
    """The renderer toolchain this host lacks: the module compiler the repo already stubs."""
    with (
        mock.patch.object(packs, "_renderer_compiler", lambda: (Path("/usr/bin/node"), Path("/dev/null"))),
        mock.patch("astrid.pack_build.compile_element_module", lambda *args, **kwargs: COMPILED),
    ):
        yield


def run(*argv: str):
    return run_cli(cli.main, list(argv))


def init_pack() -> Path:
    """Create the project's own v3 draft pack and return its pack root."""
    return Path(packs.init_project_pack("realm", "project")["packRoot"])


def scaffold(root: Path) -> Path:
    """``elements new effect spark`` into the pack; returns the element source directory."""
    result = run("--pack-root", str(root), "new", "effect", "spark")
    assert result.exit_code == 0, result.stderr
    return root / "rendering" / "elements" / "effects" / "spark"


def reference(record: dict) -> dict:
    return {key: record["descriptor"][key] for key in ("packId", "id", "kind", "revision")}


def resolve(ref: dict):
    return run(
        "project-pack", "resolve", "--realm", "realm", "--project", "project",
        "--pack", ref["packId"], "--element", ref["id"], "--kind", ref["kind"], "--revision", ref["revision"],
    )


def _declared_dependencies(element: Path, js: list[str], python: list[str]) -> None:
    manifest = yaml.safe_load((element / "element.yaml").read_text(encoding="utf-8"))
    manifest["dependencies"] = {"js_packages": js, "python_requirements": python}
    (element / "element.yaml").write_text(yaml.safe_dump(manifest, sort_keys=False), encoding="utf-8")


def test_create_scaffolds_a_declared_v3_element(configured):
    """Step 1: ``elements new`` writes a real v3 source whose declaration names component.tsx."""
    root = init_pack()
    element = scaffold(root)

    manifest = yaml.safe_load((element / "element.yaml").read_text(encoding="utf-8"))
    assert manifest["id"] == "spark"
    assert manifest["kind"] == "effect"
    assert manifest["pack_id"] == packs.project_location("realm", "project")["packId"]
    assert (element / "component.tsx").is_file()

    declaration = yaml.safe_load((root / "pack.yaml").read_text(encoding="utf-8"))["rendering"]["effects/spark"]
    assert declaration["path"] == "rendering/elements/effects/spark/element.yaml"
    # RS1.1: the declaration must name the implementation the loader reads, or admission
    # refuses the element ("Element implementation must be declared in pack resources").
    assert {"kind": "implementation", "path": "rendering/elements/effects/spark/component.tsx"} in declaration["resources"]
    assert "rendering/elements/effects/spark/component.tsx" in packs._resources(root)[1]

    # ...and it is a real source the shared registry discovers and loads.
    listed = run("--refresh", "--pack-root", str(root), "list", "--json", "--kind", "effect")
    assert listed.exit_code == 0, listed.stderr
    assert "spark" in {item["id"] for item in json.loads(listed.stdout)["elements"]}


def test_track_deps_reports_declared_versions_on_the_live_environment(configured):
    """Step 2: ``elements deps`` checks the declared js/python requirements against this host."""
    root = init_pack()
    element = scaffold(root)
    _declared_dependencies(element, js=["react"], python=["packaging"])

    result = run("--refresh", "--pack-root", str(root), "deps", "effect", "spark", "--json")
    assert result.exit_code == 0, result.stderr
    payload = json.loads(result.stdout)
    assert payload["satisfied"] is True
    record = payload["elements"][0]
    assert (record["kind"], record["id"], record["satisfied"]) == ("effects", "spark", True)

    reports = {report["name"]: report for report in record["dependencies"]}
    assert reports["react"]["status"] == "satisfied"
    assert "renderer import contract" in reports["react"]["reason"]
    assert reports["packaging"]["status"] == "satisfied"
    assert reports["packaging"]["installed"] == metadata.version("packaging")


def test_compile_emits_the_module_without_a_runtime_client(configured):
    """Step 3: ``elements compile`` stages the pack and emits the ESM ``admit`` would publish, client-free."""
    root = init_pack()
    scaffold(root)
    with (
        mock.patch.object(packs, "_open_client", side_effect=AssertionError("compile must not open a Runtime client")),
        _renderer(),
    ):
        result = run("--pack-root", str(root), "compile", "effect", "spark", "--json")
    assert result.exit_code == 0, result.stderr
    payload = json.loads(result.stdout)
    assert payload["id"] == "spark" and payload["kind"] == "effects"
    assert payload["compiled_path"] == "compiled/rendering/elements/effects/spark/component.tsx.mjs"
    assert payload["sha256"] == hashlib.sha256(COMPILED).hexdigest()
    assert payload["size"] == len(COMPILED)


def test_admit_and_resolve_at_the_content_addressed_revision(configured):
    """Step 4: admit the pack, then resolve the exact element owner/revision it selected."""
    root = init_pack()
    with _renderer():
        scaffold(root)
        admitted = run("project-pack", "admit", "--realm", "realm", "--project", "project")
    assert admitted.exit_code == 0, admitted.stderr
    record = json.loads(admitted.stdout)["elements"][0]
    ref = reference(record)

    assert ref["packId"].startswith("project_")
    assert ref["revision"].startswith("sha256:") and len(ref["revision"]) == 71
    assert record["compiled"]["path"] == "compiled/rendering/elements/effects/spark/component.tsx.mjs"

    resolved = resolve(ref)
    assert resolved.exit_code == 0, resolved.stderr
    got = json.loads(resolved.stdout)
    assert got["descriptor"]["revision"] == ref["revision"]
    assert got["descriptor"]["schema"] == {"type": "object", "additionalProperties": True}
    assert got["compiled"]["sha256"] == record["compiled"]["sha256"]
    assert got["binding"]["contentDigest"].startswith("sha256:")


def test_breaking_update_is_refused_and_the_prior_revision_still_resolves(configured):
    """Step 5: a later breaking edit is refused truthfully and the last working revision keeps resolving."""
    root = init_pack()
    element = scaffold(root)
    with _renderer():
        working = run("project-pack", "admit", "--realm", "realm", "--project", "project")
    assert working.exit_code == 0, working.stderr
    first = reference(json.loads(working.stdout)["elements"][0])

    location = packs.project_location("realm", "project")
    manifest_path = Path(location["manifestPath"])
    selection_before = manifest_path.read_bytes()
    version_before = configured.rows[("project", location["documentId"])]["version"]

    # A real later edit that the pack contract cannot import.
    (element / "component.tsx").write_text(
        "import lodash from 'lodash';\nexport default function Spark() { return null; }\n", encoding="utf-8"
    )
    broken = run("project-pack", "admit", "--realm", "realm", "--project", "project")
    assert broken.exit_code == 2
    assert "Unsupported dependency 'lodash'" in broken.stderr
    # Truthful and non-silent: nothing advanced, not the derived selection, not the document.
    assert manifest_path.read_bytes() == selection_before
    assert configured.rows[("project", location["documentId"])]["version"] == version_before

    # Rollback-by-pin: the previously admitted revision is untouched and still resolves.
    resolved = resolve(first)
    assert resolved.exit_code == 0, resolved.stderr
    assert json.loads(resolved.stdout)["descriptor"]["revision"] == first["revision"]


def test_refuses_an_unsatisfied_dependency(configured):
    """Step 6a: an unavailable declared dependency is reported and exits non-zero."""
    root = init_pack()
    element = scaffold(root)
    _declared_dependencies(element, js=[], python=["astrid-missing-dependency==9.9.9"])

    result = run("--refresh", "--pack-root", str(root), "deps", "effect", "spark")
    assert result.exit_code == 1
    assert "UNSATISFIED" in result.stdout
    assert "astrid-missing-dependency==9.9.9" in result.stdout
    assert "pip install" in result.stdout


def test_refuses_a_declaration_that_names_no_implementation(configured):
    """Step 6b: a declaration without its implementation resource is refused, with no silent pass."""
    root = init_pack()
    scaffold(root)
    pack_manifest = yaml.safe_load((root / "pack.yaml").read_text(encoding="utf-8"))
    del pack_manifest["rendering"]["effects/spark"]["resources"]
    (root / "pack.yaml").write_text(yaml.safe_dump(pack_manifest, sort_keys=False), encoding="utf-8")

    location = packs.project_location("realm", "project")
    version_before = configured.rows[("project", location["documentId"])]["version"]

    result = run("project-pack", "admit", "--realm", "realm", "--project", "project")
    assert result.exit_code == 2
    assert "Element implementation must be declared in pack resources" in result.stderr
    assert configured.rows[("project", location["documentId"])]["version"] == version_before
