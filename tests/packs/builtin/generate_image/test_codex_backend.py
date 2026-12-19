from __future__ import annotations

import json
import subprocess
from pathlib import Path

import pytest

from astrid.core.generation.backends import GenerationResult
from astrid.core.generation.backends.codex import CodexBackend
from astrid.core.model_catalog.registry import ModelRegistry

PNG_BYTES = (
    b"\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR\x00\x00\x00\x01\x00\x00\x00\x01"
    b"\x08\x02\x00\x00\x00\x90wS\xde\x00\x00\x00\x0cIDATx\x9cc\xf8\x0f"
    b"\x00\x00\x01\x01\x00\x05\x18\xd8N\x00\x00\x00\x00IEND\xaeB`\x82"
)


SESSION_ID = "11111111-1111-1111-1111-111111111111"


def _image_entry():
    return ModelRegistry.load_default().get_by_mode("flux-dev", "t2i")


def test_codex_backend_copies_fresh_png_and_attaches_reference(
    tmp_path: Path,
) -> None:
    entry, _mode_spec = _image_entry()
    generated_root = tmp_path / "generated_images"
    session_dir = generated_root / SESSION_ID
    session_dir.mkdir(parents=True)
    reference = tmp_path / "reference.png"
    reference.write_bytes(PNG_BYTES)
    seen: dict[str, object] = {}

    def fake_runner(cmd, **kwargs):
        seen["cmd"] = cmd
        seen["kwargs"] = kwargs
        (session_dir / "ig_result.png").write_bytes(PNG_BYTES)
        return subprocess.CompletedProcess(
            cmd,
            0,
            stdout=f"model: reported-model\nsession id: {SESSION_ID}\nGENERATED\n",
        )

    backend = CodexBackend(runner=fake_runner, generated_images_dir=generated_root)
    out_dir = tmp_path / "out"

    result = backend.generate(
        entry=entry,
        mode="t2i",
        params={
            "prompt": "a red bicycle",
            "seed": 7,
            "quality": "low",
            "background": "transparent",
            "image_ref": str(reference),
            "timeout": 12,
        },
        out_dir=out_dir,
    )

    assert result.ok is True
    assert result.image_paths == [out_dir.resolve() / "codex_000.png"]
    assert result.image_paths[0].read_bytes() == PNG_BYTES
    assert result.model_actual == "reported-model"
    assert result.request_id == SESSION_ID
    assert result.source_urls == [str(session_dir / "ig_result.png")]
    assert result.output_metadata == [{}]
    cmd = seen["cmd"]
    assert isinstance(cmd, list)
    assert cmd[0:2] == ["codex", "exec"]
    assert any(part == f"--image={reference}" for part in cmd)
    assert seen["kwargs"]["timeout"] == 12  # type: ignore[index]
    assert seen["kwargs"]["stdin"] is subprocess.DEVNULL  # type: ignore[index]
    assert cmd[cmd.index("--sandbox") + 1] == "read-only"
    assert "model_reasoning_effort=high" in cmd
    assert "-m" not in cmd


