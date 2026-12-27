"""Public v2 output intent must be admitted before any executable effects."""

from dataclasses import asdict, replace
import importlib.util
import json
from pathlib import Path
from types import SimpleNamespace

import pytest

from astrid.core.generation.engine_facts import comfyui_facts
from astrid.packs.h3_av import cli
from astrid.packs.h3_av.shared import conform, engine_facts, prepare, stages
from astrid.packs.h3_av.shared.compile import compile_preparation
from astrid.packs.h3_av.shared.errors import CompilationError, PreparationError
from astrid.packs.h3_av.shared.planner import plan_request
from astrid.packs.h3_av.shared.request import H3Request, H3RequestError, normalize_request
from astrid.packs.h3_av.shared.request_v2 import json_times, read_prepared_request


ERROR = "output.lead_in is valid only for a continuation; generation output must declare size"
SIZE = [1024, 576]
PREFIX_ONLY = [{}, {"size": SIZE, "lead_in": "drop"}, {"lead_in": "keep"}]


def _document(output=None, duration=4):
    raw = {"version": 2, "prompt": "A quiet room.", "settings": {}, "duration": duration,
           "media": [{"asset": "source.mp4", "role": "timeline", "modality": "video",
                      "at": {"frame": 0}}]}
    if output is not None:
        raw["output"] = output
    return raw


