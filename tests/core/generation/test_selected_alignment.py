"""F4 selected identity exercised through real align ingress; fake effects only."""
from dataclasses import replace
import hashlib
import json
from types import SimpleNamespace

import pytest

from astrid.core.generation import asset_alignment as alignment
from astrid.core.generation import selected_model_actions as actions
from astrid.core.generation.engine_contracts import IntegrityError
from tests.core.generation.test_generate_align import DATA, fake
from tests.core.generation.test_run_local import FakeCommands, mod
from tests.core.generation.test_managed_preparation import fetch_volume as managed_volume


def manifest_for(fake):
    model = fake.model
    folder, name = model.destination.rsplit("/", 1)
    return {"models_root": str(fake.target.models_root), "extra": {"nodes": []},
        "models": [{"name": name, "subdir": folder, "url": model.url,
                    "size": model.bytes, "sha256": model.sha256}]}


def test_real_cli_engine_check_observe_identical_selected_action(fake, monkeypatch, capsys):
    observed = []
    original = actions.observe_action

    def spy(action, **kwargs):
        result = original(action, **kwargs)
        observed.append(result)
        return result

    monkeypatch.setattr(actions, "observe_action", spy)
    assert alignment.main(SimpleNamespace(entry="fake", all=False, apply=False,
                                         consent=(), json=True)) == 0
    report = json.loads(capsys.readouterr().out)
    commands = FakeCommands()
    engine = mod.ComfyUIEngine(commands, selected_asset_target=fake.target)
    checked = engine.align(manifest_for(fake), "check")
    assert report["entries"][0]["modes"][0]["models"][0]["status"] == "missing"
    assert checked["missing"] == [fake.model.destination]
    assert len(observed) == 2 and observed[0] == observed[1]
    assert observed[0].action.target.interpreter == fake.target.python
    assert observed[0].action.source_url == fake.model.url
    assert observed[0].action.destination == fake.model.destination
    assert not commands.calls and not fake.target.root.exists()


def test_selected_check_verified_present_and_trust_unverified(fake, monkeypatch):
    path = fake.target.models_root / fake.model.destination
    path.parent.mkdir(parents=True)
    path.write_bytes(DATA)
    commands = FakeCommands()
    engine = mod.ComfyUIEngine(commands, selected_asset_target=fake.target)
    assert alignment.align()["entries"][0]["modes"][0]["models"][0]["status"] == "verified"
    assert engine.align(manifest_for(fake), "check")["status"] == "ready"
    monkeypatch.setattr(actions, "observe_action", lambda *a, **k: pytest.fail("trust verified bytes"))
    result = engine.align(manifest_for(fake), "trust")
    assert result["status"] == "unverified" and result["verified"] is False
    assert not commands.calls


@pytest.mark.parametrize("field,value", [
    ("url", "https://models.invalid/immutable/other"),
    ("name", "other.safetensors"),
    ("subdir", "other"),
])
def test_engine_changed_source_or_destination_refuses_before_fetch(fake, field, value):
    manifest = manifest_for(fake)

    class ChangingCommands(FakeCommands):
        def nodes_restore(self, nodes):
            super().nodes_restore(nodes)
            manifest["models"][0][field] = value

    commands = ChangingCommands()
    engine = mod.ComfyUIEngine(commands, selected_asset_target=fake.target)
    with pytest.raises(IntegrityError, match="source or destination changed"):
        engine.align(manifest, "align")
    assert commands.calls == ["nodes restore"]
    assert not fake.target.root.exists()


def test_engine_changed_selected_root_refuses_before_effects(fake):
    manifest = manifest_for(fake)
    manifest["models_root"] += "-other"
    commands = FakeCommands()
    engine = mod.ComfyUIEngine(commands, selected_asset_target=fake.target)
    with pytest.raises(IntegrityError, match="target model destination root changed"):
        engine.align(manifest, "align")
    assert not commands.calls and not fake.target.root.exists()