def test_managed_codex_writes_redacted_temporary_session_diagnostics(tmp_path, monkeypatch):
    from astrid.core.generation.backends.codex import managed_attempt_home

    entry, _mode_spec = _image_entry()
    attempt_home = tmp_path / "codex-home"
    rollout = attempt_home / "sessions" / SESSION_ID / "rollout-000.jsonl"
    rollout.parent.mkdir(parents=True)
    rollout.write_text("\n".join([
        json.dumps({"timestamp": "2026-12-02T10:00:00Z", "type": "session_meta", "payload": {
            "model": "actual-codex-model", "reasoning_effort": "xhigh",
        }}),
        json.dumps({"timestamp": "2026-12-02T10:00:04Z", "type": "response_item", "payload": {
            "type": "function_call", "name": "image_gen.imagegen", "arguments": {
                "prompt": "secret=private", "size": "1536x1024", "quality": "high",
            },
        }}),
        json.dumps({"timestamp": "2026-12-02T10:00:06Z", "type": "response_item", "payload": {
            "type": "function_call", "name": "image_generation", "arguments": {},
        }}),
    ]), encoding="utf-8")
    (attempt_home / "auth.json").write_text('{"access_token":"never-copy-this"}', encoding="utf-8")
    generated = attempt_home / "generated_images" / SESSION_ID
    generated.mkdir(parents=True)

    def runner(cmd, **kwargs):
        (generated / "ig_result.png").write_bytes(PNG_BYTES)
        assert kwargs["stdout"] is subprocess.PIPE and kwargs["stderr"] is subprocess.PIPE
        return subprocess.CompletedProcess(cmd, 0, stdout=f"session id: {SESSION_ID}\n", stderr="provider notice\n")

    backend = CodexBackend(runner=runner, generated_images_dir=attempt_home / "generated_images")
    out = tmp_path / "out" / "images"
    with managed_attempt_home(attempt_home):
        result = backend.generate(entry, "t2i", {
            "prompt": "a red bicycle", "model": "requested-model", "reasoning": "high",
            "prompt_mode": "verbatim",
            "diagnostics_retention_seconds": 300,
        }, out)

    assert result.model_actual == "actual-codex-model"
    assert result.backend_metadata["reasoning_effort"] == "xhigh"
    assert result.backend_metadata["wall_time_ms"] == 6000
    assert result.backend_metadata["time_to_first_image_ms"] == 4000
    assert result.backend_metadata["image_generation_count"] == 2
    assert result.backend_metadata["image_tool_calls"] == [
        {"prompt": "secret=private", "size": "1536x1024", "quality": "high"},
        {"prompt": None},
    ]
    assert result.backend_metadata["prompt_rewritten"] is True
    assert result.diagnostics_path is not None and result.diagnostics_path.name == "codex-session.json"
    payload = json.loads(result.diagnostics_path.read_text(encoding="utf-8"))
    assert payload["retention_seconds"] == 300
    assert payload["image_tool_calls"] == result.backend_metadata["image_tool_calls"]
    assert payload["stderr"] == "provider notice\n"
    assert "never-copy-this" not in result.diagnostics_path.read_text(encoding="utf-8")
    assert "<redacted>" in result.diagnostics_path.read_text(encoding="utf-8")
    from astrid.core._shared import run_logs
    declarations = run_logs.read_declared(tmp_path / "out")
    assert declarations[0][0].name == "codex-session"
    assert declarations[0][0].durability == "temporary"


def test_managed_codex_succeeds_without_a_rollout(tmp_path):
    from astrid.core.generation.backends.codex import managed_attempt_home

    entry, _mode_spec = _image_entry()
    attempt_home = tmp_path / "codex-home"
    generated = attempt_home / "generated_images" / SESSION_ID
    generated.mkdir(parents=True)

    def runner(cmd, **kwargs):
        (generated / "ig_result.png").write_bytes(PNG_BYTES)
        return subprocess.CompletedProcess(cmd, 0, stdout=f"model: reported-model\nsession id: {SESSION_ID}\n")

    backend = CodexBackend(runner=runner, generated_images_dir=attempt_home / "generated_images")
    with managed_attempt_home(attempt_home):
        result = backend.generate(entry, "t2i", {"prompt": "no rollout"}, tmp_path / "out")

    assert result.ok
    assert result.model_actual == "reported-model"
    assert result.backend_metadata["rollout_count"] == 0
    assert result.diagnostics_path is not None


