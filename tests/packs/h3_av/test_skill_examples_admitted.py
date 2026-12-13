"""The marked skill requests must pass public CPU dry-run admission unchanged."""
from __future__ import annotations

import copy
import json
import subprocess
from pathlib import Path

import pytest
import yaml
from PIL import Image

from astrid.core.generation import entries
from astrid.core.generation.preflight import GenerationReadinessError
from astrid.packs.h3_av.shared.request import H3RequestError, normalize_request
from astrid.sdk.generation import generate

pytestmark = pytest.mark.ffmpeg
SKILL = Path(__file__).resolve().parents[3] / "astrid/packs/h3_av/docs/SKILL.md"
EXAMPLES = ("temporal-edit", "first-frame-via-still", "regional-mask")


@pytest.fixture
def examples():
    from astrid.core.generation.templates import fill, find
    prompts = {
        "temporal-edit": "End state: the same bicycle and wall at dusk, long warm shadows, a street lamp flickers on. Quiet evening ambience.",
        "first-frame-via-still": "The bicycle begins to roll forward along the wall.",
        "regional-mask": "The bicycle frame is deep cobalt blue. Everything else is unchanged.",
    }
    return {name: fill(find(f"h3:{name}"),
                       ["prompt=" + json.dumps(prompts[name])]) for name in EXAMPLES}


def _ffmpeg(*args):
    return subprocess.run(
        ["ffmpeg", "-hide_banner", "-loglevel", "error", "-y", *map(str, args)],
        check=True, capture_output=True, timeout=60,
    ).stdout


@pytest.fixture
def assets(tmp_path, examples):
    # Both the moving source and the still clip have bounded source audio.
    for name, pattern in (("bike.mp4", "testsrc2=s=1024x576:r=24:d=3"),
                          ("bike-still.mp4", "color=c=blue:s=1024x576:r=24:d=3")):
        _ffmpeg("-f", "lavfi", "-i", pattern, "-f", "lavfi", "-i",
                "sine=frequency=440:duration=3", "-t", "3", "-c:v", "libx264",
                "-preset", "ultrafast", "-pix_fmt", "yuv420p", "-c:a", "aac",
                "-shortest", tmp_path / name)
    _ffmpeg("-f", "lavfi", "-i", "color=c=black:s=1024x576:d=1",
            "-vf", "drawbox=x=384:y=144:w=256:h=288:color=white:t=fill",
            "-frames:v", "1", "-threads", "1", tmp_path / "frame-mask.png")
    return {name: str(tmp_path / name) for name in ("bike.mp4", "bike-still.mp4", "frame-mask.png")}


def _request_file(tmp_path, document):
    path = tmp_path / "request.yaml"
    path.write_text(yaml.safe_dump(document))
    return str(path)


@pytest.mark.parametrize("name", EXAMPLES)
def test_skill_example_is_admitted(name, examples, assets, tmp_path, monkeypatch):
    observed = {}
    real_build = entries.build_entry

    def capture_build(*args, **kwargs):
        # Observe the real hook before the SDK removes its temporary job directory.
        built = real_build(*args, **kwargs)
        observed["graph"] = built["workflow"].compile("api", run_inputs=built["bindings"])
        if "video_mask_0" in built["assets"]:
            observed["mask"] = _ffmpeg(
                "-i", built["assets"]["video_mask_0"], "-t", "3", "-vf", "scale=1:1",
                "-pix_fmt", "gray", "-f", "rawvideo", "pipe:1")
        return built

    monkeypatch.setattr(entries, "build_entry", capture_build)
    result = generate.video(entry="h3", mode="video-edit", placement="runpod", dry_run=True,
                            request=_request_file(tmp_path, examples[name]), asset_map=assets)
    assert result["status"] == "ready", result
    assert result["issues"] == [] and result["fixes"] == []
    graph = observed["graph"]
    native = [node for node in graph.values() if node["class_type"] == "H3V2VGranularFractionalDenoise"]
    assert len(native) == 1
    inputs = native[0]["inputs"]
    assert inputs["mode"] == "spatial" and inputs["crop"] == "disabled"
    assert inputs["outside_strength"] == 0 and inputs["audio_strength"] == 0
    assert graph["99"]["class_type"] == "VHS_LoadVideoFFmpeg"
    assert graph["99"]["inputs"]["frame_load_cap"] == 72
    assert not any(node["class_type"].startswith("LanPaint") for node in graph.values())
    if name == "regional-mask":
        loader = graph[inputs["source_mask"][0]]
        assert loader["class_type"] == "LoadImageMask"
        assert loader["inputs"]["channel"] == "red"
        assert "mask_0" in result["entry"]["bindings"]
        assert "video_mask_0" not in result["entry"]["bindings"]
    else:
        kept = 36 if name == "temporal-edit" else 4
        assert observed["mask"] == bytes(kept) + bytes([255]) * (72 - kept)
        assert "video_mask_0" in result["entry"]["bindings"]
        assert any(node["class_type"] == "ImageToMask" for node in graph.values())


def test_skill_edit_audio_generation_is_rejected(examples, assets, tmp_path):
    document = {
        "version": 1, "operation": "edit",
        "source": {"asset": "bike.mp4", "range": [0.0, 3.0]},
        "output": {"duration": 3.0},
        "content": {"prompt": examples["temporal-edit"]["prompt"]},
        "changes": {
            "video": [{"during": [1.5, 3.0], "area": {"full_frame": True}, "action": "generate"}],
            "audio": [{"during": [1.5, 3.0], "action": "generate"}],
        },
        "overrides": {"steps": 8, "seed": 42},
    }
    message = "Request version 1 is no longer supported; rewrite it as request v2."
    with pytest.raises(H3RequestError) as pack_error:
        normalize_request(document)
    assert str(pack_error.value) == message
    with pytest.raises(GenerationReadinessError) as public_error:
        generate.video(entry="h3", mode="video-edit", placement="runpod", dry_run=True,
                       request=_request_file(tmp_path, document), asset_map=assets)
    assert message in str(public_error.value)
    assert public_error.value.code == "h3.request.invalid"