def test_cli_refuses_changed_source_after_installation_verification(fake, monkeypatch):
    def change(_target, **kwargs):
        fake.manifests[0]["modes"][0]["models"][0] = replace(
            fake.model, url="https://models.invalid/immutable/other")

    monkeypatch.setattr(alignment.ManagedAssetTarget, "verify_installation", change)
    monkeypatch.setattr(alignment, "_fetch_model", lambda *a, **k: pytest.fail("stale action fetched"))
    with pytest.raises(IntegrityError, match="source or destination changed"):
        alignment.align(apply=True, consent=["user_env"])
    assert not fake.target.root.exists()


def test_changed_target_receipt_refused_before_model_write(fake, monkeypatch):
    path = fake.target.root / ".astrid-engine/install.json"
    path.parent.mkdir(parents=True)
    path.write_bytes(b"old")
    target = replace(fake.target, receipt_sha256=hashlib.sha256(b"old").hexdigest())

    def change(_target, **kwargs):
        path.write_bytes(b"new")

    monkeypatch.setattr(alignment.ManagedAssetTarget, "verify_installation", change)
    monkeypatch.setattr(alignment, "_fetch_model", lambda *a, **k: pytest.fail("stale target fetched"))
    with pytest.raises(IntegrityError, match="target receipt changed"):
        alignment.align(target=target, apply=True, consent=["user_env"])
    assert not target.models_root.exists()


def test_conflicting_model_destination_rejected_before_effects(fake):
    manifest = manifest_for(fake)
    manifest["models"].append({**manifest["models"][0], "url": "https://models.invalid/other"})
    commands = FakeCommands()
    engine = mod.ComfyUIEngine(commands, selected_asset_target=fake.target)
    with pytest.raises(IntegrityError, match="Conflicting selected model actions"):
        engine.align(manifest, "align")
    assert not commands.calls and not fake.target.root.exists()


def test_selected_engine_retains_managed_verification_adapter(fake):
    calls = []

    def observe(path, root, digest):
        calls.append((path, root, digest))
        return SimpleNamespace(exists=False, regular=False, symlink=False, bytes=None, sha256=None)

    commands = FakeCommands()
    engine = mod.ComfyUIEngine(commands, selected_asset_target=fake.target)
    engine.selected_asset_observer = observe
    assert engine.align(manifest_for(fake), "check")["missing"] == [fake.model.destination]
    assert calls == [(str(fake.target.models_root / fake.model.destination),
                      str(fake.target.models_root), fake.model.sha256)]
    assert not commands.calls and not fake.target.root.exists()


def test_placement_change_is_not_same_model_action(fake):
    local = actions.SelectedTarget.from_managed(fake.target)
    other = actions.SelectedTarget.from_managed(fake.target, placement_class="runpod")
    with pytest.raises(IntegrityError, match="target, model source or destination changed"):
        actions.require_same_actions(actions.cli_actions(local, fake.manifests),
                                     actions.cli_actions(other, fake.manifests))