@pytest.mark.parametrize("source_size,target_size", [((1939, 811), (1920, 800)), ((1672, 941), (1536, 864)), ((11, 17), (8, 3)), ((17, 11), (3, 8))])
def test_codex_conforms_each_image_and_records_metadata(tmp_path, source_size, target_size):
    from PIL import Image
    from astrid.core.generation.backends.codex import _build_codex_prompt

    session = tmp_path / "generated" / SESSION_ID
    session.mkdir(parents=True)
    def runner(cmd, **kwargs):
        for index in range(2):
            Image.new("RGB", source_size, (index * 100, 20, 30)).save(session / f"ig_{index}.png")
        return subprocess.CompletedProcess(cmd, 0, stdout=f"session id: {SESSION_ID}")

    entry, _ = _image_entry()
    params = {"prompt": "test", "size": f"{target_size[0]}x{target_size[1]}"}
    result = CodexBackend(runner=runner, generated_images_dir=session.parent).generate(entry, "t2i", params, tmp_path / "out")
    assert len(result.image_paths) == 2
    for path, metadata in zip(result.image_paths, result.output_metadata):
        with Image.open(path) as image:
            assert image.size == target_size
        assert metadata == {"requested_size": list(target_size), "delivered_size": list(target_size),
                            "source_size": list(source_size), "conform": "center_crop+resize"}
    assert f"{target_size[0] / target_size[1]:.2f}:1" in _build_codex_prompt(params)


def test_codex_center_crop_discards_edges(tmp_path):
    from PIL import Image
    from astrid.core.generation.backends.codex import _conform_image
    path = tmp_path / "source.png"
    image = Image.new("RGB", (9, 5), "red")
    for x in range(2, 7):
        for y in range(5):
            image.putpixel((x, y), (0, 255, 0))
    image.save(path)
    _conform_image(path, (5, 5))
    with Image.open(path) as output:
        assert set(output.getdata()) == {(0, 255, 0)}


def test_codex_backend_fails_loud_when_session_has_no_png(tmp_path: Path) -> None:
    entry, _mode_spec = _image_entry()
    generated_root = tmp_path / "generated_images"
    (generated_root / SESSION_ID).mkdir(parents=True)

    def fake_runner(cmd, **kwargs):
        return subprocess.CompletedProcess(
            cmd,
            0,
            stdout=f"session id: {SESSION_ID}\nGENERATED\n",
        )


    backend = CodexBackend(runner=fake_runner, generated_images_dir=generated_root)
    with pytest.raises(RuntimeError, match="produced no ig_\\*.png"):
        backend.generate(entry=entry, mode="t2i", params={"prompt": "a red bicycle"}, out_dir=tmp_path / "out")


def test_codex_attaches_all_reference_roles_in_order(tmp_path: Path) -> None:
    from astrid.core.generation.backends.codex import _build_codex_prompt
    paths = [tmp_path / name for name in ("source.png", "style.png", "brand.png", "extra.png")]
    for path in paths:
        path.write_bytes(PNG_BYTES)
    params = dict(zip(("image_ref", "style_ref", "brand_ref"), map(str, paths)))
    params["extra_refs"] = [{"path": str(paths[3]), "role": "prop reference"}]
    params["prompt"] = "Restyle source using both guides"
    seen = []

    def runner(cmd, **kwargs):
        seen.extend(cmd)
        return subprocess.CompletedProcess(cmd, 0, stdout=f"session id: {SESSION_ID}\nGENERATED")

    CodexBackend(runner=runner)._run_codex_once(params)
    assert [arg for arg in seen if arg.startswith("--image=")] == [f"--image={p}" for p in paths]
    assert "brand guide" in _build_codex_prompt(params)
    assert seen[seen.index("--enable") + 1] == "image_generation"


@pytest.mark.parametrize("mode", ["agent", "verbatim"])
def test_codex_prompt_building_by_mode(mode):
    from astrid.core.generation.backends.codex import _build_codex_prompt

    exact = "  keep these words\nexactly as written  "
    prompt = _build_codex_prompt({"prompt": exact, "prompt_mode": mode})
    if mode == "agent":
        assert "Image: keep these words\nexactly as written" in prompt
    else:
        assert "Call the built-in image_generation tool exactly once" in prompt
        assert "Make no other tool calls" in prompt
        assert f"Exact image tool prompt:\n{exact}" in prompt