def test_skill_v2_joint_audio_video_generation_is_admitted(examples, assets, tmp_path, monkeypatch):
    document = copy.deepcopy(examples["temporal-edit"])
    document["media"][0]["edit"].append({"stream": "audio", "during": [1.5, 3.0], "action": "generate"})
    source = tmp_path / "bike-48000.mp4"
    _ffmpeg("-i", assets["bike.mp4"], "-c:v", "copy", "-ar", "48000", source)
    local_assets = {**assets, "bike.mp4": str(source)}
    observed = {}
    real_build = entries.build_entry

    def capture_build(*args, **kwargs):
        built = real_build(*args, **kwargs)
        observed["graph"] = built["workflow"].compile("api", run_inputs=built["bindings"])
        observed["grants"] = built["plan"]["resolved_job"]["grants"]
        observed["audio_mask"] = _ffmpeg(
            "-i", built["assets"]["audio_time_mask"], "-t", "3", "-vf", "scale=1:1",
            "-pix_fmt", "gray", "-f", "rawvideo", "pipe:1")
        return built

    monkeypatch.setattr(entries, "build_entry", capture_build)
    result = generate.video(entry="h3", mode="video-edit", placement="runpod", dry_run=True,
                            request=_request_file(tmp_path, document), asset_map=local_assets)
    assert result["status"] == "ready" and result["issues"] == [] and result["fixes"] == [], result
    assert {(row["stream"], tuple(row["interval"])) for row in observed["grants"]} == {
        ("video", (36, 72)), ("audio", (72000, 144000))}
    graph = observed["graph"]
    native = [node for node in graph.values() if node["class_type"] == "H3V2VGranularFractionalDenoise"]
    assert len(native) == 1
    inputs = native[0]["inputs"]
    assert inputs["mode"] == "spatial" and inputs["crop"] == "disabled"
    assert inputs["audio_strength"] == 0 and inputs["outside_strength"] == 0 and inputs["inside_strength"] == 1
    samplers = [node for node in graph.values() if node["class_type"] == "SamplerCustomAdvanced"]
    assert len(samplers) == 1
    av_mask = graph[samplers[0]["inputs"]["latent_image"][0]]
    assert av_mask["class_type"] == "MiniMaxH3SetAVNoiseMask"
    audio_mask = graph[av_mask["inputs"]["audio_mask"][0]]
    assert audio_mask["class_type"] == "CropMask"
    assert audio_mask["inputs"]["width"] == 1 and audio_mask["inputs"]["height"] == 1
    assert observed["audio_mask"] == bytes(36) + bytes([255]) * 36


@pytest.mark.parametrize(("filename", "size", "asset"), [
    ("image-guided-speech.json", (512, 288), "speaker.png"),
    ("rectangle-edit.json", (768, 448), "sign.mp4"),
])
def test_dynamic_size_request_file_compiles(filename, size, asset, tmp_path):
    import json

    from PIL import Image

    from astrid.packs.h3_av.shared.compile import compile_preparation
    from astrid.packs.h3_av.shared.prepare import prepare_request

    document = json.loads((SKILL.parent / "examples" / filename).read_text())
    source = tmp_path / asset
    if source.suffix == ".png":
        Image.new("RGB", (64, 64)).save(source)
    else:
        _ffmpeg("-f", "lavfi", "-i", "color=s=768x448:r=24:d=3", "-f", "lavfi",
                "-i", "sine=duration=3", "-c:v", "libx264", "-preset", "ultrafast",
                "-c:a", "aac", "-shortest", source)

    prepared = prepare_request(normalize_request(document), asset_map={asset: str(source)})
    compiled = compile_preparation(prepared, out_dir=tmp_path / "compiled")
    assert compiled["size"] == {"width": size[0], "height": size[1]}
    if asset == "sign.mp4":
        assert "mask_0" in compiled["workflow_inputs"]


@pytest.mark.parametrize("name", ["start-still-speaker", "mouth-mask-speaker"])
def test_speaker_request_file_is_admitted(name, tmp_path, monkeypatch, capsys):
    from astrid.core.generation.templates import fill, find
    document = fill(find(f"h3:{name}"), ['prompt=' + json.dumps('The woman at the window is <Subject 1> (S1). <Audio 1> is her voice reference. She says, "I saved you a seat."')])
    request = tmp_path / "request.json"
    request.write_text(json.dumps(document))
    start_still = name == "start-still-speaker"
    video = tmp_path / ("speaker-sample.mp4" if start_still else "window-shot.mp4")
    _ffmpeg("-f", "lavfi", "-i", "color=c=blue:s=1024x576:r=24",
            "-f", "lavfi", "-i", "sine=frequency=440:sample_rate=48000",
            "-t", "3" if start_still else "6", "-c:v", "libx264", "-preset", "ultrafast",
            "-pix_fmt", "yuv420p", "-c:a", "aac", video)
    assets = {video.name: str(video)}
    if start_still:
        still = tmp_path / "window-portrait.png"
        Image.new("RGB", (1024, 576), "yellow").save(still)
        assets[still.name] = str(still)
    else:
        mouth = tmp_path / "mouth-mask.png"
        mask = Image.new("L", (1024, 576))
        mask.paste(255, (448, 320, 576, 384))
        mask.save(mouth)
        speaker = tmp_path / "speaker-sample.wav"
        _ffmpeg("-f", "lavfi", "-i", "sine=frequency=660:sample_rate=48000:duration=3", speaker)
        assets.update({mouth.name: str(mouth), speaker.name: str(speaker)})

    from astrid.packs.h3_av import cli
    asset_map_path = tmp_path / "asset-map.json"
    asset_map_path.write_text(json.dumps(assets))
    assert cli.main(["plan", "--spec", str(request), "--asset-map", str(asset_map_path),
                     "--out", str(tmp_path / "public-plan")]) == 0
    public_plan = json.loads(capsys.readouterr().out)
    assert public_plan["compilation"]["status"] == "compiled"
    assert public_plan["runtime_submission"] == "eligible"
    assert public_plan["bindings"]["runtime"]

    observed = {}
    real_build = entries.build_entry

    def capture_build(*args, **kwargs):
        built = real_build(*args, **kwargs)
        observed["graph"] = built["workflow"].compile("api", run_inputs=built["bindings"])
        observed["bindings"] = built["bindings"]

        def sample_mask(binding, x, y):
            return _ffmpeg(
                "-i", built["assets"][binding], "-t", "6", "-vf", f"format=gray,crop=1:1:{x}:{y}",
                "-pix_fmt", "gray", "-f", "rawvideo", "pipe:1")

        observed["video_mask_0"] = sample_mask("video_mask_0", 512, 352)
        observed["audio_time_mask"] = sample_mask("audio_time_mask", 0, 0)
        if not start_still:
            observed["outside_mouth"] = sample_mask("video_mask_0", 0, 0)
        return built

    monkeypatch.setattr(entries, "build_entry", capture_build)
    result = generate.video(entry="h3", mode="video-edit", placement="runpod", dry_run=True,
                            request=str(request), asset_map=assets)
    assert result["status"] == "ready" and result["issues"] == [] and result["fixes"] == [], result
    graph, bindings = observed["graph"], observed["bindings"]
    target = next(node["inputs"] for node in graph.values() if node["class_type"] == "MiniMaxH3ReferenceToVideo")
    assert target["prompt"] == json.loads(request.read_text())["prompt"]
    assert "<Audio 1>" in target["prompt"]
    assert {"source_video", "video_mask_0", "audio_time_mask"} <= set(result["entry"]["bindings"])
    if start_still:
        video_node, slot = target["ref_videos.ref_video_0"]
        assert slot == 0 and target["ref_video_audios.ref_video_audio_0"] == [video_node, 2]
        assert graph[video_node]["inputs"]["video"] == bindings["video_reference_0"]
        assert observed["video_mask_0"] == bytes(1) + bytes([255]) * 143
        assert observed["audio_time_mask"] == bytes([255]) * 144
    else:
        trim = graph[target["ref_audios.ref_audio_0"][0]]
        assert trim["class_type"] == "TrimAudioDuration"
        loader = graph[trim["inputs"]["audio"][0]]
        assert loader["class_type"] == "LoadAudio"
        assert loader["inputs"]["audio"] == bindings["audio_reference_0"]
        window = bytes(48) + bytes([255]) * 48 + bytes(48)
        assert observed["video_mask_0"] == window
        assert observed["outside_mouth"] == bytes(144)
        assert observed["audio_time_mask"] == window