def _native_fixture(fake, tmp_path, monkeypatch):
    """Use the normal managed command builder with its supervisor process boundary doubled."""
    import os
    import subprocess
    import sys
    import time
    import vibecomfy
    from pathlib import Path
    from vibecomfy.nodes.core import EmptyImage, SaveImage
    from vibecomfy.security.provenance import Provenance
    from vibecomfy.templates import OutputSpec, ReadyMetadata, new_workflow
    from vibecomfy.workflow_bundle import emit_bundle_with_candidate
    from astrid.core.generation import engine_custody
    from astrid.core.generation.engine_platforms import platform_adapter
    from astrid.core.generation.engine_recipe import load_recipe
    from astrid.core.generation.managed_preparation import ManagedEnginePreparation

    receipt = fake.target.root / '.astrid-engine/install.json'
    receipt.parent.mkdir(parents=True)
    receipt.write_text('{}')
    target = replace(fake.target, receipt_sha256=hashlib.sha256(receipt.read_bytes()).hexdigest())
    models = manifest_for(fake)['models']
    declared = [{'name': m['name'], 'url': m['url'], 'subdir': m['subdir'],
                 'sha256': m['sha256'], 'size_bytes': m['size']} for m in models]
    declared.append({**declared[0], 'name': 'other.bin', 'url': 'https://other.invalid/file'})
    with new_workflow(ReadyMetadata.build(template_id='selected', capability='image', model_assets=declared)) as wf:
        image = EmptyImage(width=16, height=16, batch_size=1, color=0)
        wf.finalize({}, outputs=[OutputSpec(node=SaveImage(images=image.out('IMAGE'), filename_prefix='test'))])
    capsule = tmp_path / 'canonical'
    capsule.mkdir()
    workflow = emit_bundle_with_candidate(wf, capsule / 'workflow.py', Provenance.USER_CONFIRMED, None).python_path
    prep = ManagedEnginePreparation.__new__(ManagedEnginePreparation)
    prep.root, prep.task, prep.attempt = str(target.root), 'selected', 'test'
    prep.deadline, prep.cancelled = time.monotonic() + 40, lambda: False
    prep.recipe = load_recipe('comfyui', 'linux-x86_64-cu130')
    adapter = platform_adapter(prep.recipe.platform)
    prep.adapter = SimpleNamespace(join=adapter.join, venv_python=lambda _: sys.executable)
    prep._canonical_members = {p: hashlib.sha256(p.read_bytes()).hexdigest() for p in capsule.iterdir() if p.is_file()}
    monkeypatch.setattr(engine_custody, '_installed_models_root', lambda *args: str(target.models_root))
    calls = tmp_path / 'urls'
    final = target.models_root / fake.model.destination
    setup = f"""
import sys, httpx
from pathlib import Path
from contextlib import contextmanager
sys.path.insert(0, {str(Path(vibecomfy.__file__).resolve().parents[1])!r})
@contextmanager
def stream(method, url, **kwargs):
    assert url == {fake.model.url!r}
    with Path({str(calls)!r}).open('a') as log:
        print(url, file=log)
    yield httpx.Response(200, content={DATA!r}, request=httpx.Request(method, url))
httpx.stream = stream
"""
    fixture = SimpleNamespace(setup=setup, workflow=workflow, target=target, calls=calls, final=final,
                              receipt=receipt, prep=prep, processes=[])
    def run(request):
        python, isolated, command, program, *args = request.argv
        assert (python, isolated, command) == (target.python, '-I', '-c')
        # The production source starts with a future import. Compile it as a
        # separate module after installing the fake HTTP boundary in the child.
        completed = subprocess.run([python, isolated, command, fixture.setup + '\nexec(compile('
                                    + repr(program) + ', "<native-fetch>", "exec"))', *args],
            env={**os.environ, **request.env}, capture_output=True, text=True, timeout=30)
        fixture.processes.append(completed)
        return SimpleNamespace(stdout=completed.stdout, stderr=completed.stderr,
                               exit_code=completed.returncode, timed_out=False)
    prep.context = SimpleNamespace(run=run)
    commands = mod.VibeComfyCommands(str(workflow), runner=lambda argv: None,
        selected_fetch=lambda rows: prep._command(['fetch', str(workflow)], actions=rows))
    fixture.engine = mod.ComfyUIEngine(commands, selected_asset_target=target)
    return fixture


def test_receipt_worker_and_cli_share_locked_publication(fake, tmp_path, monkeypatch):
    from tests.core.generation.test_generate_align import request_bytes
    c = _native_fixture(fake, tmp_path, monkeypatch)
    manifest = manifest_for(fake)
    assert c.engine.align(manifest, 'align')['fetched'] == [fake.model.destination]
    assert c.final.read_bytes() == DATA
    assert c.calls.read_text().splitlines() == [fake.model.url]
    assert not (c.final.parent / 'other.bin').exists()
    assert c.engine.align(manifest, 'align')['fetched'] == []
    assert len(c.processes) == 1
    trace = []
    cli = alignment.align(target=c.target, apply=True, consent=['user_env'], client=request_bytes(trace))
    assert cli['actions'][0]['action'] == 'skipped' and trace == []


@pytest.mark.parametrize('change', ['source', 'missing-source', 'interpreter', 'capsule', 'receipt-at-publication',
                                    'appeared-at-publication'])