def test_verbatim_prompt_preamble_and_rewrite_detection(tmp_path):
    from astrid.core.generation.backends.codex import _build_codex_prompt

    reference = tmp_path / "reference.png"
    reference.write_bytes(PNG_BYTES)
    caller_prompt = "Do not alter this sentence."
    params = {
        "prompt": caller_prompt, "prompt_mode": "verbatim",
        "extra_refs": [{"path": str(reference), "role": "keep the silhouette"}],
    }
    built = _build_codex_prompt(params)
    assert built.index("Reference 1: keep the silhouette") < built.index(caller_prompt)


def test_codex_missing_reference_fails_before_launch(tmp_path: Path) -> None:
    def runner(*args, **kwargs):
        pytest.fail("must not launch Codex with a missing reference")

    with pytest.raises(RuntimeError, match="style_ref"):
        CodexBackend(runner=runner)._run_codex_once({
            "prompt": "edit", "style_ref": str(tmp_path / "missing.png")
        })


def test_managed_codex_uses_verified_outer_sandbox(tmp_path, monkeypatch):
    seen = []
    def runner(cmd, **kwargs):
        seen.extend(cmd)
        return subprocess.CompletedProcess(cmd, 0, stdout=f"session id: {SESSION_ID}")
    monkeypatch.setenv("ASTRID_CODEX_ATTEMPT_HOME", str(tmp_path))
    monkeypatch.setenv("ASTRID_BROKER_PROXY", "http://127.0.0.1:12345")
    monkeypatch.setenv("ASTRID_NETWORK_POLICY", json.dumps({
        "proxy": "http://127.0.0.1:12345", "broker": {"host_managed": True, "enforced": True}
    }))
    CodexBackend(runner=runner)._run_codex_once({"prompt": "test"})
    assert seen[seen.index("--sandbox") + 1] == "danger-full-access"


def test_codex_diagnostics_redact_signed_urls():
    from astrid.core.generation.backends.codex import _diagnostic_tail
    assert _diagnostic_tail("failed https://example.test/image?sig=secret") == "failed https://example.test/image?<redacted>"


def test_codex_collects_current_exec_png_names(tmp_path):
    session = tmp_path / SESSION_ID
    session.mkdir()
    output = session / "exec-e483a908-d480-48e1-b94b-8e0ebb2b7c4b.png"
    output.write_bytes(PNG_BYTES)
    (session / "reference.png").write_bytes(PNG_BYTES)
    backend = CodexBackend(generated_images_dir=tmp_path)
    assert backend._collect_new_images(SESSION_ID, 0) == [output]

@pytest.mark.parametrize("unavailable_case", ["missing_cli", "missing_auth_file"])
def test_generate_image_explicit_codex_unavailable_fails_closed(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    unavailable_case: str,
) -> None:
    from astrid.packs.generation.actions.generate_image import run as run_mod
    from astrid.core.contracts.errors import AstridError
    from astrid.core.generation.backends.codex import codex_unavailable_reason

    class FakeRegistry:
        def create(self, execution: str, *, env_file: Path | None) -> None:
            pytest.fail(f"must not create {execution!r} adapter after Codex preflight failure")

    monkeypatch.setattr(
        run_mod,
        "load_default_generation_backend_registry",
        lambda: FakeRegistry(),
    )
    if unavailable_case == "missing_cli":
        availability_check = lambda: codex_unavailable_reason(
            codex_bin="astrid-test-codex-binary-that-does-not-exist",
            auth_file=tmp_path / "unused-auth.json",
        )
        expected_reason = "binary not found on PATH"
    else:
        import sys

        availability_check = lambda: codex_unavailable_reason(
            codex_bin=sys.executable,
            auth_file=tmp_path / "missing-auth.json",
        )
        expected_reason = "auth file missing"
    monkeypatch.setattr(run_mod, "codex_unavailable_reason", availability_check)

    out = tmp_path / "out"
    with pytest.raises(AstridError) as exc_info:
        run_mod.generate_core(
            [
                "--model", "flux-dev",
                "--mode", "t2i",
                "--execution", "codex",
                "--prompt", "fail closed test",
                "--out", str(out),
                "--seed", "9",
            ]
        )

    error = exc_info.value
    assert error.code == "CODEX_BACKEND_UNAVAILABLE"
    assert expected_reason in error.message
    assert "install or enable Codex" in error.recovery_command
    assert "new request explicitly targeted to the cloud backend" in error.recovery_command
    assert not out.exists()