@pytest.mark.parametrize("conflict", ["seed", "guides"])
def test_public_plan_blocks_incompatible_joint_video_grants(conflict, assets, tmp_path, capsys):
    from astrid.packs.h3_av import cli

    edits = [{"stream": "video", "during": [0, 1]}, {"stream": "video", "during": [1, 2]}]
    media = [{"asset": "bike.mp4", "role": "timeline", "modality": "video",
              "at": {"frame": 0}, "range": [0, 3], "edit": edits}]
    if conflict == "seed":
        edits[0]["seed"], edits[1]["seed"] = 1, 2
    else:
        edits[0]["guides"], edits[1]["guides"] = ["a"], ["b"]
        media.extend([{"id": name, "asset": "frame-mask.png", "role": "reference", "modality": "image"}
                      for name in ("a", "b")])
    request = tmp_path / "joint.json"
    request.write_text(json.dumps({"version": 2, "prompt": "Edit", "duration": 3, "media": media}))
    mapping = tmp_path / "assets.json"
    mapping.write_text(json.dumps(assets))
    assert cli.main(["plan", "--spec", str(request), "--asset-map", str(mapping), "--out", str(tmp_path / "plan")]) == 0
    plan = json.loads(capsys.readouterr().out)
    assert plan["runtime_submission"] == "blocked_until_compilation"
    assert "different " + ("seeds" if conflict == "seed" else "reference sets") in str(plan["compilation"])


def test_public_plan_accepts_moving_mask(assets, tmp_path, capsys):
    from astrid.packs.h3_av import cli

    mask = tmp_path / "mask.mkv"
    _ffmpeg("-f", "lavfi", "-i", "nullsrc=s=1024x576:r=24:d=3", "-vf",
            "geq=lum='if(lt(X,512+mod(N,2)*64),255,0)':cb=128:cr=128,format=gray", "-c:v", "ffv1", mask)
    request = tmp_path / "moving.json"
    request.write_text(json.dumps({"version": 2, "prompt": "Edit", "duration": 3, "media": [
        {"asset": "bike.mp4", "role": "timeline", "modality": "video", "at": {"frame": 0},
         "range": [0, 3], "edit": [{"stream": "video", "during": [0, 3], "mask": {"asset": "mask"}}]}]}))
    mapping = tmp_path / "assets.json"
    mapping.write_text(json.dumps({**assets, "mask": str(mask)}))
    assert cli.main(["plan", "--spec", str(request), "--asset-map", str(mapping), "--out", str(tmp_path / "plan")]) == 0
    plan = json.loads(capsys.readouterr().out)
    assert plan["runtime_submission"] == "eligible"
    assert plan["bindings"]["regions"][0]["kind"] == "video"
    assert plan["bindings"]["regions"][0]["frames"] == 72
    assert any(row["binding"].startswith("video_mask") for row in plan["bindings"]["runtime"])
    samples = _ffmpeg("-i", mask, "-vf", "crop=1:1:540:10", "-pix_fmt", "gray", "-f", "rawvideo", "pipe:1")
    assert samples[:2] == bytes([0, 255])


def test_near_limit_reference_warnings_and_resources_reach_plan_and_build(assets, tmp_path, capsys):
    import importlib.util

    from astrid.core.generation.engine_facts import comfyui_facts
    from astrid.packs.h3_av import cli

    voice = tmp_path / "voice.wav"
    _ffmpeg("-f", "lavfi", "-i", "sine=frequency=660:sample_rate=48000:duration=3", voice)
    asset_map = {**assets, "voice.wav": str(voice)}
    document = {"version": 2, "prompt": "<Video 1> <Audio 1> <Audio 2>", "duration": 3,
                "media": [{"asset": "bike.mp4", "role": "reference", "modality": "video",
                           "range": [0, 2], "audio": True},
                          {"asset": "voice.wav", "role": "reference", "modality": "audio", "range": [0, 2]}]}
    request = tmp_path / "references.json"
    request.write_text(json.dumps(document))
    mapping = tmp_path / "assets.json"
    mapping.write_text(json.dumps(asset_map))
    assert cli.main(["plan", "--spec", str(request), "--asset-map", str(mapping), "--out", str(tmp_path / "plan")]) == 0
    public_plan = json.loads(capsys.readouterr().out)
    hook_path = SKILL.parent.parent / "extensions/vibecomfy.workflows/hooks.py"
    spec = importlib.util.spec_from_file_location("h3_near_limit_hooks", hook_path)
    hooks = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(hooks)
    built = hooks.build({"request": str(request), "asset_map": asset_map}, {}, tmp_path / "build", engine=comfyui_facts())
    for plan in (public_plan, built["plan"]):
        assert len([row for row in plan["warnings"] if row.get("limit") == "clip_seconds"]) == 2
    refs = built["plan"]["reference_view"]["references"]
    assert {row["modality"]: row["audio_duration_seconds"] for row in refs} == {"video": 2.0, "audio": 2.0}
    assert all("resource_estimate" in row for row in refs)
    assert str(tmp_path) not in json.dumps(built["plan"])


def test_public_plan_and_build_accept_mixed_fixed_and_generated_audio_at_44100(tmp_path, capsys):
    import importlib.util

    from astrid.core.generation.engine_facts import comfyui_facts
    from astrid.packs.h3_av import cli

    source, voice = tmp_path / "source.mkv", tmp_path / "voice.wav"
    _ffmpeg("-f", "lavfi", "-i", "color=c=blue:s=1024x576:r=24:d=1",
            "-f", "lavfi", "-i", "sine=frequency=440:sample_rate=44100:duration=1",
            "-c:v", "libx264", "-preset", "ultrafast", "-c:a", "pcm_s16le", "-shortest", source)
    _ffmpeg("-f", "lavfi", "-i", "sine=frequency=660:sample_rate=48000:duration=1", voice)
    document = {"version": 2, "duration": 1, "prompt": "Edit", "media": [
        {"asset": "scene", "role": "timeline", "modality": "video", "at": {"frame": 0}, "range": [0, 1],
         "edit": [{"stream": "video", "during": [0, 1], "mask": {"rectangle": [0, 0, 128, 128]}},
                  {"stream": "audio", "during": [0, "1/2"], "guides": ["fixed"]},
                  {"stream": "audio", "during": ["1/2", 1]}]},
        {"id": "fixed", "asset": "voice", "role": "reference", "modality": "audio"}]}
    request, mapping = tmp_path / "mixed.json", tmp_path / "assets.json"
    assets = {"scene": str(source), "voice": str(voice)}
    request.write_text(json.dumps(document))
    mapping.write_text(json.dumps(assets))
    assert cli.main(["plan", "--spec", str(request), "--asset-map", str(mapping), "--out", str(tmp_path / "plan")]) == 0
    plan = json.loads(capsys.readouterr().out)
    assert plan["runtime_submission"] == "eligible"
    assert plan["compilation"]["status"] == "compiled"
    hook_path = SKILL.parent.parent / "extensions/vibecomfy.workflows/hooks.py"
    spec = importlib.util.spec_from_file_location("h3_mixed_audio_hooks", hook_path)
    hooks = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(hooks)
    built = hooks.build({"request": str(request), "asset_map": assets}, {}, tmp_path / "build", engine=comfyui_facts())
    assert "source_audio_prepared" in built["bindings"]