def test_worker_rechecks_binding_and_never_clobbers(fake, tmp_path, monkeypatch, change):
    c = _native_fixture(fake, tmp_path, monkeypatch)
    manifest = manifest_for(fake)
    if change == 'source':
        manifest['models'][0]['url'] += '-changed'
    elif change == 'missing-source':
        manifest['models'][0].pop('url')
    elif change == 'interpreter':
        c.engine.selected_asset_target = replace(c.target, python='/different/interpreter')
        # The supervisor continues to use its original verified interpreter.
    elif change == 'capsule':
        c.setup += f'Path({str(c.workflow)!r}).write_text("different")\n'
    else:
        write = (f'Path({str(c.receipt)!r}).write_text("changed")' if change == 'receipt-at-publication'
                 else f'Path({str(c.final)!r}).write_bytes(b"concurrent")')
        c.setup = c.setup.replace('    yield httpx.Response', '    ' + write + '\n    yield httpx.Response')
    with pytest.raises(IntegrityError, match='step=fetch, reason=model_fetch_failed'):
        c.engine.align(manifest, 'align')
    assert len(c.processes) == 1 and c.processes[0].returncode != 0
    if change == 'appeared-at-publication':
        assert c.final.read_bytes() == b'concurrent'
    else:
        assert not c.final.exists()
    assert c.calls.exists() == (change in ('appeared-at-publication', 'receipt-at-publication'))



def test_managed_prepare_passes_receipt_root_and_effective_source_to_native(fake, monkeypatch, managed_volume):
    from pathlib import Path

    from astrid.core.generation import entries

    # Reuse the storage tests' supervisor and read-only installation witnesses.
    # Run the production branch that constructs the real VibeComfyCommands.
    c = managed_volume
    prep = c.prep
    target = replace(fake.target, root=Path(prep.root), models_root=c.models)
    monkeypatch.setattr(alignment, 'selected_target', lambda *, root: target if root == prep.root else None)
    monkeypatch.setattr(entries, 'engine_table', lambda: {'comfyui': mod.ComfyUIEngine()})
    revision = 'a' * 40
    declarations = []
    for row in c.rows:
        row['url'] = 'https://huggingface.co/org/repo/resolve/main/' + row['name']
        declarations.append({'name': row['name'], 'subdir': row['subdir'], 'url': row['url'],
                             'hf_revision': revision, 'sha256': row['sha256'], 'size_bytes': row['size']})
    c.workflow.metadata['model_assets'] = declarations
    captured = []
    def native(program, payload, *, step):
        assert step == 'fetch' and 'def _transfer_selected(' in program
        captured.append(json.loads(payload))
    monkeypatch.setattr(prep, '_native', native)
    command = prep._command
    monkeypatch.setattr(prep, '_command', lambda argv, **kw: command(argv, **kw) if argv[0] == 'fetch' else None)
    c.fetch()
    assert len(captured) == 1
    [action] = captured[0]['actions']
    assert action['target']['models_root'] == str(c.models)
    assert action['source_url'] == f'https://huggingface.co/org/repo/resolve/{revision}/need.bin'
    assert action['destination'] == 'checkpoints/need.bin'
    assert captured[0]['workflow'] in captured[0]['capsule']


def test_changed_cli_source_during_transfer_refuses_final_publication(fake):
    from contextlib import contextmanager
    from tests.core.generation.test_generate_align import request_bytes

    class ChangingClient:
        @contextmanager
        def stream(self, *args, **kwargs):
            with request_bytes([]).stream(*args, **kwargs) as response:
                yield response
            fake.manifests[0]['modes'][0]['models'][0] = replace(fake.model, url=fake.model.url + '-changed')

    with pytest.raises(alignment.AlignmentError, match='Selected target, model source or destination changed'):
        alignment.align(target=fake.target, apply=True, consent=['user_env'], client=ChangingClient())
    assert not (fake.target.models_root / fake.model.destination).exists()


@pytest.mark.parametrize("kind", ["argv-only", "fetch-rows", "non-callable"])
def test_selected_external_runner_without_explicit_capability_refuses(fake, kind):
    calls = []
    if kind == "argv-only":
        commands = mod.VibeComfyCommands("workflow", runner=calls.append)
    else:
        commands = FakeCommands()
        calls = commands.calls
        if kind == "non-callable":
            commands.selected_fetch = True
    engine = mod.ComfyUIEngine(commands, selected_asset_target=fake.target)
    with pytest.raises(IntegrityError, match="no bound target transport"):
        engine.align(manifest_for(fake), "align")
    assert len(calls) == 1
    assert (calls[0] == "nodes restore" if kind != "argv-only"
            else calls[0][0] == "nodes")
    assert not fake.target.root.exists()