@pytest.mark.parametrize(
    ("model", "execution"),
    [("z-image", "local"), ("flux-dev", "cloud")],
)
def test_generate_image_non_codex_execution_is_unchanged(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    model: str,
    execution: str,
) -> None:
    from astrid.packs.generation.actions.generate_image import run as run_mod

    seen: list[str] = []

    class FakeAdapter:
        def generate(self, *, entry, mode: str, params: dict[str, object], out_dir: Path):
            image_path = out_dir / "result.png"
            image_path.write_bytes(PNG_BYTES)
            return GenerationResult(
                image_paths=[image_path],
                seed_used=int(params["seed"]),
                model_actual=f"test/{execution}",
                applied_features=["prompt", "seed"],
                request_id="test-req",
            )

    class FakeRegistry:
        def create(self, selected: str, *, env_file: Path | None) -> FakeAdapter:
            seen.append(selected)
            return FakeAdapter()

    monkeypatch.setattr(run_mod, "load_default_generation_backend_registry", FakeRegistry)
    monkeypatch.setattr(
        run_mod,
        "codex_unavailable_reason",
        lambda: pytest.fail("Codex availability check must not affect a non-Codex request"),
    )
    monkeypatch.setattr(run_mod, "embed_png_text", lambda path, fields: None)

    args = [
        "--model", model,
        "--mode", "t2i",
        "--execution", execution,
        "--prompt", "route test",
        "--out", str(tmp_path / "out"),
    ]
    result = run_mod.generate_core(args)

    assert seen == [execution]
    manifest = json.loads((tmp_path / "out" / "manifest.json").read_text(encoding="utf-8"))
    assert manifest["execution"] == execution
    assert result.model_actual == f"test/{execution}"


def test_managed_attempt_home_is_bound_in_process_not_in_os_environ(tmp_path, monkeypatch):
    # The pack host's command custody binds the launch environment; a key added to
    # os.environ after launch failed the attempt's Git source checks.
    import os
    from astrid.core.generation.backends.codex import managed_attempt_home

    seen = {}
    def runner(cmd, **kwargs):
        seen.update(cmd=cmd, env=kwargs.get("env") or {})
        return subprocess.CompletedProcess(cmd, 0, stdout=f"session id: {SESSION_ID}")
    monkeypatch.delenv("ASTRID_CODEX_ATTEMPT_HOME", raising=False)
    monkeypatch.setenv("ASTRID_BROKER_PROXY", "http://127.0.0.1:12345")
    monkeypatch.setenv("ASTRID_NETWORK_POLICY", json.dumps({
        "proxy": "http://127.0.0.1:12345", "broker": {"host_managed": True, "enforced": True}
    }))
    before = dict(os.environ)
    with managed_attempt_home(tmp_path):
        CodexBackend(runner=runner)._run_codex_once({"prompt": "test"})
        assert dict(os.environ) == before
    assert seen["cmd"][seen["cmd"].index("--sandbox") + 1] == "danger-full-access"
    assert seen["env"].get("CODEX_HOME") == str(tmp_path)


def test_codex_runs_without_the_login_shell_snapshot(tmp_path):
    # Its login shell exits before its children, which the host's custody census refuses.
    seen = []
    def runner(cmd, **kwargs):
        seen.extend(cmd)
        return subprocess.CompletedProcess(cmd, 0, stdout=f"session id: {SESSION_ID}")
    CodexBackend(runner=runner)._run_codex_once({"prompt": "test"})
    pairs = list(zip(seen, seen[1:]))
    assert ("--disable", "shell_snapshot") in pairs
    assert ("--enable", "image_generation") in pairs