@pytest.mark.parametrize("conflict", ["seed", "guides"])
def test_blocked_joint_plan_retains_inspection_pass_count(conflict, assets, tmp_path, capsys):
    from astrid.packs.h3_av import cli

    edits = [{"stream": "video", "during": [0, 1]}, {"stream": "video", "during": [1, 2]}]
    media = [{"asset": "bike.mp4", "role": "timeline", "modality": "video",
              "at": {"frame": 0}, "range": [0, 3], "edit": edits}]
    if conflict == "seed":
        edits[0]["seed"], edits[1]["seed"] = 1, 2
    else:
        edits[0]["guides"], edits[1]["guides"] = ["a"], ["b"]
        media.extend({"id": name, "asset": "frame-mask.png", "role": "reference", "modality": "image"}
                     for name in ("a", "b"))
    request = tmp_path / "request.json"
    request.write_text(json.dumps({"version": 2, "prompt": "Edit", "duration": 3, "media": media}))
    mapping = tmp_path / "assets.json"
    mapping.write_text(json.dumps(assets))
    assert cli.main(["plan", "--spec", str(request), "--asset-map", str(mapping), "--out", str(tmp_path / "plan")]) == 0
    plan = json.loads(capsys.readouterr().out)
    assert plan["pass_count"] == 2
    assert plan["compilation"]["status"] == "blocked"
    assert plan["runtime_submission"] == "blocked_until_compilation"
    assert all(item["source_binding"] == ("original_source" if index == 0 else "deferred_until_previous_verified")
               for index, item in enumerate(plan["passes"]))


@pytest.mark.parametrize('name', ['source-free', 'references', 'character-swap', 'continuation', 'fixed-audio-redub',
                                 'bridge', 'insert', 'continuation-guide'])
def test_installed_base_recipes_compile(name, tmp_path, monkeypatch):
    from astrid.core.generation.templates import fill, find

    video = tmp_path / 'video.mp4'
    _ffmpeg('-f', 'lavfi', '-i', 'color=c=blue:s=1024x576:r=24:d=3',
            '-f', 'lavfi', '-i', 'sine=frequency=440:sample_rate=48000:duration=3',
            '-c:v', 'libx264', '-preset', 'ultrafast', '-pix_fmt', 'yuv420p',
            '-c:a', 'aac', '-shortest', video)
    image = tmp_path / 'image.png'
    Image.new('RGB', (1024, 576), 'white').save(image)
    voice = tmp_path / 'voice.wav'
    _ffmpeg('-f', 'lavfi', '-i', 'sine=frequency=660:sample_rate=48000:duration=3', voice)
    refs = [{'id': 'performance', 'asset': 'video', 'role': 'reference', 'modality': 'video', 'range': [0, 2]},
            {'id': 'replacement', 'asset': 'image', 'role': 'reference', 'modality': 'image'}]
    values = {'duration': 3, 'prompt': 'In <Video 1> the person says, "Hello." See <Picture 1>.',
              'references': refs, 'source': 'video', 'source_range': [0, 3],
              'during': [0, 3], 'mask': 'image', 'voice': 'voice', 'voice_range': [0, 3]}
    if name not in ('references', 'character-swap'):
        values['prompt'] = 'The person says, \"Hello.\"'
    document = find(f'h3:{name}')
    # A continuation has a shorter retained prefix than its output.
    if name == 'continuation':
        values['source_range'] = [0, 2]
    if name == 'continuation-guide':
        values.update(duration=2.625, source_range=[0, 1.625], guide='image', guide_frame=62)
    asset_map = {'video': str(video), 'image': str(image), 'voice': str(voice)}
    if name in ('bridge', 'insert'):
        from tests.packs.h3_av.test_handle_build_compose import _bridge_media_fixture

        left = tmp_path / 'left.mkv'
        _bridge_media_fixture(left, 72, 7)
        asset_map['left'] = str(left)
        values.update(duration='141/24', size=[64, 32])
        if name == 'bridge':
            right = tmp_path / 'right.mkv'
            _bridge_media_fixture(right, 72, 23)
            asset_map['right'] = str(right)
            values.update(left='left', right='right', right_frame=102,
                          left_range=[{'frame': 0}, {'frame': 39}],
                          right_range=[{'frame': 0}, {'frame': 39}])
        else:
            values.update(source='left', insert_frame=51,
                          source_range=[{'frame': 7}, {'frame': 46}])
    assignments = [hole['name'] + '=' + json.dumps(values[hole['name']]) for hole in document['template']['holes']]
    request = fill(document, assignments)
    assert "continuation" not in request
    path = tmp_path / 'request.json'
    path.write_text(json.dumps(request))
    observed = {}
    real_build = entries.build_entry

    def capture(*args, **kwargs):
        built = real_build(*args, **kwargs)
        observed['graph'] = built['workflow'].compile('api', run_inputs=built['bindings'])
        return built

    monkeypatch.setattr(entries, 'build_entry', capture)
    result = generate.video(entry='h3', placement='runpod', dry_run=True, request=str(path),
                            asset_map=asset_map)
    assert result['status'] == 'ready', result
    assert observed['graph']
    if name == 'continuation-guide':
        graph = observed['graph']
        assert graph['prefix_context']['class_type'] == 'MiniMaxH3ExistingVideoMaskedContext'
        assert graph['prefix_assemble']['class_type'] == 'MiniMaxH3AssembleExtension'
        assert graph['timed_guide_0']['class_type'] == 'MiniMaxH3AddGuide'
        assert graph['timed_guide_0']['inputs']['frame_idx'] == 62


def test_typed_extension_emits_flag_free_document():
    from fractions import Fraction
    from astrid.packs.h3_av.shared.spec import H3Spec, Operation, Source, _normalize_spec

    operation = Operation("extend", (Fraction(2), Fraction(3)), stream="av")
    spec = H3Spec("Continue the action.", Fraction(3),
                  Source("source", (Fraction(0), Fraction(2))), ops=(operation,))
    document = {}
    normalized = _normalize_spec(spec, None, request_document=document)
    assert "continuation" not in document
    assert normalized.ops == (operation,)
    assert normalize_request(document).canonical.ops == (operation,)


