"""The extension registry: discovery, validation, precedence, quarantine, lazy entry, cache (M-Core, X-4).

Every test builds its packs under tmp_path and injects a fake ``discover``; the real home, the real
packs and the real project config are never read (``disabled_ids`` is patched to an empty set).
"""

from __future__ import annotations

import os
import subprocess
import sys
from dataclasses import dataclass
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from astrid.core.extensions import registry as reg
from astrid.core.extensions.model import Quarantined
from astrid.core.extensions.registry import (
    Disabled,
    ExtensionRegistry,
    ExtensionUnavailable,
    Shadowed,
)
from astrid.core.extensions.scopes import Root

POINT_DATA = """description: a test point
version: 1
min_supported: 1
side: client
cardinality: many
effects_allowed: [none, read]
protocol: data
"""

POINT_PROTOCOL = """description: a protocol point
version: 1
min_supported: 1
side: client
cardinality: many
effects_allowed: [none, read]
protocol: proto.py:Op
"""

PROTOCOL_PY = """from typing import Protocol


class Op(Protocol):
    def apply(self, model, args):
        ...
"""


@dataclass(frozen=True)
class _Record:
    """Shaped like astrid.core.pack.discovery.DiscoveredPack: id, pack_dir, pack.version."""

    id: str
    pack_dir: Path
    version: str = "1.0.0"

    @property
    def pack(self) -> SimpleNamespace:
        return SimpleNamespace(version=self.version)


def _fake_discover(*records: _Record):
    calls: list[dict[str, Any]] = []

    def discover(**kwargs: Any) -> list[_Record]:
        calls.append(kwargs)
        return list(records)

    discover.calls = calls  # type: ignore[attr-defined]
    return discover


def _write(path: Path, text: str = "") -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")
    return path


def _contribution(
    *,
    api: int = 1,
    effects: str = "none",
    summary: str = "does a thing",
    status: str | None = None,
    entry: str | None = None,
) -> str:
    lines = [f"api: {api}", f"summary: {summary}", "example: run it", f"effects: {effects}"]
    if entry is not None:
        lines.append(f"entry: {entry}")
    if status is not None:
        lines.append(f"status: {status}")
    return "\n".join(lines) + "\n"