def test_codex_skips_bundled_skills_so_imagegen_skill_cannot_intercept(tmp_path):
    # Codex's bundled imagegen skill makes the model read SKILL.md first instead of
    # calling the built-in image_generation tool directly.
    seen = []
    def runner(cmd, **kwargs):
        seen.extend(cmd)
        return subprocess.CompletedProcess(cmd, 0, stdout=f"session id: {SESSION_ID}")
    CodexBackend(runner=runner)._run_codex_once({"prompt": "test"})
    pairs = list(zip(seen, seen[1:]))
    assert ("-c", "skills.bundled.enabled=false") in pairs


def test_managed_attempt_home_restores_nested_override_after_exception(tmp_path, monkeypatch):
    import os
    import pytest
    from astrid.core.generation.backends.codex import managed_attempt_home, _managed_home

    monkeypatch.setenv("ASTRID_CODEX_ATTEMPT_HOME", str(tmp_path / "standalone"))
    before = dict(os.environ)
    assert _managed_home() == str(tmp_path / "standalone")
    with managed_attempt_home(tmp_path / "outer"):
        with pytest.raises(RuntimeError, match="failed managed operation"):
            with managed_attempt_home(tmp_path / "inner"):
                assert _managed_home() == str(tmp_path / "inner")
                raise RuntimeError("failed managed operation")
        assert _managed_home() == str(tmp_path / "outer")
        assert dict(os.environ) == before
    assert _managed_home() == str(tmp_path / "standalone")
    assert dict(os.environ) == before