def test_installed_template_occurrence_dry_run_and_replay(tmp_path, monkeypatch, capsys):
    import contextlib

    from astrid.core.generation import cli
    from astrid.sdk import shot_plan

    source, voice, mask = tmp_path / 'source.mp4', tmp_path / 'voice.wav', tmp_path / 'mask.png'
    _ffmpeg('-f', 'lavfi', '-i', 'color=c=blue:s=1024x576:r=24:d=4',
            '-f', 'lavfi', '-i', 'sine=frequency=440:sample_rate=48000:duration=4',
            '-c:v', 'libx264', '-preset', 'ultrafast', '-pix_fmt', 'yuv420p', '-c:a', 'aac', '-shortest', source)
    _ffmpeg('-f', 'lavfi', '-i', 'sine=frequency=660:sample_rate=48000:duration=3', voice)
    Image.new('L', (1024, 576), 255).save(mask)
    shot = {'payload': {'metadata': {'plan': {'line': 'She says, "Hello."',
            'inputs': [{'media': 'voice', 'use': 'voice', 'range': [0, 3],
                        'note': 'Delivery.'}]}}},
            'internal_timeline': {'tracks': [{'id': 'plate', 'kind': 'visual'}],
              'clips': [{'id': 'clip', 'clipType': 'media', 'track': 'plate', 'asset': 'a',
                         'at': 0, 'from': 0, 'to': 4}],
              'registry': {'assets': {'a': {'media_id': 'source'}}}}}
    rows = [{'shot_id': 's', 'occurrence_id': 'o1', 'duration_ms': 3000, 'source_offset': 0},
            {'shot_id': 's', 'occurrence_id': 'o2', 'duration_ms': 3000, 'source_offset': 1000}]
    monkeypatch.setattr(cli, '_open_client', lambda: contextlib.nullcontext(None))
    monkeypatch.setattr(shot_plan, '_open', lambda *args: {'shots': {'s': shot}, 'placements': rows})
    assert cli.main(['templates', 'list']) == 0
    assert 'h3:shot-fixed-audio-redub' in capsys.readouterr().out
    assert cli.main(['templates', 'show', 'h3:shot-fixed-audio-redub']) == 0
    shown = json.loads(capsys.readouterr().out)
    assert shown['template']['name'] == 'shot-fixed-audio-redub' and shown['request']['version'] == 2

    observed = []
    real_build = entries.build_entry

    def capture(*args, **kwargs):
        built = real_build(*args, **kwargs)
        observed.append(built['workflow'].compile('api', run_inputs=built['bindings']))
        return built

    monkeypatch.setattr(entries, 'build_entry', capture)
    common = ['video', '--entry', 'h3', '--template', 'h3:shot-fixed-audio-redub', '--from-shot', 'o2',
              '--project', 'p', '--timeline', 't', '--set', 'duration=3', '--set', 'during=[0,3]']
    with pytest.raises(GenerationReadinessError, match=r"shot 's'.*tag 'mask'.*missing tagged input"):
        cli.main([*common, '--dry-run'])
    assert not observed
    shot['payload']['metadata']['plan']['inputs'].append(
        {'media': 'mask', 'use': 'mask', 'note': 'Mouth.'})
    mapping = {'source': str(source), 'voice': str(voice), 'mask': str(mask)}
    asset_map = tmp_path / 'asset-map.json'
    asset_map.write_text(json.dumps(mapping))
    inputs = tmp_path / 'inputs.json'
    inputs.write_text(json.dumps({'asset_map': str(asset_map)}))
    filled = common
    assert cli.main([*filled, '--inputs-json', str(inputs), '--placement', 'runpod', '--dry-run']) == 0
    dry = json.loads(capsys.readouterr().out)
    assert dry['status'] == 'ready'
    occurrence = dry['template_source']['occurrence']
    assert occurrence['occurrence_id'] == 'o2' and occurrence['media'] == 'source' and occurrence['range'] == [1, 4]
    assert dry['template_source']['resolved_asset'] == str(source)
    assert len(observed) == 1
    written = tmp_path / 'written.json'
    assert cli.main([*filled, '--write', str(written)]) == 0
    capsys.readouterr()
    request = json.loads(written.read_text())
    assert request['media'][0]['asset'] == 'source' and request['media'][0]['range'] == [1, 4]
    assert request['media'][0]['edit'][0]['mask']['asset'] == 'mask'
    assert request['media'][1]['asset'] == 'voice' and request['media'][1]['range'] == [0, 3]
    assert request['prompt'] == 'She says, "Hello."'
    inputs.write_text(json.dumps({'request': str(written), 'asset_map': str(asset_map)}))
    assert cli.main(['video', '--entry', 'h3', '--inputs-json', str(inputs), '--placement', 'runpod', '--dry-run']) == 0
    replay = json.loads(capsys.readouterr().out)
    assert replay['status'] == 'ready' and len(observed) == 2
    assert observed[0] == observed[1]
    assert json.loads(written.read_text()) == request


def _guard_skill_recipes_and_requests(text, names):
    """Check linked and qualified recipe names and reject request text anywhere."""
    import re

    linked = re.findall(r'\[([^]]+)\]\(recipes/([^/)]+)\.json\)', text)
    assert linked
    for label, name in linked:
        assert label == name and name in names, name
    # Qualified names are meaningful even outside links and code spans. NAME is
    # the documented metavariable used in command examples.
    for name in re.findall(r'\bh3:([A-Za-z0-9_-]+)', text):
        assert name == 'NAME' or name in names, name
    for name in re.findall(r'\brecipes/([A-Za-z0-9_-]+)\.json\b', text):
        assert name in names, name
    assert not re.search(r'```(?:json|ya?ml)\s*\n', text, re.I)
    # A hole marker is documentation of the fill protocol, not a request.
    without_holes = re.sub(r'\{\s*["\']\$hole["\']\s*:\s*["\'][^"\']+["\']\s*\}', '', text)
    assert not re.search(r'["\'](?:version|prompt|media|settings|duration|continuation|output)["\']\s*:', without_holes), 'inline request text'
    assert not re.search(r'(?<![A-Za-z_])(?:version|prompt|media|settings|duration|continuation|output)\s*:\s*(?=[\[\{0-9\"\'])', without_holes), 'request text'


def _guard_skill_prose_fields(text, schema):
    """Check field notation throughout prose; commands and markup aren't fields."""
    import re

    defs = schema['$defs']
    roots = {'settings': defs['settings']['properties'],
             'output': schema['properties']['output']['properties'],
             'media': defs['media']['properties'], 'edit': defs['edit']['properties']}
    for path in re.findall(r'(?<![\w/-])(?:settings|output|media|edit)(?:\.[A-Za-z_][A-Za-z_0-9]*)+', text):
        root, *parts = path.split('.')
        props = roots[root]
        for part in parts:
            assert part in props, path
            node = props[part]
            if '$ref' in node:
                node = defs[node['$ref'].rsplit('/', 1)[-1]]
            props = node.get('properties', {})
    fields = set(schema['properties'])
    for props in roots.values():
        fields.update(props)
    # Backticked bare identifiers in prose are field notation except these
    # explicitly documented non-fields. Unknown identifiers cannot silently
    # become invented request fields.
    nonfields = {'describe', 'end', 'template', 'request'}
    # Match complete backtick delimiters so a fenced command cannot consume
    # one delimiter of a later inline field and hide that field from the guard.
    for _, token in re.findall(r'(?<!`)(`+)(?!`)(.*?)\1(?!`)', text, re.S):
        if re.fullmatch(r'[a-z_][a-z_0-9]*', token):
            assert token in fields or token in nonfields, token
        match = re.fullmatch(r'role:\s*([a-z_]+)', token)
        if match:
            assert match.group(1) in defs['media']['properties']['role']['enum'], token


