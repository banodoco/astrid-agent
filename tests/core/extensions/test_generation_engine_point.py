"""Plan 32 T2a: the generation.engine point and its single ComfyUI contribution load through the registry."""

from __future__ import annotations

import inspect

import pytest

from astrid.core.extensions import registry as reg
from astrid.core.extensions.registry import ExtensionRegistry

REQUIRED = ("requirements", "align", "execute")


@pytest.fixture
def registry(monkeypatch: pytest.MonkeyPatch) -> ExtensionRegistry:
    monkeypatch.setattr(reg, "disabled_ids", lambda: frozenset())
    return ExtensionRegistry().load()


def test_generation_engine_point_is_declared_on_the_agent_side(registry: ExtensionRegistry) -> None:
    point = next(p for p in registry.points() if p.id == "generation.engine")
    assert point.side == "agent"
    assert point.protocol is not None
    assert not [p for p in registry.problems() if "generation.engine" in str(getattr(p, "id", ""))]


def test_registry_resolves_comfyui_engine_and_checks_the_protocol(
    registry: ExtensionRegistry,
) -> None:
    contribution = registry.resolve("generation.engine", "comfyui")
    assert contribution.id == "vibecomfy.comfyui"
    engine = registry.entry(contribution)  # runs the protocol check; raises if a method is missing
    for name in REQUIRED:
        assert callable(getattr(engine, name)), name
    params = {n: list(inspect.signature(getattr(engine, n)).parameters) for n in REQUIRED}
    assert params["requirements"] == ["entry", "inputs"]
    assert params["align"] == ["manifest", "mode", "workflow"]
    align_signature = inspect.signature(engine.align)
    align_signature.bind({}, "check")  # the declared two-argument protocol stays valid
    assert align_signature.parameters["workflow"].kind is inspect.Parameter.KEYWORD_ONLY
    assert align_signature.parameters["workflow"].default is None
    assert params["execute"] == ["job"]


def test_probe_is_optional_but_checked_when_present(
    registry: ExtensionRegistry,
) -> None:
    point = next(p for p in registry.points() if p.id == "generation.engine")

    class _Req:
        def requirements(self, entry, inputs): ...
        def align(self, manifest, mode): ...
        def execute(self, job): ...

    registry._check_protocol(point, _Req())  # no probe: still valid

    class _BadProbe(_Req):
        def probe(self): ...

    with pytest.raises(reg._LoadFailure):
        registry._check_protocol(point, _BadProbe())


# Plan 12 E1: a second engine is admitted beside ComfyUI; an engine with no implementation is refused before claim.
import ast  # noqa: E402
from pathlib import Path  # noqa: E402
from types import SimpleNamespace  # noqa: E402

STUB_PACKS = Path(__file__).resolve().parents[2] / "fixtures" / "engines"


@pytest.fixture
def stub_registry(monkeypatch: pytest.MonkeyPatch) -> ExtensionRegistry:
    from astrid.core.generation import entries
    from astrid.core.pack.discovery import ASTRID_PACKS_PATH_ENV

    monkeypatch.setattr(reg, "disabled_ids", lambda: frozenset())
    monkeypatch.setenv(ASTRID_PACKS_PATH_ENV, str(STUB_PACKS))
    entries.engine_table.cache_clear()
    yield ExtensionRegistry().load()
    entries.engine_table.cache_clear()


def test_second_stub_engine_without_comfyui_imports_is_admitted_beside_comfyui(stub_registry) -> None:
    from astrid.core.generation import entries

    contribution = stub_registry.resolve("generation.engine", "stub")
    assert contribution.id == "stub_engine.stub"
    assert stub_registry.resolve("generation.engine", "comfyui").id == "vibecomfy.comfyui"
    engine = stub_registry.entry(contribution)
    for name in REQUIRED:
        assert callable(getattr(engine, name)), name
    table = entries.engine_table()
    assert {"comfyui", "stub"} <= set(table) and table["stub"].name == "stub"
    tree = ast.parse((contribution.path.parent / "stub_engine.py").read_text())
    imported = {alias.name for node in ast.walk(tree) if isinstance(node, ast.Import) for alias in node.names}
    imported |= {node.module for node in ast.walk(tree) if isinstance(node, ast.ImportFrom) and node.module}
    assert not [name for name in imported if "comfy" in name.lower()]