# Parent coverage retained during the Release-1 + Timeline merge.
def test_generate_image_codex_unavailable_does_not_fall_back_to_cloud(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """An explicit Codex request fails closed even when a working cloud backend is there to fall back to."""
    from astrid.core.contracts.errors import AstridError
    from astrid.packs.generation.actions.generate_image import run as run_mod

    created: list[str] = []

    class FakeAdapter:
        def generate(self, *, entry, mode: str, params: dict[str, object], out_dir: Path):
            image_path = out_dir / "cloud_result.png"
            image_path.write_bytes(PNG_BYTES)
            return GenerationResult(
                image_paths=[image_path],
                seed_used=int(params["seed"]),
                model_actual="fal-ai/flux/dev",
                applied_features=["prompt", "seed"],
                request_id="fal-req",
            )

    class FakeRegistry:
        def create(self, execution: str, *, env_file: Path | None) -> FakeAdapter:
            created.append(execution)
            return FakeAdapter()

    monkeypatch.setattr(
        run_mod,
        "load_default_generation_backend_registry",
        lambda: FakeRegistry(),
    )
    monkeypatch.setattr(
        run_mod,
        "codex_unavailable_reason",
        lambda: "`codex` binary not found on PATH",
    )
    monkeypatch.setattr(run_mod, "embed_png_text", lambda path, fields: None)

    out = tmp_path / "out"
    with pytest.raises(AstridError) as exc_info:
        run_mod.generate_core(
            [
                "--model",
                "flux-dev",
                "--mode",
                "t2i",
                "--execution",
                "codex",
                "--prompt",
                "fallback test",
                "--out",
                str(out),
                "--seed",
                "9",
            ]
        )

    error = exc_info.value
    assert error.code == "CODEX_BACKEND_UNAVAILABLE"
    assert "Codex backend requested but unavailable" in error.message
    assert "not found on PATH" in error.message
    assert created == []  # the cloud backend is never used in Codex's place
    assert not out.exists()


def test_codex_explicit_model_and_binary_override(tmp_path, monkeypatch):
    from astrid.core.generation.backends.codex import codex_unavailable_reason

    binary = tmp_path / "codex"
    binary.write_text("#!/bin/sh\n")
    binary.chmod(0o755)
    auth = tmp_path / "auth"
    auth.write_text("stub")
    monkeypatch.setenv("ASTRID_CODEX_BIN", str(binary))
    assert codex_unavailable_reason(auth_file=auth) is None
    generated = tmp_path / "generated"
    session = generated / SESSION_ID
    session.mkdir(parents=True)
    seen = []
    def runner(cmd, **kwargs):
        seen.extend(cmd)
        (session / "ig_test.png").write_bytes(PNG_BYTES)
        return subprocess.CompletedProcess(cmd, 0, stdout=f"model: reported\nsession id: {SESSION_ID}\n")
    entry, _ = _image_entry()
    result = CodexBackend(runner=runner, generated_images_dir=generated).generate(
        entry, "t2i", {"prompt": "test", "model": "requested", "reasoning": "xhigh"}, tmp_path / "out")
    assert seen[0] == str(binary)
    assert seen[seen.index("-m") + 1] == "requested"
    assert "model_reasoning_effort=xhigh" in seen
    assert result.model_actual == "requested"
    monkeypatch.setenv("ASTRID_CODEX_BIN", "relative/codex")
    assert "absolute path" in codex_unavailable_reason(auth_file=auth)
    with pytest.raises(ValueError, match="absolute path"):
        CodexBackend(runner=runner)._run_codex_once({"prompt": "test"})


def test_codex_receipt_records_model_and_reasoning(tmp_path, monkeypatch):
    from astrid.packs.generation.actions.generate_image import run as run_mod
    generated = tmp_path / "generated"
    session = generated / SESSION_ID
    session.mkdir(parents=True)
    def runner(cmd, **kwargs):
        from PIL import Image
        Image.new("RGB", (13, 9)).save(session / "ig_test.png")
        return subprocess.CompletedProcess(cmd, 0, stdout=f"session id: {SESSION_ID}\n")
    class Registry:
        def create(self, selected, *, env_file):
            return CodexBackend(runner=runner, generated_images_dir=generated)
    monkeypatch.setattr(run_mod, "load_default_generation_backend_registry", Registry)
    monkeypatch.setattr(run_mod, "codex_unavailable_reason", lambda: None)
    monkeypatch.setattr(run_mod, "embed_png_text", lambda *a, **kw: None)
    result = run_mod.generate_core(["--model", "flux-dev", "--mode", "t2i", "--execution", "codex",
        "--prompt", "test", "--size", "8x5", "--codex-model", "selected", "--reasoning", "medium", "--out", str(tmp_path / "out")])
    manifest = json.loads((tmp_path / "out" / "manifest.json").read_text())
    assert result.model_actual == manifest["model_actual"] == "selected"
    assert manifest["request"]["reasoning"] == "medium"
    assert manifest["request"]["codex_model"] == "selected"
    output = manifest["outputs"][0]
    assert {key: output[key] for key in ("source_size", "requested_size", "delivered_size", "conform")} == {
        "source_size": [13, 9], "requested_size": [8, 5], "delivered_size": [8, 5], "conform": "center_crop+resize"}
    import hashlib
    assert output["content_hash"] == "sha256:" + hashlib.sha256((tmp_path / "out" / output["path"]).read_bytes()).hexdigest()


def test_codex_banner_on_stderr_only_is_parsed(tmp_path):
    def runner(cmd, **kwargs):
        return subprocess.CompletedProcess(
            cmd, 0, stdout="", stderr=f"model: gpt-test\nsession id: {SESSION_ID}\n"
        )
    session_id, _stdout, stderr = CodexBackend(runner=runner)._run_codex_once({"prompt": "test"})
    assert session_id == SESSION_ID
    assert "model: gpt-test" in stderr


def _codex_stub_registry(seen):
    class FakeAdapter:
        def generate(self, *, entry, mode, params, out_dir):
            image_path = out_dir / "result.png"
            image_path.write_bytes(PNG_BYTES)
            seen.append({"entry_id": entry.id, "mode": mode, "params": dict(params)})
            return GenerationResult(
                image_paths=[image_path],
                seed_used=int(params["seed"]),
                model_actual="reported-codex-model",
                applied_features=["prompt"],
                request_id="stub-req",
            )

    class FakeRegistry:
        def create(self, execution, *, env_file=None):
            assert execution == "codex"
            return FakeAdapter()

    return FakeRegistry


def test_codex_without_catalog_model_runs_and_receipts_have_no_fake_model(tmp_path, monkeypatch):
    from astrid.packs.generation.actions.generate_image import run as run_mod

    seen = []
    embedded = []
    monkeypatch.setattr(run_mod, "load_default_generation_backend_registry", _codex_stub_registry(seen))
    monkeypatch.setattr(run_mod, "codex_unavailable_reason", lambda: None)
    monkeypatch.setattr(run_mod, "embed_png_text", lambda path, fields: embedded.append(dict(fields)))

    result = run_mod.generate_core([
        "--mode", "t2i", "--execution", "codex", "--prompt", "a boat",
        "--out", str(tmp_path / "out"),
    ])

    assert seen[0]["entry_id"] == ""
    assert "model" not in seen[0]["params"]
    manifest_text = (tmp_path / "out" / "manifest.json").read_text(encoding="utf-8")
    manifest = json.loads(manifest_text)
    assert "model" not in manifest
    assert "model" not in manifest["inputs"]
    assert manifest["model_actual"] == "reported-codex-model"
    assert result.model_actual == "reported-codex-model"
    assert manifest["warnings"] == []
    assert embedded[0]["model_actual"] == "reported-codex-model"
    assert "model" not in embedded[0]


def test_codex_ignored_catalog_model_warns_and_stays_out_of_receipts(tmp_path, monkeypatch, caplog):
    from astrid.packs.generation.actions.generate_image import run as run_mod

    seen = []
    embedded = []
    monkeypatch.setattr(run_mod, "load_default_generation_backend_registry", _codex_stub_registry(seen))
    monkeypatch.setattr(run_mod, "codex_unavailable_reason", lambda: None)
    monkeypatch.setattr(run_mod, "embed_png_text", lambda path, fields: embedded.append(dict(fields)))

    with caplog.at_level("WARNING"):
        run_mod.generate_core([
            "--model", "flux-dev", "--mode", "t2i", "--execution", "codex",
            "--prompt", "a boat", "--codex-model", "selected",
            "--out", str(tmp_path / "out"),
        ])

    assert "ignoring catalog model 'flux-dev' for Codex execution" in caplog.text
    assert seen[0]["entry_id"] == ""
    assert seen[0]["params"]["model"] == "selected"
    manifest_text = (tmp_path / "out" / "manifest.json").read_text(encoding="utf-8")
    manifest = json.loads(manifest_text)
    assert "flux-dev" not in manifest_text
    assert "model" not in manifest
    assert "model" not in manifest["inputs"]
    assert manifest["inputs"]["codex_model"] == "selected"
    assert manifest["request"]["codex_model"] == "selected"
    assert manifest["model_actual"] == "reported-codex-model"
    assert manifest["warnings"] == [{
        "feature": "model",
        "reason": (
            "ignored for Codex execution: a catalog model is not a "
            "Codex model; use codex_model instead"
        ),
    }]
    assert "model" not in embedded[0]


def test_non_codex_without_model_still_requires_model(tmp_path, monkeypatch):
    from astrid.core.contracts.errors import AstridError
    from astrid.packs.generation.actions.generate_image import run as run_mod

    monkeypatch.setattr(run_mod, "load_default_generation_backend_registry", lambda: object())
    with pytest.raises(AstridError, match="--model is required"):
        run_mod.generate_core([
            "--mode", "t2i", "--execution", "cloud", "--prompt", "a boat",
            "--out", str(tmp_path / "out"),
        ])