def test_skill_recipe_links_resolve_to_installed_templates():
    """The guide names installed recipes and carries no request examples."""
    import re
    from astrid.core.generation.templates import find, installed

    rows = {name.removeprefix('h3:'): path for name, path, _ in installed()
            if name.startswith('h3:')}
    text = SKILL.read_text()
    _guard_skill_recipes_and_requests(text, set(rows))
    assert all(path.is_file() for path in rows.values())
    for name in re.findall(r'\[[^]]+\]\(recipes/([^/)]+)\.json\)', text):
        assert find(f'h3:{name}')['template']['name'] == name


@pytest.mark.parametrize(('guard', 'bad', 'reason'), [
    pytest.param(_guard_skill_recipes_and_requests,
                 ' Inline request: `{"version": 2, "prompt": "x"}`.',
                 'inline request text', id='inline-json-request'),
    pytest.param(_guard_skill_recipes_and_requests,
                 ' Inline version: 2 and prompt: x.',
                 'request text', id='inline-request-fields'),
    pytest.param(_guard_skill_recipes_and_requests,
                 '\nversion: 2\nprompt: x\n',
                 'request text', id='multiline-request-fields'),
    pytest.param(_guard_skill_recipes_and_requests,
                 ' Try h3:imaginary-recipe for this shot.',
                 'imaginary-recipe', id='unknown-recipe'),
    pytest.param(_guard_skill_prose_fields, ' Set settings.imaginary to 1.',
                 'settings.imaginary', id='unknown-setting'),
    pytest.param(_guard_skill_prose_fields, ' Set settings.turbo.imaginary to 1.',
                 'settings.turbo.imaginary', id='unknown-nested-setting'),
    pytest.param(_guard_skill_prose_fields, ' Set `imaginary_field` to 1.',
                 'imaginary_field', id='unknown-bare-field'),
    pytest.param(_guard_skill_prose_fields, ' Use `role: imaginary`.',
                 'role: imaginary', id='invalid-role-value'),
])
@pytest.mark.parametrize('context', [
    pytest.param('', id='plain'),
    pytest.param('\n```sh\nastrid generate templates show h3:NAME\n```\n',
                 id='after-shell-fence'),
])
def test_skill_guards_reject_bad_prose(guard, bad, reason, context):
    """Each control is invalid and rejected for its own reason, even after a fence."""
    import re
    from astrid.core.generation.templates import installed

    text = SKILL.read_text() + context
    names = {name.removeprefix('h3:') for name, _, _ in installed() if name.startswith('h3:')}
    schema = json.loads((SKILL.parent.parent / 'schemas/request.v2.json').read_text())
    if guard is _guard_skill_prose_fields:
        allowed = schema
        # Check the live schema before expecting rejection: a newly admitted
        # field or value must not silently turn a control into valid prose.
        if reason == 'settings.imaginary':
            assert 'imaginary' not in schema['$defs']['settings']['properties']
        elif reason == 'settings.turbo.imaginary':
            assert 'imaginary' not in schema['$defs']['settings']['properties']['turbo']['properties']
        elif reason == 'role: imaginary':
            # role is real; this control rejects its value, not its field name.
            assert 'imaginary' not in schema['$defs']['media']['properties']['role']['enum']
        else:
            fields, nodes = set(), [schema]
            while nodes:
                node = nodes.pop()
                if isinstance(node, dict):
                    fields.update(node.get('properties', {}))
                    nodes.extend(node.values())
                elif isinstance(node, list):
                    nodes.extend(node)
            assert reason not in fields, reason
    else:
        allowed = names
        if reason == 'imaginary-recipe':
            assert reason not in names
    guard(text, allowed)
    with pytest.raises(AssertionError, match=rf'^{re.escape(reason)}(?:\n|$)'):
        guard(text + bad, allowed)


def test_skill_kind_table_matches_describe_and_schema():
    """Available kinds and documented request fields track the public contract."""
    import re
    from astrid.core.generation.entries import describe_entry

    text = SKILL.read_text()
    rows = re.findall(r'^\| (\w+) \| (.+?) \| (.+?) \|$', text, re.M)
    kinds = {name.lower(): left + ' ' + right for name, left, right in rows}
    capabilities = describe_entry('h3')['capabilities']
    available = {name.lower() for name, facts in capabilities.items() if facts.get('status') != 'unavailable'}
    assert available <= kinds.keys()
    schema = json.loads((SKILL.parent.parent / 'schemas/request.v2.json').read_text())
    definitions = schema['$defs']
    _guard_skill_prose_fields(text, schema)
    properties = {'place': {**schema['properties'], **definitions['media']['properties']},
                  'reference': {**schema['properties'], **definitions['media']['properties']},
                  'edit': {**definitions['media']['properties'], **definitions['edit']['properties']},
                  'settings': {**schema['properties'], **definitions['settings']['properties']},
                  'lora': definitions['settings']['properties'],
                  'guide': definitions['edit']['properties'],
                  'prompt': schema['properties']}
    for field in re.findall(r'`settings\.([a-z_]+)`', text):
        assert field in definitions['settings']['properties'], field
    for field in re.findall(r'`output\.([a-z_]+)`', text):
        assert field in schema['properties']['output']['properties'], field
    for kind, fields in kinds.items():
        if kind not in properties:
            continue
        for field in re.findall(r'`([^`]+)`', fields):
            if field.startswith('role: '):
                assert field.split(': ', 1)[1] in definitions['media']['properties']['role']['enum']
            else:
                assert field.split('.')[-1] in properties[kind], (kind, field)


def test_skill_length_leaves_room_for_later_sections():
    # CC-6 authoring cap, including front matter; Plans 68 and 70 add sections.
    actual = len(SKILL.read_text().splitlines())
    allowed = 120
    assert actual <= allowed, f'H3 skill has {actual} lines; allowed {allowed}'