def test_engine_override_without_implementation_is_refused_before_claim(stub_registry, tmp_path) -> None:
    from astrid.core.execution.host_errors import HostError
    from astrid.core.execution.machine_host import run_machine_job_in_scope

    events = []

    class Owner:
        provider_account_ref = "account"

        def get(self, **kwargs):
            events.append(("get", kwargs))

        def begin(self, *args):
            events.append(("claim", args))

    selected = SimpleNamespace(paid=False, lifecycle="retained",
                               for_host=lambda *a, **k: events.append(("transfer", a)))
    for engine, refused in (("absent", True), ("stub", False)):
        events.clear()
        call = lambda: run_machine_job_in_scope(  # noqa: E731
            SimpleNamespace(pack_roots=()), SimpleNamespace(id="vibecomfy.run"), {}, {"kind": "runpod", "engine": engine},
            (Owner(), selected), {}, root=tmp_path, output_root=tmp_path / "out", cancelled=lambda: False,
            cancel_signal=None, task_id="t", attempt_id="a", fence=1, terminal={})
        if refused:
            with pytest.raises(HostError, match="no admitted generation.engine contribution implements 'absent'"):
                call()
            assert events == []  # zero claims and transfers
        else:
            with pytest.raises(Exception):  # proceeds past the engine gate into the (doubled) owner
                call()
            assert events and events[0][0] == "get"


# F3: two contributions that claim one engine name are refused at each boundary, by name, before any
# claim or execution. The registry yields both, so the refusal is the table's, not a caller's.
def _duplicate_engine_packs(root: Path) -> Path:
    """Two admitted packs whose generation.engine contributions claim one engine name.

    Each is a copy of the stub fixture pack, renamed so both are admitted, with the engine's own
    ``name`` set to one shared value: the registry admits two contributions that claim it, which is
    exactly the duplicate :func:`entries.engine_table` refuses.
    """
    import shutil

    source = STUB_PACKS / "stub_engine"
    env_root = root / "dupe-packs"
    for pack_id in ("dupe_alpha", "dupe_beta"):
        pack = env_root / pack_id
        shutil.copytree(source, pack)
        (pack / "pack.yaml").write_text(
            (pack / "pack.yaml").read_text().replace("id: stub_engine", f"id: {pack_id}"))
        engine_dir = pack / "extensions" / "generation.engine"
        (engine_dir / "stub.yaml").rename(engine_dir / f"{pack_id}.yaml")
        (engine_dir / "stub_engine.py").rename(engine_dir / f"{pack_id}.py")
        manifest = engine_dir / f"{pack_id}.yaml"
        manifest.write_text(manifest.read_text().replace("stub_engine.py:ENGINE", f"{pack_id}.py:ENGINE"))
        module = engine_dir / f"{pack_id}.py"
        module.write_text(module.read_text().replace('name = "stub"', 'name = "dupe"'))
    return env_root


@pytest.fixture
def duplicate_engine_registry(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    from astrid.core.generation import entries
    from astrid.core.pack.discovery import ASTRID_PACKS_PATH_ENV

    monkeypatch.setattr(reg, "disabled_ids", lambda: frozenset())
    monkeypatch.setenv(ASTRID_PACKS_PATH_ENV, str(_duplicate_engine_packs(tmp_path)))
    entries.engine_table.cache_clear()
    yield
    entries.engine_table.cache_clear()


def test_duplicate_engine_name_is_refused_before_any_claim(duplicate_engine_registry, tmp_path) -> None:
    """F3: host admission names the duplicated engine and refuses before any claim or execution."""
    from astrid.core.execution.host_errors import HostError
    from astrid.core.execution.machine_host import run_machine_job_in_scope

    events = []

    class Owner:
        provider_account_ref = "account"

        def get(self, **kwargs):
            events.append(("get", kwargs))

        def begin(self, *args):
            events.append(("claim", args))

    selected = SimpleNamespace(paid=False, lifecycle="retained",
                               for_host=lambda *a, **k: events.append(("transfer", a)))
    with pytest.raises(HostError, match="two generation.engine contributions claim engine 'dupe'"):
        run_machine_job_in_scope(
            SimpleNamespace(pack_roots=()), SimpleNamespace(id="vibecomfy.run"), {},
            {"kind": "runpod", "engine": "dupe"}, (Owner(), selected), {},
            root=tmp_path, output_root=tmp_path / "out", cancelled=lambda: False,
            cancel_signal=None, task_id="t", attempt_id="a", fence=1, terminal={})
    assert events == []  # zero claims and transfers: refused before any execution