@pytest.fixture(autouse=True)
def _no_real_config(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(reg, "disabled_ids", lambda: frozenset())


@pytest.fixture
def roots(tmp_path: Path) -> dict[str, Root]:
    built_in = tmp_path / "builtin"
    installed = tmp_path / "installed"
    user = tmp_path / "user"
    project = tmp_path / "project"
    for folder in (built_in, installed, user, project):
        folder.mkdir()
    return {
        "built-in": Root("built-in", built_in, True, "source tree"),
        "installed": Root("installed", installed, True, "--pack-root"),
        "user": Root("user", user, True, "user"),
        "project": Root("project", project, True, "<project>/.astrid/packs"),
    }


def _registry(roots: dict[str, Root], tmp_path: Path, discover: Any) -> ExtensionRegistry:
    return ExtensionRegistry(
        roots=list(roots.values()),
        sdk_root=tmp_path / "no-sdk" / "extensions",
        discover=discover,
    )


def _pack(root: Path, pack_id: str) -> Path:
    folder = root / pack_id
    folder.mkdir(parents=True, exist_ok=True)
    return folder


def test_staged_admission_preserves_import_cycle_baseline():
    checkout = Path(__file__).resolve().parents[3]
    result = subprocess.run(
        [sys.executable, "-m", "scripts.reshape.import_cycles", "--baseline",
         "scripts/reshape/baselines/import_cycles.json"],
        cwd=checkout, capture_output=True, text=True, check=False,
        env={**os.environ, "PYTHONPATH": os.pathsep.join(
            [str(checkout), os.environ.get("PYTHONPATH", "")])},
    )
    assert result.returncode == 0, result.stdout + result.stderr
    assert "cross-package 2-cycles: 8" in result.stdout


@pytest.mark.parametrize("first_import", ["astrid.core.extensions.model", "astrid.pack_validation"])
def test_staged_parser_imports_metadata_without_registry(tmp_path, first_import):
    # A fresh interpreter catches package-facade back edges as well as direct
    # parser imports, independently of this module's already-loaded registry.
    result = subprocess.run(
        [sys.executable, "-c", """
import importlib
import sys
from pathlib import Path

class NoRegistry:
    def find_spec(self, fullname, path=None, target=None):
        if (fullname in {"astrid.core.extensions.registry", "astrid.core.extensions.scopes"}
                or fullname == "astrid.core.pack" or fullname.startswith("astrid.core.pack.")):
            raise AssertionError(f"metadata parsing imported {fullname}")

guard = NoRegistry()
sys.meta_path.insert(0, guard)
importlib.import_module(sys.argv[2])
from astrid.core.extensions.model import Quarantined
from astrid import pack_validation

assert pack_validation.parse_staged_candidate({}, sdk_root=Path(sys.argv[1])) == ()
assert "astrid.core.extensions.registry" not in sys.modules
sys.meta_path.remove(guard)

from astrid.core import extensions
from astrid.core.extensions import registry

assert registry.parse_staged_candidate is pack_validation.parse_staged_candidate
assert pack_validation._DEFAULT_SDK_ROOT == (
    Path(extensions.__file__).resolve().parents[2] / "sdk" / "timeline" / "extensions"
)
for name in ("Disabled", "ExtensionRegistry", "ExtensionUnavailable", "Shadowed"):
    assert name in extensions.__all__ and name in dir(extensions)
    assert getattr(extensions, name) is getattr(registry, name)
try:
    extensions.missing_extension_export
except AttributeError:
    pass
else:
    raise AssertionError("unknown extension exports must raise AttributeError")
""", str(tmp_path / "no-sdk"), first_import],
        capture_output=True, text=True, check=False,
    )
    assert result.returncode == 0, result.stdout + result.stderr


def test_staged_candidate_parse_reports_problems_without_activation(tmp_path, monkeypatch):
    owner = _pack(tmp_path / "candidate", "owner")
    provider = _pack(tmp_path / "candidate", "provider")
    marker = tmp_path / "activated"
    _write(owner / "extensions/points/widget.yaml", POINT_PROTOCOL)
    _write(owner / "extensions/points/proto.py", f"open({str(marker)!r}, 'w').close()\n")
    _write(provider / "extensions/owner.widget/good.yaml", _contribution(entry="entry.py"))
    _write(provider / "extensions/owner.widget/entry.py", f"open({str(marker)!r}, 'w').close()\n")
    bad = _write(provider / "extensions/owner.widget/bad.yaml", _contribution(api=2))
    broken = _write(provider / "extensions/points/broken.yaml", "version: [\n")
    unknown = _write(provider / "extensions/absent.widget/missing.yaml", _contribution())
    packs = {
        "owner": (owner, {"version": "1.0.0", "dependencies": {}}),
        "provider": (provider, {"version": "1.0.0", "dependencies": {"packs": ["owner"]}}),
    }

    def forbidden(*args, **kwargs):
        raise AssertionError("staged parsing must not discover, read live config or activate")

    monkeypatch.setattr(ExtensionRegistry, "load", forbidden)
    monkeypatch.setattr(reg, "_import_ref", forbidden)
    monkeypatch.setattr(reg, "disabled_ids", forbidden)
    problems = reg.parse_staged_candidate(packs, sdk_root=tmp_path / "no-sdk")

    assert {p.path for p in problems} == {bad, broken, unknown}
    assert {p.id for p in problems} == {"provider.bad", "provider.broken", "provider.missing"}
    assert all(isinstance(p, Quarantined) and p.error and p.fix for p in problems)
    assert "api 2" in next(p.error for p in problems if p.path == bad)
    assert not marker.exists()
    bad.unlink()
    broken.unlink()
    unknown.unlink()
    assert reg.parse_staged_candidate(packs, sdk_root=tmp_path / "no-sdk") == ()
    assert not marker.exists()


def test_staged_candidate_requires_direct_point_owner_dependency(tmp_path):
    owner = _pack(tmp_path, "owner")
    middle = _pack(tmp_path, "middle")
    provider = _pack(tmp_path, "provider")
    _write(owner / "extensions/points/widget.yaml", POINT_DATA)
    _write(middle / "extensions/owner.widget/middle.yaml", _contribution())
    target = _write(provider / "extensions/owner.widget/leaf.yaml", _contribution())
    packs = {
        "owner": (owner, {"dependencies": {}}),
        "middle": (middle, {"dependencies": {"packs": ["owner"]}}),
        "provider": (provider, {"dependencies": {"packs": ["middle"]}}),
    }
    problems = reg.parse_staged_candidate(packs, sdk_root=tmp_path / "no-sdk")
    assert len(problems) == 1
    assert problems[0].path == target
    assert problems[0].id == "provider.leaf"
    assert "owner.widget" in problems[0].error
    assert "dependencies.packs" in problems[0].fix and "owner" in problems[0].fix
    packs["provider"][1]["dependencies"]["packs"].append("owner")
    assert reg.parse_staged_candidate(packs, sdk_root=tmp_path / "no-sdk") == ()


def test_staged_candidate_uses_only_own_sdk_and_admitted_core_exceptions(tmp_path):
    provider = _pack(tmp_path / "candidate", "provider")
    core = _pack(tmp_path / "bundled", "generation")
    sdk_root = tmp_path / "sdk/extensions"
    _write(provider / "extensions/points/own.yaml", POINT_DATA)
    _write(core / "extensions/points/engine.yaml", POINT_DATA)
    _write(sdk_root / "points/operation.yaml", POINT_DATA)
    for point, key in (("provider.own", "own"), ("timeline.operation", "sdk"),
                       ("generation.engine", "core")):
        _write(provider / "extensions" / point / f"{key}.yaml", _contribution())
    packs = {"provider": (provider, {"dependencies": {}})}
    assert reg.parse_staged_candidate(
        packs, core_points={"generation": core}, sdk_root=sdk_root) == ()

    # A pack's spelling or an origin label is not a bundled-core exemption.
    packs["generation"] = (core, {"dependencies": {}, "origin": "core"})
    problems = reg.parse_staged_candidate(packs, sdk_root=sdk_root)
    assert len(problems) == 1
    assert problems[0].id == "provider.core"
    assert "generation" in problems[0].fix and "dependencies.packs" in problems[0].fix


def test_staged_admission_requires_dependency_on_bundled_noncore_owner(tmp_path):
    provider = _pack(tmp_path / "candidate", "provider")
    owner = _pack(tmp_path / "bundled", "h3_av")
    _write(owner / "extensions/points/provider.yaml", POINT_DATA)
    target = _write(provider / "extensions/h3_av.provider/item.yaml", _contribution())
    packs = {"provider": (provider, {"dependencies": {"packs": []}})}
    problems = reg.parse_staged_candidate(packs, core_points={"h3_av": owner})
    assert len(problems) == 1
    assert problems[0].path == target
    assert "h3_av" in problems[0].fix and "dependencies.packs" in problems[0].fix
    packs["provider"][1]["dependencies"]["packs"].append("h3_av")
    assert reg.parse_staged_candidate(packs, core_points={"h3_av": owner}) == ()


def test_valid_point_and_contribution(roots, tmp_path):
    alpha = _pack(roots["installed"].path, "alpha")
    _write(alpha / "extensions" / "points" / "widget.yaml", POINT_DATA)
    _write(alpha / "extensions" / "alpha.widget" / "one.yaml", _contribution())
    reg_ = _registry(roots, tmp_path, _fake_discover(_Record("alpha", alpha, "2.0.0"))).load()

    assert [p.id for p in reg_.points()] == ["alpha.widget"]
    found = reg_.contributions("alpha.widget")
    assert [c.id for c in found] == ["alpha.one"]
    assert found[0].scope == "installed"
    assert found[0].version == "2.0.0"  # the pack version is the default
    assert reg_.problems() == []


def test_broken_yaml_is_quarantined_with_a_fix(roots, tmp_path):
    alpha = _pack(roots["installed"].path, "alpha")
    _write(alpha / "extensions" / "points" / "widget.yaml", POINT_DATA)
    _write(alpha / "extensions" / "alpha.widget" / "bad.yaml", "api: [1\n  summary: :\n")
    reg_ = _registry(roots, tmp_path, _fake_discover(_Record("alpha", alpha))).load()

    assert reg_.contributions("alpha.widget") == []
    quarantined = [p for p in reg_.problems() if isinstance(p, Quarantined)]
    assert [q.id for q in quarantined] == ["alpha.bad"]
    assert "yaml" in quarantined[0].error and quarantined[0].fix
    with pytest.raises(ExtensionUnavailable) as caught:
        reg_.resolve("alpha.widget", "alpha.bad")
    assert caught.value.reason == "quarantined"
    assert caught.value.fix == quarantined[0].fix


def test_broken_import_fails_at_entry_not_at_load(roots, tmp_path):
    alpha = _pack(roots["installed"].path, "alpha")
    marker = tmp_path / "imported.marker"
    _write(alpha / "extensions" / "points" / "widget.yaml", POINT_PROTOCOL)
    _write(alpha / "extensions" / "points" / "proto.py", "class Op:\n    pass\n")
    _write(
        alpha / "extensions" / "alpha.widget" / "boom.yaml",
        _contribution(effects="read", entry="boom.py"),
    )
    _write(
        alpha / "extensions" / "alpha.widget" / "boom.py",
        f"open({str(marker)!r}, 'w').close()\nraise RuntimeError('import failed')\n",
    )
    reg_ = _registry(roots, tmp_path, _fake_discover(_Record("alpha", alpha))).load()

    assert not marker.exists(), "load() must not import contribution code"
    assert [c.id for c in reg_.contributions("alpha.widget")] == ["alpha.boom"]
    contribution = reg_.resolve("alpha.widget", "boom")
    with pytest.raises(ExtensionUnavailable) as caught:
        reg_.entry(contribution)
    assert caught.value.reason == "quarantined"
    assert "import failed" in str(caught.value)
    assert marker.exists()
    assert any(isinstance(p, Quarantined) and p.id == "alpha.boom" for p in reg_.problems())


def test_bad_signature_fails_the_protocol_check(roots, tmp_path):
    alpha = _pack(roots["installed"].path, "alpha")
    _write(alpha / "extensions" / "points" / "op.yaml", POINT_PROTOCOL)
    _write(alpha / "extensions" / "points" / "proto.py", PROTOCOL_PY)
    _write(
        alpha / "extensions" / "alpha.op" / "good.yaml",
        _contribution(effects="read", entry="good.py"),
    )
    _write(
        alpha / "extensions" / "alpha.op" / "good.py",
        "def apply(model, args, **extra):\n    return 'ok'\n",
    )
    _write(
        alpha / "extensions" / "alpha.op" / "bad.yaml",
        _contribution(effects="read", entry="bad.py"),
    )
    _write(alpha / "extensions" / "alpha.op" / "bad.py", "def apply(model):\n    return 'no'\n")
    reg_ = _registry(roots, tmp_path, _fake_discover(_Record("alpha", alpha))).load()

    good = reg_.resolve("alpha.op", "good")
    assert reg_.entry(good).apply(1, 2, x=3) == "ok"
    with pytest.raises(ExtensionUnavailable) as caught:
        reg_.entry(reg_.resolve("alpha.op", "bad"))
    assert caught.value.reason == "quarantined"
    assert "protocol" in str(caught.value)
    assert "(model, args)" in caught.value.fix


def test_incompatible_api_is_reported_as_incompatible(roots, tmp_path):
    alpha = _pack(roots["installed"].path, "alpha")
    _write(alpha / "extensions" / "points" / "widget.yaml", POINT_DATA)
    _write(alpha / "extensions" / "alpha.widget" / "future.yaml", _contribution(api=9))
    reg_ = _registry(roots, tmp_path, _fake_discover(_Record("alpha", alpha))).load()

    assert reg_.contributions("alpha.widget") == []
    with pytest.raises(ExtensionUnavailable) as caught:
        reg_.resolve("alpha.widget", "future")
    assert caught.value.reason == "incompatible"
    assert "api" in caught.value.fix


def test_unknown_point_lists_the_known_points(roots, tmp_path):
    alpha = _pack(roots["installed"].path, "alpha")
    _write(alpha / "extensions" / "points" / "widget.yaml", POINT_DATA)
    _write(alpha / "extensions" / "ghost.thing" / "lost.yaml", _contribution())
    reg_ = _registry(roots, tmp_path, _fake_discover(_Record("alpha", alpha))).load()

    lost = [p for p in reg_.problems() if isinstance(p, Quarantined) and p.id == "alpha.lost"]
    assert len(lost) == 1
    assert "unknown point 'ghost.thing'" in lost[0].error
    assert "known points: alpha.widget" in lost[0].error


def test_broken_point_quarantines_its_contributions(roots, tmp_path):
    alpha = _pack(roots["installed"].path, "alpha")
    _write(alpha / "extensions" / "points" / "widget.yaml", "description: missing fields\n")
    _write(alpha / "extensions" / "alpha.widget" / "one.yaml", _contribution())
    reg_ = _registry(roots, tmp_path, _fake_discover(_Record("alpha", alpha))).load()

    assert reg_.points() == []
    ids = {p.id for p in reg_.problems() if isinstance(p, Quarantined)}
    assert {"alpha.widget", "alpha.one"} <= ids


def test_project_shadows_installed_short_name_is_reported(roots, tmp_path):
    ia = _pack(roots["installed"].path, "ia")
    pa = _pack(roots["project"].path, "pa")
    _write(ia / "extensions" / "points" / "surface.yaml", POINT_DATA)
    _write(ia / "extensions" / "ia.surface" / "grain.yaml", _contribution())
    _write(pa / "extensions" / "ia.surface" / "grain.yaml", _contribution())
    reg_ = _registry(roots, tmp_path, _fake_discover(_Record("ia", ia), _Record("pa", pa))).load()

    assert reg_.resolve("ia.surface", "grain").id == "pa.grain"
    assert reg_.resolve("ia.surface", "ia.grain").id == "ia.grain"
    shadows = [p for p in reg_.problems() if isinstance(p, Shadowed)]
    assert shadows == [
        Shadowed(
            id="ia.grain",
            point="ia.surface",
            winner="pa.grain",
            loser_scope="installed",
            loser_path=ia / "extensions" / "ia.surface" / "grain.yaml",
        )
    ]


def test_contribution_named_like_a_builtin_keeps_the_builtin_short_name(roots, tmp_path):
    core = _pack(roots["built-in"].path, "core")
    proj = _pack(roots["project"].path, "proj")
    _write(core / "extensions" / "points" / "op.yaml", POINT_DATA)
    _write(core / "extensions" / "core.op" / "opacity.yaml", _contribution())
    _write(proj / "extensions" / "core.op" / "opacity.yaml", _contribution())
    reg_ = _registry(
        roots, tmp_path, _fake_discover(_Record("core", core), _Record("proj", proj))
    ).load()

    assert reg_.resolve("core.op", "opacity").id == "core.opacity"
    assert reg_.resolve("core.op", "proj.opacity").id == "proj.opacity"
    assert (
        Shadowed(
            id="proj.opacity",
            point="core.op",
            winner="core.opacity",
            loser_scope="project",
            loser_path=proj / "extensions" / "core.op" / "opacity.yaml",
        )
        in reg_.problems()
    )


def test_disabled_is_listed_and_refused(roots, tmp_path, monkeypatch):
    alpha = _pack(roots["installed"].path, "alpha")
    _write(alpha / "extensions" / "points" / "widget.yaml", POINT_DATA)
    _write(alpha / "extensions" / "alpha.widget" / "one.yaml", _contribution())
    _write(alpha / "extensions" / "alpha.widget" / "two.yaml", _contribution())
    monkeypatch.setattr(reg, "disabled_ids", lambda: frozenset({"alpha.one"}))
    reg_ = _registry(roots, tmp_path, _fake_discover(_Record("alpha", alpha))).load()

    assert [c.id for c in reg_.contributions("alpha.widget")] == ["alpha.two"]
    disabled = [p for p in reg_.problems() if isinstance(p, Disabled)]
    assert [d.id for d in disabled] == ["alpha.one"]
    with pytest.raises(ExtensionUnavailable) as caught:
        reg_.resolve("alpha.widget", "one")
    assert caught.value.reason == "disabled"
    assert "[extensions] disable" in caught.value.fix


def test_experimental_is_hidden_unless_asked_but_still_resolves(roots, tmp_path):
    alpha = _pack(roots["installed"].path, "alpha")
    _write(alpha / "extensions" / "points" / "widget.yaml", POINT_DATA)
    _write(alpha / "extensions" / "alpha.widget" / "steady.yaml", _contribution())
    _write(
        alpha / "extensions" / "alpha.widget" / "trial.yaml", _contribution(status="experimental")
    )
    reg_ = _registry(roots, tmp_path, _fake_discover(_Record("alpha", alpha))).load()

    assert [c.id for c in reg_.contributions("alpha.widget")] == ["alpha.steady"]
    both = reg_.contributions("alpha.widget", include_experimental=True)
    assert [c.id for c in both] == ["alpha.steady", "alpha.trial"]
    assert reg_.resolve("alpha.widget", "trial").id == "alpha.trial"


def test_resolve_by_short_and_qualified_name_and_unknown(roots, tmp_path):
    alpha = _pack(roots["installed"].path, "alpha")
    _write(alpha / "extensions" / "points" / "widget.yaml", POINT_DATA)
    _write(alpha / "extensions" / "alpha.widget" / "one.yaml", _contribution())
    reg_ = _registry(roots, tmp_path, _fake_discover(_Record("alpha", alpha))).load()

    assert reg_.resolve("alpha.widget", "one") is reg_.resolve("alpha.widget", "alpha.one")
    with pytest.raises(ExtensionUnavailable) as caught:
        reg_.resolve("alpha.widget", "nothing")
    assert caught.value.reason == "unknown"
    assert "one" in caught.value.fix


def test_entry_of_a_data_only_contribution_is_none(roots, tmp_path):
    alpha = _pack(roots["installed"].path, "alpha")
    _write(alpha / "extensions" / "points" / "widget.yaml", POINT_DATA)
    _write(alpha / "extensions" / "alpha.widget" / "one.yaml", _contribution())
    reg_ = _registry(roots, tmp_path, _fake_discover(_Record("alpha", alpha))).load()

    assert reg_.entry(reg_.resolve("alpha.widget", "one")) is None


def test_duplicate_qualified_id_across_scopes_keeps_the_highest_scope(roots, tmp_path):
    installed = _pack(roots["installed"].path, "dup")
    project = _pack(roots["project"].path, "dup")
    _write(installed / "extensions" / "points" / "widget.yaml", POINT_DATA)
    _write(installed / "extensions" / "dup.widget" / "one.yaml", _contribution(summary="old"))
    _write(project / "extensions" / "dup.widget" / "one.yaml", _contribution(summary="new"))
    reg_ = _registry(
        roots, tmp_path, _fake_discover(_Record("dup", installed), _Record("dup", project))
    ).load()

    found = reg_.contributions("dup.widget")
    assert [c.summary for c in found] == ["new"]
    assert found[0].scope == "project"
    assert any(isinstance(p, Shadowed) and p.id == "dup.one" for p in reg_.problems())


def test_mtime_cache_skips_reparse_until_a_manifest_changes(roots, tmp_path, monkeypatch):
    from astrid import pack_validation

    alpha = _pack(roots["installed"].path, "alpha")
    _write(alpha / "extensions" / "points" / "widget.yaml", POINT_DATA)
    one = _write(alpha / "extensions" / "alpha.widget" / "one.yaml", _contribution())
    _write(alpha / "extensions" / "alpha.widget" / "two.yaml", _contribution())
    counts = {"point": 0, "contribution": 0}
    real_point, real_contribution = reg.parse_point, reg.parse_contribution

    def counting_point(*args: Any, **kwargs: Any):
        counts["point"] += 1
        return real_point(*args, **kwargs)

    def counting_contribution(*args: Any, **kwargs: Any):
        counts["contribution"] += 1
        return real_contribution(*args, **kwargs)

    monkeypatch.setattr(pack_validation, "parse_point", counting_point)
    monkeypatch.setattr(pack_validation, "parse_contribution", counting_contribution)
    reg_ = _registry(roots, tmp_path, _fake_discover(_Record("alpha", alpha)))

    reg_.load()
    assert counts == {"point": 1, "contribution": 2}
    reg_.load()
    assert counts == {"point": 1, "contribution": 2}, "a second load() must not re-parse"

    stat = one.stat()
    os.utime(one, ns=(stat.st_atime_ns, stat.st_mtime_ns + 5_000_000_000))
    reg_.load()
    assert counts == {"point": 2, "contribution": 4}, "touching a manifest must re-parse the packs"

    reg_.load()
    assert counts == {"point": 2, "contribution": 4}, "and then the cache holds again"

    reg_.load(refresh=True)
    assert counts == {"point": 3, "contribution": 6}


def test_one_hundred_manifests_load_within_budget(roots, tmp_path):
    alpha = _pack(roots["installed"].path, "alpha")
    _write(alpha / "extensions" / "points" / "widget.yaml", POINT_DATA)
    for index in range(100):
        _write(
            alpha / "extensions" / "alpha.widget" / f"item-{index:03d}.yaml",
            _contribution(summary=f"item number {index}"),
        )
    discover = _fake_discover(_Record("alpha", alpha))
    reg_ = _registry(roots, tmp_path, discover)

    reg_.load()
    reg_.load()

    assert len(reg_.contributions("alpha.widget")) == 100
    assert len(discover.calls) == 2, "each load discovers the configured pack roots"


def test_discover_is_called_with_the_non_builtin_roots(roots, tmp_path):
    alpha = _pack(roots["user"].path, "alpha")
    _write(alpha / "extensions" / "points" / "widget.yaml", POINT_DATA)
    discover = _fake_discover(_Record("alpha", alpha))
    reg_ = _registry(roots, tmp_path, discover).load()

    assert str(roots["user"].path) in discover.calls[0]["extra_pack_roots"]
    assert str(roots["built-in"].path) not in discover.calls[0]["extra_pack_roots"]
    assert [p.id for p in reg_.points()] == ["alpha.widget"]
    assert reg_.points()[0].path == alpha / "extensions" / "points" / "widget.yaml"


def test_pack_shaped_points_cannot_claim_a_reserved_owner(roots, tmp_path):
    rogue = _pack(roots["installed"].path, "timeline")
    _write(rogue / "extensions" / "points" / "sneaky.yaml", POINT_DATA)
    reg_ = _registry(roots, tmp_path, _fake_discover(_Record("timeline", rogue))).load()

    assert reg_.points() == []
    reserved = [p for p in reg_.problems() if isinstance(p, Quarantined)]
    assert any("reserved namespace" in q.error for q in reserved)


def test_workflow_contribution_registers_ready_root_entries_build_and_after_outputs(roots, tmp_path):
    """Plan 32 T6: the vibecomfy.workflows point carries a ready root, thin entries, build and after_outputs."""
    from astrid.core.generation import workflows

    source = Path(__file__).resolve().parents[3] / "astrid/packs/vibecomfy/extensions/points"
    vibe = _pack(roots["installed"].path, "vibecomfy")
    for name in ("workflows.yaml", "workflows.schema.json"):
        _write(vibe / "extensions" / "points" / name, (source / name).read_text(encoding="utf-8"))
    (vibe / "ready" / "minimax").mkdir(parents=True)
    _write(vibe / "extensions" / "vibecomfy.workflows" / "minimax.yaml",
           _contribution() + "ready_root: ../../ready\n"
           "entries:\n"
           "  - {id: minimax-h3, kind: video, modes: [t2v], bundle: minimax, needs: [], binds: {}, defaults: {}}\n"
           "build: hooks.py:build\nafter_outputs: hooks.py:after_outputs\n")
    _write(vibe / "extensions" / "vibecomfy.workflows" / "hooks.py",
           "def build(inputs, files, out):\n    return {'workflow': 'W', 'bindings': {}, 'plan': 'p'}\n"
           "def after_outputs(job_dir, inputs, files, outputs):\n    return outputs\n")
    reg_ = _registry(roots, tmp_path, _fake_discover(_Record("vibecomfy", vibe))).load()
    assert reg_.problems() == []

    (contribution,) = workflows.contributions(reg_)
    registered = []
    api = SimpleNamespace(register_ready_root=registered.append)
    assert workflows.register_ready_roots(reg_, lambda: api) == [(vibe / "ready").resolve()]
    assert registered == [(vibe / "ready").resolve()]

    (entry,) = workflows.workflow_entries(reg_)
    assert (entry["id"], entry["kind"], entry["modes"]) == ("minimax-h3", "video", ["t2v"])
    assert entry["bundle"] == str((vibe / "ready" / "minimax").resolve())
    assert set(entry["hooks"]) == {"build", "after_outputs"}
    assert entry["hooks"]["build"]({}, {}, None)["plan"] == "p"
    assert entry["hooks"]["after_outputs"](None, {}, {}, ["o"]) == ["o"]
    assert workflows.hook(reg_, contribution, "build") is not None


def test_workflow_contribution_hooks_are_optional_and_refs_stay_in_the_pack(roots, tmp_path):
    from astrid.core.generation import workflows

    source = Path(__file__).resolve().parents[3] / "astrid/packs/vibecomfy/extensions/points"
    vibe = _pack(roots["installed"].path, "vibecomfy")
    for name in ("workflows.yaml", "workflows.schema.json"):
        _write(vibe / "extensions" / "points" / name, (source / name).read_text(encoding="utf-8"))
    _write(vibe / "extensions" / "vibecomfy.workflows" / "plain.yaml", _contribution() + "ready_root: ready\n")
    _write(vibe / "extensions" / "vibecomfy.workflows" / "escape.yaml",
           _contribution() + "ready_root: ../../../../outside\n")
    reg_ = _registry(roots, tmp_path, _fake_discover(_Record("vibecomfy", vibe))).load()
    by_key = {c.key: c for c in workflows.contributions(reg_)}
    assert workflows.hooks(reg_, by_key["plain"]) == {}
    with pytest.raises(Exception, match="escapes"):
        workflows.ready_root(by_key["escape"])


def test_h3_contribution_registers_build_and_after_outputs(roots, tmp_path, steerable_motion_host):
    """Plan 32 T6b-1: the stock host is one pack with one vibecomfy.workflows contribution."""
    import yaml

    from astrid.core.generation import workflows
    from tests.helpers.steerable_motion import FIXTURE, HOST

    built_in = Path(__file__).resolve().parents[3] / "astrid/packs"
    h3_pack = yaml.safe_load((FIXTURE / HOST / "pack.yaml").read_text(encoding="utf-8"))
    assert h3_pack["dependencies"]["packs"] == ["vibecomfy"]

    packs = {}
    for name, source in (("vibecomfy", built_in / "vibecomfy"), (HOST, FIXTURE / HOST)):
        packs[name] = _pack(roots["installed"].path, name)
        for path in (source / "extensions").rglob("*"):
            if path.is_file() and ("points" in path.parts or name == HOST):
                _write(packs[name] / path.relative_to(source), path.read_text(encoding="utf-8"))
    for folder in ("native_v2v_discovery", "profiles"):
        (packs[HOST] / "workflows" / folder).mkdir(parents=True)
    reg_ = _registry(roots, tmp_path, _fake_discover(
        _Record("vibecomfy", packs["vibecomfy"]), _Record(HOST, packs[HOST]))).load()
    assert reg_.problems() == []

    (contribution,) = workflows.contributions(reg_)
    assert contribution.id == f"{HOST}.h3"
    assert workflows.ready_root(contribution) == (packs[HOST] / "workflows").resolve()
    (entry,) = workflows.workflow_entries(reg_)
    assert (entry["id"], entry["kind"]) == ("h3", "video")
    assert entry["modes"] == ["i2v", "v2v", "video-edit"]
    assert set(entry["hooks"]) == {"build", "after_outputs"}
    assert entry["hooks"]["build"].__name__ == "build"
    assert entry["hooks"]["after_outputs"].__name__ == "after_outputs"


@pytest.mark.parametrize("cached", [False, True])
def test_retained_entry_refuses_current_disabled_state(roots, tmp_path, monkeypatch, cached):
    """116-P1: a previously resolved object is not continuing activation authority."""
    alpha = _pack(roots["installed"].path, "alpha")
    marker = tmp_path / "activated"
    _write(alpha / "extensions/points/widget.yaml", POINT_PROTOCOL)
    _write(alpha / "extensions/points/proto.py", "class Op:\n    pass\n")
    _write(alpha / "extensions/alpha.widget/one.yaml", _contribution(entry="entry.py"))
    _write(alpha / "extensions/alpha.widget/entry.py",
           f"from pathlib import Path\nPath({str(marker)!r}).write_text('activated')\n")
    registry = _registry(roots, tmp_path, _fake_discover(_Record("alpha", alpha))).load()
    retained = registry.resolve("alpha.widget", "alpha.one")
    assert not marker.exists()
    if cached:
        registry.entry(retained)
        assert marker.read_text() == "activated"
        marker.unlink()
    monkeypatch.setattr(reg, "disabled_ids", lambda: frozenset({"alpha.one"}))
    registry.load()
    assert registry.contributions("alpha.widget") == []
    with pytest.raises(ExtensionUnavailable) as caught:
        registry.resolve("alpha.widget", "alpha.one")
    assert caught.value.reason == "disabled"

    with pytest.raises(ExtensionUnavailable) as caught:
        registry.entry(retained)
    assert caught.value.reason == "disabled"
    assert not marker.exists(), "disabled provider code must not be imported"


@pytest.mark.parametrize("change", ["manifest", "removed", "incompatible", "relocated"])
def test_retained_entry_refuses_changed_effective_identity(roots, tmp_path, change):
    """116-P1: reject a stale manifest/path, even after the caller refreshes metadata."""
    import shutil

    alpha = _pack(roots["installed"].path, "alpha")
    marker = tmp_path / "activated"
    _write(alpha / "extensions/points/widget.yaml", POINT_PROTOCOL)
    _write(alpha / "extensions/points/proto.py", "class Op:\n    pass\n")
    manifest = _write(alpha / "extensions/alpha.widget/one.yaml", _contribution(entry="entry.py"))
    _write(alpha / "extensions/alpha.widget/entry.py",
           f"from pathlib import Path\nPath({str(marker)!r}).write_text('activated')\n")
    records = [_Record("alpha", alpha)]
    registry = _registry(roots, tmp_path, lambda **_kwargs: list(records)).load()
    retained = registry.resolve("alpha.widget", "alpha.one")
    if change == "manifest":
        manifest.write_text(_contribution(entry="entry.py", summary="replacement"))
    elif change == "removed":
        manifest.unlink()
    elif change == "incompatible":
        manifest.write_text(_contribution(entry="entry.py", api=2))
    else:
        replacement = roots["project"].path / "alpha"
        shutil.copytree(alpha, replacement)
        records[:] = [_Record("alpha", replacement)]
    registry.load(refresh=True)
    assert not marker.exists(), "metadata refresh must not activate a provider"
    if change in {"manifest", "relocated"}:
        current = registry.resolve("alpha.widget", "alpha.one")
        assert (current.path, current.digest) != (retained.path, retained.digest)
    else:
        with pytest.raises(ExtensionUnavailable):
            registry.resolve("alpha.widget", "alpha.one")

    with pytest.raises(ExtensionUnavailable):
        registry.entry(retained)
    assert not marker.exists(), "stale provider code must not be imported"


def test_runtime_failed_contribution_is_excluded_from_metadata_projection(roots, tmp_path):
    """116-P1: listing cannot advertise an entry that current activation quarantined."""
    alpha = _pack(roots["installed"].path, "alpha")
    _write(alpha / "extensions/points/widget.yaml", POINT_PROTOCOL)
    _write(alpha / "extensions/points/proto.py", "class Op:\n    pass\n")
    _write(alpha / "extensions/alpha.widget/broken.yaml", _contribution(entry="broken.py"))
    _write(alpha / "extensions/alpha.widget/broken.py", "raise RuntimeError('provider failed')\n")
    _write(alpha / "extensions/alpha.widget/good.yaml", _contribution(entry="good.py"))
    _write(alpha / "extensions/alpha.widget/good.py", "value = 'unchanged'\n")
    registry = _registry(roots, tmp_path, _fake_discover(_Record("alpha", alpha))).load()
    broken = registry.resolve("alpha.widget", "alpha.broken")
    with pytest.raises(ExtensionUnavailable, match="provider failed"):
        registry.entry(broken)
    with pytest.raises(ExtensionUnavailable, match="provider failed"):
        registry.resolve("alpha.widget", "alpha.broken")
    assert registry.entry(registry.resolve("alpha.widget", "alpha.good")).value == "unchanged"
    assert [row.id for row in registry.contributions("alpha.widget")] == ["alpha.good"]


def test_workflow_hook_refuses_current_disabled_contribution(roots, tmp_path, monkeypatch):
    """116-P1: the existing workflow hook path must honor the same current admission."""
    from astrid.core.generation import workflows

    source = Path(__file__).resolve().parents[3] / "astrid/packs/vibecomfy/extensions/points"
    vibe = _pack(roots["installed"].path, "vibecomfy")
    marker = tmp_path / "hook-imported"
    for name in ("workflows.yaml", "workflows.schema.json"):
        _write(vibe / "extensions/points" / name, (source / name).read_text(encoding="utf-8"))
    _write(vibe / "extensions/vibecomfy.workflows/example.yaml",
           _contribution() + "ready_root: ready\nbuild: hooks.py:build\n")
    _write(vibe / "extensions/vibecomfy.workflows/hooks.py",
           f"from pathlib import Path\nPath({str(marker)!r}).write_text('imported')\n"
           "def build(inputs, files, out):\n    return {}\n")
    registry = _registry(roots, tmp_path, _fake_discover(_Record("vibecomfy", vibe))).load()
    retained = registry.resolve("vibecomfy.workflows", "vibecomfy.example")
    assert not marker.exists()
    monkeypatch.setattr(reg, "disabled_ids", lambda: frozenset({"vibecomfy.example"}))
    registry.load()
    assert workflows.contributions(registry) == []

    with pytest.raises(ExtensionUnavailable):
        workflows.hook(registry, retained, "build")
    assert not marker.exists(), "a disabled workflow hook must not execute even its module body"