@pytest.fixture
def hooks():
    path = Path(cli.__file__).parent / "extensions/vibecomfy.workflows/hooks.py"
    spec = importlib.util.spec_from_file_location("h3_output_hooks", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _snapshot(path):
    if not path.exists():
        return None
    return {p.relative_to(path): p.read_bytes() if p.is_file() else None for p in path.rglob("*")}


def _forbidden(*args, **kwargs):
    pytest.fail("invalid output reached staging, conform, job creation or publication")


@pytest.mark.parametrize("output", PREFIX_ONLY)
def test_deferred_full_span_refuses_before_effects(output, valid_h3_av_source, tmp_path, hooks, monkeypatch):
    engine = comfyui_facts()
    engine_facts.install(engine)
    raw = _document(output)
    request = normalize_request(raw)
    path = tmp_path / "request.json"
    path.write_text(json.dumps(raw))
    files = {"source.mp4": str(valid_h3_av_source)}
    inputs = {"request": str(path), "asset_map": files}
    for module in (prepare, hooks._shared("prepare")):
        monkeypatch.setattr(module, "_resolved_job", _forbidden)
    for module in (conform, hooks._shared("conform")):
        monkeypatch.setattr(module, "conform_source", _forbidden)
    for module in (stages, hooks._shared("stages")):
        monkeypatch.setattr(module, "materialize_file_map", _forbidden)
    monkeypatch.setattr(stages.tempfile, "mkdtemp", _forbidden)
    monkeypatch.setattr(engine.run_logs, "declare", _forbidden)
    with pytest.raises(PreparationError) as error:
        prepare.prepare_request(request, asset_map=files)
    assert str(error.value) == ERROR
    with pytest.raises(hooks._shared("errors").PreparationError) as error:
        hooks.build(inputs, {}, None, engine=engine)
    assert str(error.value) == ERROR
    out = tmp_path / "out"
    for populated in (False, True):
        if populated:
            out.mkdir()
            (out / "plan.json").write_bytes(b"existing plan")
            (out / "assets").mkdir()
            (out / "assets/source.mp4").write_bytes(b"existing asset")
        before = _snapshot(out)
        for action, error_type in (
            (lambda: prepare.prepare_request(request, asset_map=files, out_dir=out), PreparationError),
            (lambda: plan_request(request, asset_map=files, out_dir=out), PreparationError),
            (lambda: stages.compile_stages(request, files, out, publish_source=_forbidden), PreparationError),
            (lambda: hooks.build(inputs, {}, out, engine=engine, publish_source=_forbidden),
             hooks._shared("errors").PreparationError),
        ):
            with monkeypatch.context() as effects:
                effects.setattr(Path, "mkdir", _forbidden)
                effects.setattr(Path, "unlink", _forbidden)
                with pytest.raises(error_type) as error:
                    action()
            assert str(error.value) == ERROR
            assert _snapshot(out) == before


def test_frozen_original_measurement_precedes_reuse_and_staging(tmp_path, valid_h3_av_source, hooks, monkeypatch):
    engine = comfyui_facts()
    engine_facts.install(engine)
    original = normalize_request(_document())
    prepared = prepare.prepare_request(original, asset_map={"source.mp4": str(valid_h3_av_source)},
                                       out_dir=tmp_path / "controller")
    assert prepared["runtime_submission"] == "eligible"
    source = Path(prepared["assets"][0]["path"])
    digest = prepared["source_conform"]["output"]["sha256"]
    envelope = {
        "version": 2, "asset": "source.mp4", "request_digest": original.digest,
        "contribution_snapshot": prepared["job"]["contribution_snapshot"],
        "conform": prepared["source_conform"],
        "managed_source": {"digest": "sha256:" + digest, "sha256": digest,
                           "bytes": source.stat().st_size, "filename": source.name},
    }
    handoff = tmp_path / "handoff.json"
    handoff.write_text(json.dumps(envelope))
    before = handoff.read_bytes()
    files = {"source.mp4": str(source)}
    valid = prepare.prepare_request(normalize_request(_document({"size": SIZE})),
                                    asset_map=files, frozen_source=json.loads(before), out_dir=tmp_path / "valid")
    assert valid["runtime_submission"] == "eligible"
    assert valid["job_digest"] == prepared["job_digest"]
    assert valid["source_conform"] == prepared["source_conform"]
    for module in (prepare, hooks._shared("prepare")):
        monkeypatch.setattr(module, "_resolved_job", _forbidden)
        monkeypatch.setattr(module, "_validate_frozen_source", _forbidden)
    for module in (stages, hooks._shared("stages")):
        monkeypatch.setattr(module, "materialize_file_map", _forbidden)
    monkeypatch.setattr(stages.tempfile, "mkdtemp", _forbidden)
    out = tmp_path / "out"
    for populated in (False, True):
        if populated:
            (out / "conformed-source").mkdir(parents=True)
            (out / "conformed-source/source.mp4").write_bytes(b"prior result")
        prior = _snapshot(out)
        for output in PREFIX_ONLY:
            raw = _document(output)
            request = normalize_request(raw)
            path = tmp_path / "request.json"
            path.write_text(json.dumps(raw))
            inputs = {"request": str(path), "asset_map": {**files, "__astrid_h3_prepared__": str(handoff)}}
            for destination in (None, out):
                with pytest.raises(PreparationError) as error:
                    prepare.prepare_request(request, asset_map=files, out_dir=destination, frozen_source=envelope)
                assert str(error.value) == ERROR
            with pytest.raises(PreparationError) as error:
                stages.compile_stages(request, files, out, frozen_source=envelope)
            assert str(error.value) == ERROR
            with pytest.raises(hooks._shared("errors").PreparationError) as error:
                hooks.build(inputs, {}, out, engine=engine)
            assert str(error.value) == ERROR
            assert _snapshot(out) == prior
            assert handoff.read_bytes() == before == json.dumps(envelope).encode()


def test_valid_output_identity_and_shorter_prefix(valid_h3_av_source):
    engine_facts.install(comfyui_facts())
    files = {"source.mp4": str(valid_h3_av_source)}
    for duration, expected in (
        (4, "058f19e06ec68ceaa04a77babc0f5692320ec0c6e939cfa408a3b62f2fb6a6bd"),
        (6, "c862a4487cebc5561df6145b3f7ea2dc41e632ce8b9772d663b064637c8efd1f"),
    ):
        omitted = normalize_request(_document(duration=duration))
        assert omitted.digest == expected
        baseline = prepare.prepare_request(omitted, asset_map=files)
        assert baseline["runtime_submission"] == "eligible"
        assert baseline["request"]["media"][0]["resolved_range"] == [0, 96]
        for output in [{"size": SIZE}, *(PREFIX_ONLY if duration == 6 else [])]:
            request = normalize_request(_document(output, duration))
            wire = json_times(asdict(request))
            assert set(wire) == {"value", "digest"}
            assert read_prepared_request(wire["value"], wire["digest"]) == request
            result = prepare.prepare_request(request, asset_map=files)
            assert result["runtime_submission"] == "eligible"
            if output.get("lead_in") == "keep":
                assert request.digest == "a45543a2839cf53a5fc8a79d9424bc1471068258cf1055173b9ed359f8f4083b"
                assert result["request"]["output"]["lead_in"] == "keep"
            else:
                assert request == omitted
                assert repr(request) == repr(omitted)
                assert wire == json_times(asdict(omitted))
                assert result == baseline


def _refuse_replay(raw, error, tmp_path):
    digest = "0" * 64
    with pytest.raises(H3RequestError) as read:
        read_prepared_request(raw, digest, require_normalized_v2=True)
    assert str(read.value) == error
    state = {"request": raw, "request_digest": digest}
    (tmp_path / stages.STATE_NAME).write_text(json.dumps(state))
    with pytest.raises(H3RequestError) as restored:
        stages.load_build_state(tmp_path)
    assert str(restored.value) == error
    manifest = dict(state, kind="h3_av_preparation", status="prepared", runtime_submission="eligible")
    with pytest.raises(CompilationError) as compiled:
        compile_preparation(manifest, out_dir=tmp_path / "compiled")
    assert str(compiled.value) == error
    assert not (tmp_path / "compiled").exists()


@pytest.mark.parametrize("output", PREFIX_ONLY)
@pytest.mark.parametrize("placement", ["full", "shift", "edit"])
def test_known_non_prefix_at_entry_points(output, placement, tmp_path, hooks, capsys, monkeypatch):
    engine_facts.install(comfyui_facts())
    raw = _document(output)
    item = raw["media"][0]
    item["range"] = [0, 4 if placement == "full" else 2]
    if placement == "shift":
        item["at"] = {"frame": 24}
    if placement == "edit":
        item["edit"] = [{"stream": "video", "during": [0, 1], "action": "generate"}]
    path = tmp_path / "request.json"
    path.write_text(json.dumps(raw))
    _refuse_replay(raw, ERROR, tmp_path)
    inputs = {"request": str(path)}
    host = SimpleNamespace(read_file_map_document=lambda *args, **kwargs: {})
    with pytest.raises(hooks._shared("request").H3RequestError) as inspected:
        hooks.inspect_inputs(inputs, host=host)
    assert str(inspected.value) == ERROR
    monkeypatch.setattr(stages.tempfile, "mkdtemp", _forbidden)
    out = tmp_path / "out"
    for populated in (False, True):
        if populated:
            out.mkdir()
            (out / "plan.json").write_bytes(b"existing")
        prior = _snapshot(out)
        for command in ("plan", "run"):
            assert cli.main([command, "--spec", str(path), "--out", str(out)]) != 0
            assert ERROR in capsys.readouterr().err
            assert _snapshot(out) == prior
        with pytest.raises(hooks._shared("request").H3RequestError) as built:
            hooks.build(inputs, {}, out, engine=comfyui_facts(), publish_source=_forbidden)
        assert str(built.value) == ERROR
        assert _snapshot(out) == prior


@pytest.mark.parametrize("output", PREFIX_ONLY)
def test_inspected_modality_and_end_relative_placement(output, valid_h3_av_source):
    engine_facts.install(comfyui_facts())
    raw = _document(output)
    del raw["media"][0]["modality"]
    deferred = normalize_request(raw)
    assert deferred.value["media"][0]["inspection"] == "deferred"
    inspected = normalize_request(raw, asset_modalities={"source.mp4": "video"})
    assert inspected.digest == deferred.digest
    for kind in ("image", "audio"):
        with pytest.raises(H3RequestError) as error:
            normalize_request(raw, asset_modalities={"source.mp4": kind})
        assert str(error.value) == ERROR
    files = {"source.mp4": str(valid_h3_av_source)}
    with pytest.raises(PreparationError) as error:
        prepare.prepare_request(inspected, asset_map=files)
    assert str(error.value) == ERROR
    raw["media"][0]["range"] = [0, "end"]
    prefix = normalize_request(dict(raw, duration=6), asset_modalities={"source.mp4": "video"})
    assert prepare.prepare_request(prefix, asset_map=files)["runtime_submission"] == "eligible"
    with pytest.raises(PreparationError) as error:
        prepare.prepare_request(normalize_request(raw, asset_modalities={"source.mp4": "video"}), asset_map=files)
    assert str(error.value) == ERROR


@pytest.mark.parametrize("flag", [True, False])
def test_retired_flag_still_refused(flag, tmp_path):
    raw = _document(duration=6)
    raw["media"][0]["range"] = [0, 4]
    request = normalize_request(raw)
    error = "request contains unsupported field(s): continuation"
    with pytest.raises(H3RequestError) as public:
        normalize_request(dict(raw, continuation=flag))
    assert str(public.value) == error
    _refuse_replay(dict(raw, continuation=flag), error, tmp_path)
    sealed = dict(request.value, continuation=flag)
    with pytest.raises(H3RequestError) as prepared:
        read_prepared_request(sealed, request.digest, require_normalized_v2=True)
    assert str(prepared.value) == error


@pytest.mark.parametrize("output", [{"size": [1023, 576]}, {"lead_in": "trim"}])
def test_invalid_output_fields_still_fail_first(output):
    with pytest.raises(H3RequestError, match=r"output\.(size|lead_in)"):
        normalize_request(_document(output))


def test_generation_cli_refusal_precedes_build_and_claim(tmp_path, monkeypatch, capsys):
    from astrid.core.generation import cli as generate, entries, preflight, settings
    from astrid.sdk import generation

    monkeypatch.setattr(settings, "read", lambda *a, **k: settings.Snapshot({"defaults": {}}, 1, "runtime"))
    monkeypatch.setattr(preflight, "select_generation_target", lambda *a, **k: None)
    monkeypatch.setattr(preflight, "require_generation_target_readiness", lambda *a, **k: None)
    monkeypatch.setattr(entries, "build_entry", _forbidden)
    monkeypatch.setattr(generation, "_require_claimed_machine", _forbidden)
    inputs = tmp_path / "inputs.json"
    path = tmp_path / "request.json"
    inputs.write_text(json.dumps({"request": str(path)}))
    out = tmp_path / "out"
    for output in PREFIX_ONLY:
        raw = _document(output)
        raw["media"][0]["range"] = [0, 4]
        path.write_text(json.dumps(raw))
        assert generate.main(["video", "--entry", "h3", "--placement", "local", "--inputs-json",
                              str(inputs), "--out", str(out), "--json"]) == 2
        assert ERROR in capsys.readouterr().out
        assert not out.exists()


def test_resolved_job_keeps_final_guard():
    full = _document()
    full["media"][0]["range"] = [0, 4]
    resolved = normalize_request(full)
    for output in PREFIX_ONLY:
        intent = normalize_request(_document(output))
        with pytest.raises(PreparationError) as error:
            prepare._resolved_job(intent, resolved, [], {}, None)
        assert str(error.value) == ERROR


def test_pending_output_check_accessor_default_true_and_round_trip():
    omitted = normalize_request(_document())
    assert omitted.pending_output_check is False
    assert normalize_request(_document({"size": SIZE})).pending_output_check is False
    assert H3Request(value=omitted.value, digest=omitted.digest).pending_output_check is False
    pending = H3Request(value=omitted.value, digest=omitted.digest, _pending_output_check=True)
    assert pending.pending_output_check is True
    assert pending == omitted and repr(pending) == repr(omitted)
    assert asdict(pending) == asdict(omitted) and set(asdict(pending)) == {"value", "digest"}
    assert replace(omitted).pending_output_check is False
    replaced = replace(pending, digest=pending.digest)
    assert replaced == pending and asdict(replaced) == asdict(pending)
    for output in PREFIX_ONLY:
        intent = normalize_request(_document(output, duration=6))
        assert intent.pending_output_check is True
        wire = json_times(asdict(intent))
        assert set(wire) == {"value", "digest"}
        restored = read_prepared_request(wire["value"], wire["digest"])
        assert restored == intent and restored.pending_output_check is False