def test_explicit_external_selected_capability_receives_exact_actions(fake):
    commands = FakeCommands()
    selected = []
    commands.selected_fetch = selected.extend
    manifest = manifest_for(fake)
    engine = mod.ComfyUIEngine(commands, selected_asset_target=fake.target)
    result = engine.align(manifest, "align")
    assert selected == list(actions.cli_actions(
        actions.SelectedTarget.from_managed(fake.target), fake.manifests))
    assert result["fetched"] == [fake.model.destination]
    assert commands.calls == ["nodes restore", "prepare --deps sync", "doctor"]


def test_unselected_external_argv_runner_keeps_legacy_transport(fake):
    calls = []
    commands = mod.VibeComfyCommands("workflow", runner=calls.append)
    result = mod.ComfyUIEngine(commands).align(manifest_for(fake), "align")
    assert ["fetch", "workflow", "--non-interactive"] in calls
    assert result["fetched"] == [fake.model.destination]


@pytest.mark.parametrize("declaration", ["row", "workflow"])
def test_selected_custom_node_destination_not_silently_translated(fake, declaration):
    manifest = manifest_for(fake)
    row = manifest["models"][0]
    commands = FakeCommands()
    commands.selected_fetch = lambda _: pytest.fail("unbound custom-node asset fetched")
    engine = mod.ComfyUIEngine(commands, selected_asset_target=fake.target)
    if declaration == "row":
        row["target_path"] = "custom_nodes/demo/model.bin"
    else:
        engine.selected_asset_sources = actions.workflow_sources(SimpleNamespace(
            metadata={"model_assets": [{**row, "target_path": "custom_nodes/demo/model.bin"}]}))
    with pytest.raises(IntegrityError, match="custom-node destination is not bound"):
        engine.align(manifest, "align")
    assert commands.calls == []
    assert not fake.target.root.exists()


def _direct_url_fixture(fake, tmp_path, monkeypatch, *, target_path=None):
    """Real built-in selected command and native worker; fake HTTP and other commands."""
    import os
    import subprocess
    import sys
    from pathlib import Path
    import vibecomfy
    from vibecomfy.nodes.core import EmptyImage, SaveImage
    from vibecomfy.security.provenance import Provenance
    from vibecomfy.templates import OutputSpec, ReadyMetadata, new_workflow
    from vibecomfy.workflow_bundle import emit_bundle_with_candidate

    manifest = manifest_for(fake)
    row = manifest["models"][0]
    row["sha256"] = row["size"] = None
    declaration = {"name": row["name"], "subdir": row["subdir"], "url": row["url"]}
    if target_path is not None:
        declaration["target_path"] = target_path
    other = {"name": "unselected.bin", "subdir": row["subdir"], "url": "https://other.invalid/file"}
    with new_workflow(ReadyMetadata.build(template_id="direct-url", capability="image",
                                         model_assets=[declaration, other])) as wf:
        image = EmptyImage(width=16, height=16, batch_size=1, color=0)
        wf.finalize({}, outputs=[OutputSpec(node=SaveImage(images=image.out("IMAGE"), filename_prefix="test"))])
    workflow = emit_bundle_with_candidate(wf, tmp_path / "direct.py", Provenance.USER_CONFIRMED, None).python_path
    monkeypatch.setenv("VIBECOMFY_MODELS_ROOT", str(fake.target.models_root))
    monkeypatch.setenv("COMFYUI_PATH", str(fake.target.custom_nodes_root.parent))
    monkeypatch.setenv("VIBECOMFY_CUSTOM_NODES_DIR", str(fake.target.custom_nodes_root))
    calls = tmp_path / "direct-urls"
    final = fake.target.models_root / fake.model.destination
    setup = f"""
import sys, httpx
from pathlib import Path
from contextlib import contextmanager
sys.path.insert(0, {str(Path(vibecomfy.__file__).resolve().parents[1])!r})
@contextmanager
def stream(method, url, **kwargs):
    assert url == {fake.model.url!r}
    with Path({str(calls)!r}).open('a') as log:
        print(url, file=log)
    yield httpx.Response(200, content={DATA!r}, request=httpx.Request(method, url))
httpx.stream = stream
"""
    fixture = SimpleNamespace(engine=mod.ComfyUIEngine(mod.VibeComfyCommands(str(workflow)),
        selected_asset_target=fake.target), manifest=manifest, declaration=declaration, final=final,
        calls=calls, setup=setup, processes=[])
    run = subprocess.run
    def native(argv, *, check):
        if "def run_selected_fetch(" not in argv[2]:
            return None  # nodes/prepare/doctor: no real installs or engine
        program = fixture.setup + "\nexec(compile(" + repr(argv[2]) + ", '<direct-fetch>', 'exec'))"
        completed = run([sys.executable, "-c", program, *argv[3:]], env=os.environ.copy(),
                        capture_output=True, text=True, timeout=30)
        fixture.processes.append(completed)
        if check:
            completed.check_returncode()
        return completed
    monkeypatch.setattr(subprocess, "run", native)
    return fixture