@pytest.mark.parametrize(("name", "frames", "holds"), [
    ("exact-first-last", [0, 71], [[0, 1], [69, 72]]),
    ("exact-mid-shot-still", [37], [[35, 39]]),
])
def test_exact_chunk_still_recipes_compile(name, frames, holds, tmp_path, monkeypatch):
    from astrid.core.generation.templates import fill, find
    from astrid.packs.h3_av.shared.generation import describe_capabilities

    template = find(f"h3:{name}")
    assets = {}
    values = {"prompt": "The scene changes gradually, with quiet room tone."}
    for index, hole in enumerate(template["template"]["holes"]):
        key = hole["name"]
        if key == "prompt":
            continue
        image = tmp_path / f"{key}.png"
        Image.new("RGB", (1024, 576), (30 + index * 50, 90, 180)).save(image)
        assets[key] = str(image)
        values[key] = key
    document = fill(template, [key + "=" + json.dumps(value) for key, value in values.items()])
    observed = {}
    real_build = entries.build_entry

    def capture(*args, **kwargs):
        built = real_build(*args, **kwargs)
        observed["graph"] = built["workflow"].compile("api", run_inputs=built["bindings"])
        observed["view"] = built["plan"]["resolved_job_view"]
        return built

    monkeypatch.setattr(entries, "build_entry", capture)
    result = generate.video(entry="h3", placement="runpod", dry_run=True,
                            request=_request_file(tmp_path, document), asset_map=assets)
    assert result["status"] == "ready" and result["issues"] == [] and result["fixes"] == [], result
    view = observed["view"]
    assert view["delivered_frame_count"] == 72
    assert not view.get("guides")
    assert [row["requested_frame"] for row in view["stills"]] == frames
    assert [row["delivered_hold"] for row in view["stills"]] == holds
    assert all(row["hold"] == "chunk" for row in view["stills"])
    assert view["delivered_ownership"]["audio_samples"] == {"protected": [], "generated": [[0, 144000]]}
    graph = observed["graph"]
    assert not any(node["class_type"] == "MiniMaxH3AddGuide" for node in graph.values())
    assert any(node["class_type"] == "SamplerCustomAdvanced" for node in graph.values())
    assert describe_capabilities()["place"]["limits"]["timeline_image_frame"]["status"] == "compiles"


@pytest.mark.parametrize(("name", "frames"), [
    ("guided-end", [23]),
    ("soft-keyframe", [5, 17]),
])
def test_timed_guide_recipes_fill_dry_run_and_compile(name, frames, tmp_path, monkeypatch):
    from astrid.core.generation.templates import fill, find

    first, second = tmp_path / "first.png", tmp_path / "second.png"
    Image.new("RGB", (64, 64), "red").save(first)
    Image.new("RGB", (64, 64), "blue").save(second)
    assets = {"first": str(first), "second": str(second)}
    values = {"duration": 1, "prompt": "A bicycle rolls along a wall.",
              "end_image": "second", "first_image": "first", "first_frame": 5,
              "second_image": "second", "second_frame": 17}
    template = find(f"h3:{name}")
    request = fill(template, [hole["name"] + "=" + json.dumps(values[hole["name"]])
                              for hole in template["template"]["holes"]])
    assert len(request["media"]) == len(frames)
    assert all(row["role"] == "guide" for row in request["media"])
    if name == "guided-end":
        assert request["media"][0]["at"] == -1
    path = tmp_path / "request.json"
    path.write_text(json.dumps(request))
    observed = {}
    real_build = entries.build_entry

    def capture(*args, **kwargs):
        built = real_build(*args, **kwargs)
        observed["graph"] = built["workflow"].compile("api", run_inputs=built["bindings"])
        return built

    monkeypatch.setattr(entries, "build_entry", capture)
    result = generate.video(entry="h3", placement="runpod", dry_run=True,
                            request=str(path), asset_map=assets)
    assert result["status"] == "ready" and result["issues"] == [] and result["fixes"] == [], result
    graph = observed["graph"]
    guides = [(node_id, node["inputs"]) for node_id, node in graph.items()
              if node["class_type"] == "MiniMaxH3AddGuide"]
    assert [inputs["frame_idx"] for _, inputs in guides] == frames
    assert all(graph[inputs["image"][0]]["class_type"] == "LoadImage"
               for _, inputs in guides)
    if name == "soft-keyframe":
        assert guides[0][1]["image"] != guides[1][1]["image"]
        assert guides[1][1]["positive"][0] == guides[0][0]
        assert guides[1][1]["latent"] == guides[0][1]["latent"]
    assert entries.describe_entry("h3")["capabilities"]["guide"]["params"]["role"]["status"] == "compiles"


# CS-8: proof of the authored recipes via public admission and the real CPU graph.
@pytest.fixture
def cs8_inputs(tmp_path):
    source = tmp_path / "source.mkv"
    _ffmpeg("-f", "lavfi", "-i", "color=c=blue:s=1024x576:r=24:d=6",
            "-f", "lavfi", "-i", "sine=frequency=440:sample_rate=48000:duration=6",
            "-c:v", "libx264", "-preset", "ultrafast", "-pix_fmt", "yuv420p",
            "-c:a", "pcm_s16le", "-t", "6", source)
    start, replacement, mask = [tmp_path / name for name in ("start.png", "replacement.png", "mask.png")]
    Image.new("RGB", (1024, 576), "yellow").save(start)
    Image.new("RGB", (1024, 576), "red").save(replacement)
    mouth = Image.new("L", (1024, 576))
    mouth.paste(255, (448, 320, 576, 384))
    mouth.save(mask)
    left, right, cue = [tmp_path / name for name in ("left.wav", "right.wav", "curve.wav")]
    for path, freq, rate in ((left, 660, 48000), (right, 880, 48000), (cue, 220, 32000)):
        _ffmpeg("-f", "lavfi", "-i", f"sine=frequency={freq}:sample_rate={rate}:duration=3",
                "-c:a", "pcm_s16le", path)
    return {name: str(path) for name, path in (
        ("source", source), ("start", start), ("replacement", replacement), ("mask", mask),
        ("left", left), ("right", right), ("cue", cue))}


def _cs8_fill(name, inputs, values):
    from astrid.core.generation.templates import fill, find
    template = find(name)
    assignments = [hole["name"] + "=" + json.dumps(values[hole["name"]])
                   for hole in template["template"]["holes"] if "set" in hole["source"]]
    return fill(template, assignments, shot={"shot_id": "cs8", "shot": {"inputs": inputs}})


def _cs8_observe(monkeypatch):
    observed = {}
    real_build = entries.build_entry

    def capture(*args, **kwargs):
        built = real_build(*args, **kwargs)
        observed["graph"] = built["workflow"].compile("api", run_inputs=built["bindings"])
        observed["view"] = built["plan"]["resolved_job_view"]
        return built

    monkeypatch.setattr(entries, "build_entry", capture)
    return observed


@pytest.mark.parametrize("name", ["speech-on-still", "speech-redub", "speech-continue",
                                  "two-speakers", "late-lora"])
