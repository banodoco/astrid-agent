import copy
import hashlib
import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import yaml

from astrid.core.element import cli
from astrid.core.element import project_packs as packs
from tests.helpers.cli_runner import run_cli


class ElementsCliTest(unittest.TestCase):
    def capture(self, argv):
        r = run_cli(cli.main, argv)
        return r.exit_code, r.stdout, r.stderr

    def write_custom_pack(self, root: Path) -> Path:
        pack_root = root / "demo"
        pack_root.mkdir(parents=True)
        (pack_root / "pack.yaml").write_text(
            json.dumps(
                {
                    "id": "demo",
                    "name": "Demo Pack",
                    "version": "0.1.0",
                    "schema_version": 3,
                    "pack_api": "2.3",
                    "documentation": {"kind": "none", "reason": "element CLI test pack"},
                    "extensions": {
                        "elements": {
                            "kinds": [
                                {"id": "widgets", "singular": "widget"},
                            ]
                        }
                    },
                    "rendering": {
                        "widgets/glow": {
                            "type": "element",
                            "path": "rendering/elements/widgets/glow/element.yaml",
                        }
                    },
                }
            )
            + "\n",
            encoding="utf-8",
        )
        element_root = pack_root / "rendering" / "elements" / "widgets" / "glow"
        element_root.mkdir(parents=True)
        (element_root / "component.tsx").write_text(
            "export default function Glow() { return null; }\n",
            encoding="utf-8",
        )
        (element_root / "element.yaml").write_text(
            json.dumps(
                {
                    "id": "glow",
                    "kind": "widget",
                    "pack_id": "demo",
                    "metadata": {"label": "Glow"},
                    "schema": {"type": "object"},
                    "defaults": {"enabled": True},
                    "dependencies": {"js_packages": [], "python_requirements": []},
                }
            )
            + "\n",
            encoding="utf-8",
        )
        return root

    def write_compilable_pack(self, root: Path) -> Path:
        """A canonical v3 pack with one built-in-kind element, for ``elements compile``."""
        pack_root = root / "demo"
        element_root = pack_root / "rendering" / "elements" / "effects" / "glow"
        element_root.mkdir(parents=True)
        (pack_root / "pack.yaml").write_text(
            yaml.safe_dump(
                {
                    "schema_version": 3,
                    "id": "demo",
                    "name": "Demo Pack",
                    "version": "0.1.0",
                    "pack_api": "2.3",
                    "status": "active",
                    "domain": "media",
                    "stability": "experimental",
                    "support": "project",
                    "visibility": "visible",
                    "description": "element CLI compile test pack",
                    "documentation": {"kind": "none", "reason": "element CLI test pack"},
                    "rendering": {
                        "effects/glow": {
                            "type": "element",
                            "path": "rendering/elements/effects/glow/element.yaml",
                        }
                    },
                },
                sort_keys=False,
            ),
            encoding="utf-8",
        )
        (element_root / "component.tsx").write_text(
            "export default function Glow() { return null; }\n",
            encoding="utf-8",
        )
        (element_root / "element.yaml").write_text(
            yaml.safe_dump(
                {
                    "schema_version": 1,
                    "id": "glow",
                    "kind": "effects",
                    "pack_id": "demo",
                    "short_description": "Glow",
                    "metadata": {"label": "Glow"},
                    "schema": {"type": "object", "additionalProperties": True},
                    "defaults": {},
                    "dependencies": {"js_packages": [], "python_requirements": []},
                },
                sort_keys=False,
            ),
            encoding="utf-8",
        )
        return pack_root

    def write_legacy_v2_pack(self, root: Path) -> Path:
        """A ``schema_version: 2`` pack whose element source lives at ``elements/<kind>/<id>/``.

        Mirrors :meth:`write_custom_pack`'s element bodies in the v1/v2 folder
        layout that ``_cmd_new``'s non-v3 branch and
        ``astrid.core.pack.walkers.iter_element_roots`` discover: no ``rendering``
        declaration, and the pack-declared ``widgets`` kind under
        ``extensions.elements.kinds``.
        """
        pack_root = root / "demo"
        pack_root.mkdir(parents=True)
        (pack_root / "pack.yaml").write_text(
            json.dumps(
                {
                    "schema_version": 2,
                    "id": "demo",
                    "name": "Demo Pack",
                    "version": "0.1.0",
                    "documentation": {"kind": "none", "reason": "element CLI test pack"},
                    "extensions": {
                        "elements": {
                            "kinds": [
                                {"id": "widgets", "singular": "widget"},
                            ]
                        }
                    },
                }
            )
            + "\n",
            encoding="utf-8",
        )
        element_root = pack_root / "elements" / "widgets" / "glow"
        element_root.mkdir(parents=True)
        (element_root / "component.tsx").write_text(
            "export default function Glow() { return null; }\n",
            encoding="utf-8",
        )
        (element_root / "element.yaml").write_text(
            json.dumps(
                {
                    "id": "glow",
                    "kind": "widget",
                    "pack_id": "demo",
                    "metadata": {"label": "Glow"},
                    "schema": {"type": "object"},
                    "defaults": {"enabled": True},
                    "dependencies": {"js_packages": [], "python_requirements": []},
                }
            )
            + "\n",
            encoding="utf-8",
        )
        return root

    def test_compile_emits_the_module_admit_would_publish(self) -> None:
        module = b"export default function Glow() { return null; }\n"
        with tempfile.TemporaryDirectory() as tmp:
            pack_root = self.write_compilable_pack(Path(tmp))
            with mock.patch.object(
                packs, "_renderer_compiler", return_value=(Path("/usr/bin/node"), Path("/dev/null"))
            ), mock.patch("astrid.pack_build.compile_element_module", return_value=module):
                result, stdout, stderr = self.capture(
                    ["compile", "effects", "glow", "--pack-root", str(pack_root), "--json"]
                )
            self.assertEqual(result, 0, stderr)
            payload = json.loads(stdout)
            self.assertEqual(payload["kind"], "effects")
            self.assertEqual(payload["id"], "glow")
            self.assertEqual(payload["pack_id"], "demo")
            self.assertEqual(payload["compiled_path"], "compiled/rendering/elements/effects/glow/component.tsx.mjs")
            self.assertEqual(payload["sha256"], hashlib.sha256(module).hexdigest())
            self.assertEqual(payload["size"], len(module))

    def test_compile_refuses_an_undeclared_element(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            pack_root = self.write_compilable_pack(Path(tmp))
            result, stdout, stderr = self.capture(
                ["compile", "effects", "missing", "--pack-root", str(pack_root)]
            )
            self.assertNotEqual(result, 0)
            self.assertIn("declares no effects/missing", stderr)
            self.assertIn("effects/glow", stderr)

    def test_project_pack_admit_dry_run_previews_without_writing(self) -> None:
        from contextlib import contextmanager
        from types import SimpleNamespace

        from tests.core.test_project_packs import FakeDocuments, FakeMedia, seed

        module = b"export default function Reveal() { return null; }\n"
        documents = FakeDocuments()
        media = FakeMedia()
        client = SimpleNamespace(documents=documents, media=media)

        @contextmanager
        def connected():
            yield client

        with tempfile.TemporaryDirectory() as tmp:
            env = {
                packs.ROOT_ENV: str(Path(tmp) / "user-data"),
                packs.ARTIFACT_ENV: str(Path(tmp) / "build-cache"),
            }
            with (
                mock.patch.dict(os.environ, env),
                mock.patch.object(packs, "_open_client", connected),
                mock.patch.object(packs, "_renderer_compiler", lambda: (Path("/usr/bin/node"), Path("/dev/null"))),
                mock.patch("astrid.pack_build.compile_element_module", return_value=module),
            ):
                seed()
                manifest_path = Path(packs.project_location("realm", "project")["manifestPath"])
                rows_before = copy.deepcopy(documents.rows)
                manifest_before = manifest_path.read_bytes()
                result, stdout, stderr = self.capture(
                    ["project-pack", "admit", "--realm", "realm", "--project", "project", "--dry-run"]
                )
            self.assertEqual(result, 0, stderr)
            payload = json.loads(stdout)
            self.assertTrue(payload["dryRun"])
            self.assertEqual([item["id"] for item in payload["elements"]], ["reveal"])
            # The preview writes neither the Runtime document store, media imports nor the manifest.
            self.assertEqual(documents.rows, rows_before)
            self.assertEqual(media.imports, [])
            self.assertEqual(manifest_path.read_bytes(), manifest_before)
            snapshots = Path(env[packs.ARTIFACT_ENV]) / "realm" / "project" / payload["packId"] / "snapshots"
            self.assertFalse(snapshots.exists())

    def test_list_inspect_and_validate(self) -> None:
        result, stdout, stderr = self.capture(["list", "--json", "--kind", "effects"])
        self.assertEqual(result, 0, stderr)
        payload = json.loads(stdout)
        self.assertIn("text-card", {item["id"] for item in payload["elements"]})

        result, stdout, stderr = self.capture(["inspect", "effects", "text-card", "--json"])
        self.assertEqual(result, 0, stderr)
        self.assertEqual(json.loads(stdout)["id"], "text-card")

        result, stdout, stderr = self.capture(["validate", "effects", "text-card"])
        self.assertEqual(result, 0, stderr)
        self.assertIn("effects/text-card: ok", stdout)

    def test_singular_kind_aliases_work_in_cli(self) -> None:
        result, stdout, stderr = self.capture(["list", "--json", "--kind", "effect"])
        self.assertEqual(result, 0, stderr)
        payload = json.loads(stdout)
        self.assertIn("text-card", {item["id"] for item in payload["elements"]})

        result, stdout, stderr = self.capture(["inspect", "effect", "text-card", "--json"])
        self.assertEqual(result, 0, stderr)
        inspected = json.loads(stdout)
        self.assertEqual(inspected["kind"], "effects")

    def test_pack_declared_kind_works_in_cli(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            pack_root = self.write_custom_pack(Path(tmp))

            result, stdout, stderr = self.capture(
                ["--pack-root", str(pack_root), "list", "--json", "--kind", "widget"]
            )
            self.assertEqual(result, 0, stderr)
            payload = json.loads(stdout)
            self.assertEqual({item["id"] for item in payload["elements"]}, {"glow"})

            result, stdout, stderr = self.capture(
                ["--pack-root", str(pack_root), "inspect", "widget", "glow", "--json"]
            )
            self.assertEqual(result, 0, stderr)
            inspected = json.loads(stdout)
            self.assertEqual(inspected["kind"], "widgets")

    def test_pack_declared_kind_is_searchable_in_cli(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            pack_root = self.write_custom_pack(Path(tmp))

            result, stdout, stderr = self.capture(
                ["--pack-root", str(pack_root), "search", "glow", "--json"]
            )

            self.assertEqual(result, 0, stderr)
            payload = json.loads(stdout)
            # --pack-root is additive: built-in elements whose descriptions mention
            # "glow" also match, so assert on the pack-declared kind's hits only.
            widget_hits = [hit for hit in payload["hits"] if hit["kind"] == "widgets"]
            self.assertEqual([hit["id"] for hit in widget_hits], ["glow"])
            self.assertEqual(payload["hits"][0]["id"], "glow")
            self.assertEqual(payload["hits"][0]["kind"], "widgets")

    def test_new_scaffolds_a_loadable_element(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            pack_root = self.write_custom_pack(Path(tmp))

            result, stdout, stderr = self.capture(
                ["--pack-root", str(pack_root), "new", "widget", "spark"]
            )
            self.assertEqual(result, 0, stderr)
            element_root = pack_root / "demo" / "rendering" / "elements" / "widgets" / "spark"
            manifest = yaml.safe_load((element_root / "element.yaml").read_text(encoding="utf-8"))
            self.assertEqual(manifest["id"], "spark")
            self.assertEqual(manifest["kind"], "widget")
            self.assertEqual(manifest["pack_id"], "demo")
            self.assertTrue((element_root / "component.tsx").is_file())
            pack_manifest = yaml.safe_load((pack_root / "demo" / "pack.yaml").read_text(encoding="utf-8"))
            self.assertEqual(
                pack_manifest["rendering"]["widgets/spark"],
                {
                    "type": "element",
                    "path": "rendering/elements/widgets/spark/element.yaml",
                    "resources": [
                        {"kind": "implementation", "path": "rendering/elements/widgets/spark/component.tsx"}
                    ],
                },
            )

            # The scaffold is a real source: with the shared cache refreshed it
            # discovers, loads and validates (the pack root's own mtime is
            # unchanged by files written deeper inside it).
            result, stdout, stderr = self.capture(
                ["--refresh", "--pack-root", str(pack_root), "list", "--json", "--kind", "widget"]
            )
            self.assertEqual(result, 0, stderr)
            self.assertIn("spark", {item["id"] for item in json.loads(stdout)["elements"]})

            result, stdout, stderr = self.capture(
                ["--refresh", "--pack-root", str(pack_root), "validate", "widget", "spark"]
            )
            self.assertEqual(result, 0, stderr)
            self.assertIn("widgets/spark: ok", stdout)

    def test_new_declares_the_component_as_a_pack_resource(self) -> None:
        """A v3 scaffold must declare its implementation resource, or it cannot be admitted."""
        from contextlib import contextmanager
        from types import SimpleNamespace

        from tests.core.test_project_packs import FakeDocuments, FakeMedia

        client = SimpleNamespace(documents=FakeDocuments(), media=FakeMedia())

        @contextmanager
        def connected():
            yield client

        with tempfile.TemporaryDirectory() as tmp:
            env = {
                packs.ROOT_ENV: str(Path(tmp) / "user-data"),
                packs.ARTIFACT_ENV: str(Path(tmp) / "build-cache"),
            }
            with mock.patch.dict(os.environ, env), mock.patch.object(packs, "_open_client", connected):
                context = packs.init_project_pack("realm", "project")
                root = Path(context["packRoot"])

                result, stdout, stderr = self.capture(["--pack-root", str(root), "new", "effect", "spark"])
                self.assertEqual(result, 0, stderr)

                pack_manifest = yaml.safe_load((root / "pack.yaml").read_text(encoding="utf-8"))
                declaration = pack_manifest["rendering"]["effects/spark"]
                self.assertIn(
                    {"kind": "implementation", "path": "rendering/elements/effects/spark/component.tsx"},
                    declaration.get("resources", []),
                )
                self.assertIn("rendering/elements/effects/spark/component.tsx", packs._resources(root)[1])

    def test_new_accepts_pack_root_after_the_subcommand(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            pack_root = self.write_custom_pack(Path(tmp))

            result, stdout, stderr = self.capture(["new", "widget", "trail", "--pack-root", str(pack_root)])

            self.assertEqual(result, 0, stderr)
            self.assertTrue(
                (pack_root / "demo" / "rendering" / "elements" / "widgets" / "trail" / "element.yaml").is_file()
            )

    def test_new_refuses_to_overwrite_an_existing_element(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            pack_root = self.write_custom_pack(Path(tmp))

            result, stdout, stderr = self.capture(["--pack-root", str(pack_root), "new", "widget", "glow"])

            self.assertEqual(result, 2)
            self.assertIn("already declared", stderr)

    def test_new_without_a_pack_root_is_refused(self) -> None:
        result, stdout, stderr = self.capture(["new", "effects", "solo"])

        self.assertEqual(result, 2)
        self.assertIn("--pack-root", stderr)

    def test_refresh_flag_clears_the_registry_cache(self) -> None:
        calls: list[bool] = []
        with mock.patch.object(cli, "clear_default_registry_cache", side_effect=lambda: calls.append(True)):
            result, stdout, stderr = self.capture(["--refresh", "list", "--json", "--kind", "effects"])
            self.assertEqual(result, 0, stderr)
            self.assertEqual(len(calls), 1)

        calls.clear()
        with mock.patch.object(cli, "clear_default_registry_cache", side_effect=lambda: calls.append(True)):
            result, stdout, stderr = self.capture(["list", "--json", "--kind", "effects"])
            self.assertEqual(result, 0, stderr)
            self.assertEqual(calls, [])

    def test_invalid_kind_error_lists_dynamic_valid_kinds(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            pack_root = self.write_custom_pack(Path(tmp))

            result, stdout, stderr = self.capture(
                ["--pack-root", str(pack_root), "list", "--kind", "wigdet"]
            )

        self.assertEqual(result, 2)
        self.assertEqual(stdout, "")
        self.assertIn("element kind must be one of [effects, animations, transitions, widgets]", stderr)

    def test_non_v3_pack_is_quarantined_before_non_v3_element_roots(self) -> None:
        """The non-v3 element CLI path is unreachable: discovery drops the pack.

        Documents the RS1.2 coverage gap around
        ``astrid.core.pack.walkers.iter_element_roots``' non-v3 branch. A
        ``schema_version: 2`` pack root is refused by discovery
        (``discover_packs`` -> ``loader._isolate_incompatible_packs``), so the
        pack-declared ``widgets`` kind never registers and no element CLI
        invocation ever loads ``<pack-root>/elements/<kind>/<id>/``. Loading the
        same pack directly (``load_pack_manifest`` +
        ``_load_pack_elements_with_diagnostics``) does yield ``widgets/glow``, so
        the gap is discovery's v2 quarantine, not the walker.

        The gap is asserted here as the current contract because a skipped or
        expected-failure test would hide it (``tests/lanes.py`` rejects both).
        Restoring v2 discovery is therefore a deliberate change: this test goes
        red and the non-v3 CLI coverage belongs beside it.
        """
        with tempfile.TemporaryDirectory() as tmp:
            pack_root = self.write_legacy_v2_pack(Path(tmp))

            with self.assertLogs("astrid.core.pack.loader", level="WARNING") as logs:
                result, stdout, stderr = self.capture(
                    ["--refresh", "--pack-root", str(pack_root), "list", "--json"]
                )
            self.assertEqual(result, 0, stderr)
            demo_ids = [
                item["id"] for item in json.loads(stdout)["elements"] if item.get("pack_id") == "demo"
            ]
            self.assertEqual(demo_ids, [])
            self.assertTrue(
                any("quarantined" in line and "demo" in line for line in logs.output),
                logs.output,
            )

            result, stdout, stderr = self.capture(
                ["--refresh", "--pack-root", str(pack_root), "validate", "widget", "glow"]
            )
            self.assertEqual(result, 2)
            self.assertIn("element kind must be one of", stderr)

if __name__ == "__main__":
    unittest.main()