def test_bound_builtin_url_only_reports_observed_receipt_without_locked_claim(fake, tmp_path, monkeypatch):
    from vibecomfy import fetch

    c = _direct_url_fixture(fake, tmp_path, monkeypatch)
    assert c.engine.align(c.manifest, "check")["status"] == "missing"
    assert not c.calls.exists()
    result = c.engine.align(c.manifest, "align")
    assert result["fetched"] == [fake.model.destination] and result["verified"] is False
    assert result["observed_receipts"] == {fake.model.destination: {
        "observed_sha256": hashlib.sha256(DATA).hexdigest(), "size_bytes": len(DATA)}}
    assert c.final.read_bytes() == DATA
    receipt = fetch.read_resolution_receipt(c.declaration, root=fake.target.models_root)
    assert receipt["observed_sha256"] == hashlib.sha256(DATA).hexdigest()
    assert c.calls.read_text().splitlines() == [fake.model.url]
    assert not (c.final.parent / "unselected.bin").exists()
    warm = c.engine.align(c.manifest, "align")
    assert warm["fetched"] == [] and warm["observed_receipts"] == result["observed_receipts"]
    assert len(c.processes) == 1
    assert c.engine.align(c.manifest, "trust")["verified"] is False


@pytest.mark.parametrize("change", ["target", "source", "custom-node", "appeared"])
def test_bound_builtin_url_only_refuses_wrong_binding_and_no_clobber(fake, tmp_path, monkeypatch, change):
    import subprocess

    c = _direct_url_fixture(fake, tmp_path, monkeypatch,
        target_path="custom_nodes/demo/other.bin" if change == "custom-node" else None)
    if change == "target":
        monkeypatch.setenv("VIBECOMFY_MODELS_ROOT", str(tmp_path / "other-root"))
    elif change == "source":
        c.manifest["models"][0]["url"] += "-changed"
    elif change == "appeared":
        c.setup = c.setup.replace("    yield httpx.Response", f"    Path({str(c.final)!r}).write_bytes(b'concurrent')\n    yield httpx.Response")
    with pytest.raises(subprocess.CalledProcessError):
        c.engine.align(c.manifest, "align")
    if change == "appeared":
        assert c.final.read_bytes() == b"concurrent"
        assert c.calls.exists()
    else:
        assert not c.final.exists() and not c.calls.exists()
    assert not (tmp_path / "other-root").exists()


def test_bound_builtin_url_only_does_not_adopt_unreceipted_existing_bytes(fake, tmp_path, monkeypatch):
    c = _direct_url_fixture(fake, tmp_path, monkeypatch)
    c.final.parent.mkdir(parents=True)
    c.final.write_bytes(DATA)
    with pytest.raises(IntegrityError, match="no matching observed receipt"):
        c.engine.align(c.manifest, "align")
    assert c.final.read_bytes() == DATA and not c.calls.exists()