def test_cs8_native_recipes_fill_dry_run_and_compile(name, cs8_inputs, tmp_path, monkeypatch):
    from astrid.core.generation.templates import fill, find
    from astrid.packs.h3_av.shared.generation import describe_capabilities

    inputs = [{"use": "start", "media": "start"},
              {"use": "voice", "media": "left", "range": [0, 3], "for": "speaker"},
              {"use": "source", "media": "source", "range": [0, 2 if name == "speech-continue" else 6]},
              {"use": "mask", "media": "mask"}]
    values = {"opening": "A woman listens silently.", "speech": 'The woman uses <Audio 1> as her voice and says "I saved you a seat."',
              "reaction": "She watches silently."}
    if name == "two-speakers":
        inputs = [{"use": "voice", "media": "right", "range": [0, 3], "for": "right"},
                  {"use": "voice", "media": "left", "range": [0, 3], "for": "left"}]
        values = {"left_line": "The left person speaks in <Audio 1>; the right listens.",
                  "right_line": "The right person replies in <Audio 2>; the left listens."}
    if name == "late-lora":
        inputs = [{"use": "character", "media": "source", "range": [1, 3], "for": "performance"},
                  {"use": "character", "media": "replacement", "for": "replacement"}]
        values = {"duration": 1, "prompt": "Replace the person in <Video 1> with <Picture 1>."}
        assert describe_capabilities()["LoRA"]["shared_fields"]["phase"]["status"] == "compiles"
    if name == "speech-on-still":
        # Deterministic refusal/recovery witness, not a model cold read.
        with pytest.raises(ValueError, match=r"tag 'voice'.*missing tagged input"):
            _cs8_fill("h3:" + name, [row for row in inputs if row["use"] != "voice"], values)
    request = _cs8_fill("h3:" + name, inputs, values)
    if name == "speech-on-still":
        standalone = fill(find("h3:" + name), [
            key + "=" + json.dumps(value) for key, value in {
                **values, "start": "start", "voice": "left", "voice_range": [0, 3],
            }.items()])
        assert standalone == request
    observed = _cs8_observe(monkeypatch)
    result = generate.video(entry="h3", placement="runpod", dry_run=True,
                            request=_request_file(tmp_path, request), asset_map=cs8_inputs)
    assert result["status"] == "ready" and result["issues"] == [] and result["fixes"] == [], result
    view = observed["view"]
    classes = {row["class_type"] for row in observed["graph"].values()}
    assert "SamplerCustomAdvanced" in classes
    if name.startswith("speech-"):
        assert view["prompt_timing"]["status"] == "soft"
        assert [row["interval"] for row in view["prompt_timing"]["segments"]] == [[0, 48], [48, 96], [96, 144]]
        assert any(row["tag"] == "<Audio 1>" and row["for"] == "speaker"
                   and not row["soundtrack"] for row in view["tag_bindings"])
        if name == "speech-on-still":
            assert [row["requested_frame"] for row in view["stills"]] == [0]
            assert view["delivered_ownership"]["video_frames"]["protected"][0][0] == 0
        elif name == "speech-continue":
            assert "MiniMaxH3ExistingVideoMaskedContext" in classes
            assert view["delivered_ownership"]["audio_samples"]["protected"] == [[0, 96000]]
        else:
            assert "H3V2VGranularFractionalDenoise" in classes
    elif name == "two-speakers":
        assert view["prompt_timing"]["status"] == "soft"
        assert [(row["tag"], row["for"], row["soundtrack"]) for row in view["tag_bindings"]] == [
            ("<Audio 1>", "left", False), ("<Audio 2>", "right", False)]
    else:
        assert {"CreateHookLoraModelOnly", "ConditioningSetProperties"} <= classes


def test_cs8_control_motion_names_requirement_and_refuses_unqualified(cs8_inputs, tmp_path):
    from astrid.core.generation.templates import find
    from astrid.packs.h3_av.shared.generation import describe_capabilities

    document = find("h3:control-motion")
    assert "minimax_h3_fun_controlnet_union_pruned_int8_convrot.safetensors" in document["template"]["purpose"]
    capability = describe_capabilities()["control"]
    assert capability["status"] == "unavailable", "If qualified, add the compiled-path proof for this recipe."
    request = _cs8_fill("h3:control-motion",
                        [{"use": "motion", "media": "source", "range": [0, 3]}],
                        {"duration": 3, "prompt": "A dancer turns.", "control_type": "pose"})
    with pytest.raises(GenerationReadinessError, match="role control is unavailable") as refused:
        generate.video(entry="h3", placement="runpod", dry_run=True,
                       request=_request_file(tmp_path, request), asset_map=cs8_inputs)
    assert "supported control types: none" in str(refused.value)
    assert capability["reason"] in str(refused.value)


def test_cs8_intent_index_lists_native_recipes():
    from astrid.packs.h3_av.shared.contributions import assemble_snapshot
    from astrid.packs.h3_av.shared.generation import LIMITS, describe_intent_index
    from astrid.core.generation.templates import find

    groups = describe_intent_index(assemble_snapshot(LIMITS))
    names = {name for group in groups for row in group["contributions"] for name in row["templates"]}
    for name in ("speech-on-still", "speech-redub", "speech-continue", "two-speakers", "control-motion", "late-lora"):
        assert "h3:" + name in names
        assert find("h3:" + name)["template"]["name"] == name


def test_cs8_optional_curve_recipe_discovery_and_compile(cs8_inputs, tmp_path, monkeypatch):
    import shutil
    from astrid.core.generation.templates import find, installed

    # Stage the exact reviewed provider's recipe bytes on the existing offline
    # package fixture. This is discovery, not a real installation or node run.
    root = Path(__file__).resolve().parents[3]
    # The global autouse fixture already creates an isolated HOME.
    home = Path.home()
    monkeypatch.delenv("ASTRID_PACKS_PATH", raising=False)
    monkeypatch.setenv("ASTRID_SOURCE_STATE", str(tmp_path / "source-state.json"))
    name = "h3_nkd_steering:curve-guided-action"
    assert "h3:speech-on-still" in {row[0] for row in installed()}
    assert name not in {row[0] for row in installed()}
    with pytest.raises(ValueError, match="unknown template"):
        find(name)

    pack = home / "Astrid" / "packs" / "h3_nkd_steering"
    shutil.copytree(root / "tests/fixtures/h3_nkd_package/h3_nkd_steering", pack)
    recipes = pack / "docs" / "recipes"
    recipes.mkdir()
    # Exact bytes from poms_packs@2bcb211e69f23c0081cb969de92b1ef6a49eb340.
    shutil.copyfile(Path(__file__).parent / "fixtures/cs8/curve-guided-action.json",
                    recipes / "curve-guided-action.json")
    assert name in {row[0] for row in installed()}
    assert "h3:speech-on-still" in {row[0] for row in installed()}
    purpose = find(name)["template"]["purpose"]
    assert "h3_nkd_steering.media_curve" in purpose and "NKDEventCurveAudio" in purpose
    request = _cs8_fill(name, [{"use": "layout", "media": "cue", "at": 0}],
                        {"duration": 3, "prompt": "A cyclist accelerates and slows."})
    observed = _cs8_observe(monkeypatch)
    result = generate.video(entry="h3", placement="runpod", dry_run=True,
                            request=_request_file(tmp_path, request), asset_map=cs8_inputs)
    assert result["status"] == "ready" and result["issues"] == [] and result["fixes"] == [], result
    guides = observed["view"]["guides"]
    assert len(guides) == 1 and guides[0]["resolved_frame"] == 0 and guides[0]["phase"] == [0, 0.2]
    classes = {row["class_type"] for row in observed["graph"].values()}
    assert {"LoadAudio", "ConditioningSetTimestepRange", "MiniMaxH3AddGuide"} <= classes
    assert not ({"NKDEventCurveAudio", "NKDMiniMaxGuides"} & classes)
