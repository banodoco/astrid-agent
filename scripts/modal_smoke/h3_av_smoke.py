"""Release 18 standalone Modal smoke test: one small H3 audiovisual generation.

This is NOT the Plan 133 provider path. It runs core ComfyUI (pinned to the same
commit as the RunPod recipe) in a plain Modal image, with the H3 weights cached
in a Modal Volume, and generates one short, low-resolution text-to-AV clip.

Usage (credentials come from MODAL_TOKEN_ID / MODAL_TOKEN_SECRET):

    modal run scripts/modal_smoke/h3_av_smoke.py::download   # CPU only, fills the volume
    modal run scripts/modal_smoke/h3_av_smoke.py             # one GPU generation
    modal run scripts/modal_smoke/h3_av_smoke.py::batch --prompts-file prompts.txt

See scripts/modal_smoke/README.md for the full guide.

Differences from the RunPod recipe (packs/runpod/recipe.linux-cu130.json):
- torch 2.10.0 built for cu128, not cu130, so it does not depend on Modal's
  host driver being >= 580.
- No custom nodes: the graph uses only core ComfyUI H3 nodes
  (MiniMaxH3ReferenceToVideo with no references) and core CreateVideo/SaveVideo
  instead of VideoHelperSuite.
- Python deps come from ComfyUI's requirements.txt, not the packaged lock.
"""
from __future__ import annotations

import json
import os
import subprocess
import time
import urllib.request
from pathlib import Path

import modal

COMFY_REPO = "https://github.com/Comfy-Org/ComfyUI.git"
COMFY_COMMIT = "6bfaacc67c2103481e5f0c84d75257cd0581d86a"  # packs/runpod/pins.json
HF_REPO = "Comfy-Org/MiniMax-H3"
HF_REVISION = "e5eb578a89295337b8ff433a035929ce0279e0b6"  # packs/runpod/models.lock.json
MODELS = {  # repo path == destination under the models root -> bytes
    "diffusion_models/minimax_h3_ref2va_pruned_int8_convrot.safetensors": 20970379616,
    "text_encoders/qwen3vl_32b_minimax_h3_int8_convrot.safetensors": 27141342152,
    "vae/minimax_h3_video_vae_int8_convrot.safetensors": 2811065184,
    "vae/minimax_h3_audio_vae_fp32.safetensors": 605254808,
    "loras/minimax_h3_fl2v_turbo_8step_v1.0_comfyui_bf16.safetensors": 1956193000,
}
GPU = "L40S"
TIMEOUT_S = 30 * 60
MODEL_ROOT = "/models"

app = modal.App("astrid-r18-h3av-smoke")
weights = modal.Volume.from_name("astrid-r18-h3av-weights", create_if_missing=True)

download_image = modal.Image.debian_slim(python_version="3.12").pip_install(
    "huggingface_hub[hf_xet]==0.36.0", "hf_transfer==0.1.9")

comfy_image = (
    modal.Image.debian_slim(python_version="3.12")
    .apt_install("git", "ffmpeg")
    .pip_install("torch==2.10.0", "torchvision==0.25.0", "torchaudio==2.10.0",
                 index_url="https://download.pytorch.org/whl/cu128")
    .run_commands(
        f"git clone {COMFY_REPO} /comfy && cd /comfy && git checkout {COMFY_COMMIT}",
        "pip install -r /comfy/requirements.txt",
    )
)


@app.function(image=download_image, volumes={MODEL_ROOT: weights}, timeout=TIMEOUT_S,
              cpu=4, memory=8192)
def download() -> dict:
    from huggingface_hub import hf_hub_download
    os.environ["HF_HUB_ENABLE_HF_TRANSFER"] = "1"
    report, start = {}, time.time()
    for dest, size in MODELS.items():
        target = Path(MODEL_ROOT) / dest
        if target.exists() and target.stat().st_size == size:
            report[dest] = "cached"
            continue
        t0 = time.time()
        hf_hub_download(HF_REPO, dest, revision=HF_REVISION, local_dir=MODEL_ROOT)
        got = target.stat().st_size
        if got != size:
            raise RuntimeError(f"{dest}: size {got} != {size}")
        report[dest] = {"bytes": got, "seconds": round(time.time() - t0, 1)}
        weights.commit()
    report["total_seconds"] = round(time.time() - start, 1)
    report["total_bytes"] = sum(MODELS.values())
    return report


def _graph(prompt: str, width: int, height: int, length: int, steps: int, seed: int) -> dict:
    return {
        "1": {"class_type": "UNETLoader", "inputs": {
            "unet_name": "minimax_h3_ref2va_pruned_int8_convrot.safetensors", "weight_dtype": "default"}},
        "2": {"class_type": "CLIPLoader", "inputs": {
            "clip_name": "qwen3vl_32b_minimax_h3_int8_convrot.safetensors", "type": "minimax", "device": "default"}},
        "3": {"class_type": "VAELoader", "inputs": {"vae_name": "minimax_h3_video_vae_int8_convrot.safetensors"}},
        "4": {"class_type": "VAELoader", "inputs": {"vae_name": "minimax_h3_audio_vae_fp32.safetensors"}},
        "5": {"class_type": "ModelAttentionBackend", "inputs": {"model": ["1", 0], "attention": "comfy kitchen attention"}},
        "6": {"class_type": "LoraLoaderModelOnly", "inputs": {
            "model": ["5", 0], "lora_name": "minimax_h3_fl2v_turbo_8step_v1.0_comfyui_bf16.safetensors",
            "strength_model": 0.95}},
        "7": {"class_type": "MiniMaxH3SigmaShift", "inputs": {"model": ["6", 0], "shift_video": 12.0, "shift_audio": 3.0}},
        "8": {"class_type": "MiniMaxH3ReferenceToVideo", "inputs": {
            "clip": ["2", 0], "vae": ["3", 0], "audio_vae": ["4", 0], "prompt": prompt,
            "width": width, "height": height, "length": length, "ref_image_size": "match"}},
        "9": {"class_type": "RandomNoise", "inputs": {"noise_seed": seed}},
        "10": {"class_type": "BasicGuider", "inputs": {"model": ["7", 0], "conditioning": ["8", 0]}},
        "11": {"class_type": "KSamplerSelect", "inputs": {"sampler_name": "res_multistep"}},
        "12": {"class_type": "BasicScheduler", "inputs": {"model": ["7", 0], "scheduler": "simple",
                                                          "steps": steps, "denoise": 1.0}},
        "13": {"class_type": "SamplerCustomAdvanced", "inputs": {
            "noise": ["9", 0], "guider": ["10", 0], "sampler": ["11", 0], "sigmas": ["12", 0],
            "latent_image": ["8", 1]}},
        "14": {"class_type": "VAEDecode", "inputs": {"samples": ["13", 0], "vae": ["3", 0]}},
        "15": {"class_type": "VAEDecodeAudio", "inputs": {"samples": ["13", 0], "vae": ["4", 0]}},
        "16": {"class_type": "SaveImage", "inputs": {"images": ["14", 0], "filename_prefix": "h3_smoke/frame"}},
        "17": {"class_type": "SaveAudio", "inputs": {"audio": ["15", 0], "filename_prefix": "h3_smoke/audio"}},
    }


def _get(url: str) -> dict:
    with urllib.request.urlopen(url, timeout=30) as r:
        return json.loads(r.read())


@app.function(image=comfy_image, gpu=GPU, volumes={MODEL_ROOT: weights}, timeout=TIMEOUT_S,
              memory=65536, cpu=8)
def generate(prompt: str, width: int = 608, height: int = 352, length: int = 73,
             steps: int = 8, seed: int = 1234) -> dict:
    t = {"container_entered": time.time()}
    smi = subprocess.run(["nvidia-smi", "--query-gpu=name,memory.total,driver_version",
                          "--format=csv,noheader"], capture_output=True, text=True).stdout.strip()
    log = open("/tmp/comfy.log", "w")
    proc = subprocess.Popen(["python", "main.py", "--listen", "127.0.0.1", "--port", "8188",
                             "--use-ck-attention", "--disable-comfy-compiler",
                             "--models-directory", MODEL_ROOT],
                            cwd="/comfy", stdout=log, stderr=subprocess.STDOUT)
    try:
        while True:
            if proc.poll() is not None:
                raise RuntimeError("ComfyUI exited:\n" + Path("/tmp/comfy.log").read_text()[-4000:])
            try:
                _get("http://127.0.0.1:8188/system_stats")
                break
            except Exception:
                time.sleep(1)
        t["comfy_ready"] = time.time()
        body = json.dumps({"prompt": _graph(prompt, width, height, length, steps, seed)}).encode()
        req = urllib.request.Request("http://127.0.0.1:8188/prompt", data=body,
                                     headers={"Content-Type": "application/json"})
        try:
            pid = json.loads(urllib.request.urlopen(req, timeout=30).read())["prompt_id"]
        except urllib.error.HTTPError as e:
            raise RuntimeError(f"prompt refused: {e.read().decode()[:4000]}")
        t["prompt_queued"] = time.time()
        while True:
            hist = _get(f"http://127.0.0.1:8188/history/{pid}")
            if pid in hist and hist[pid].get("status", {}).get("completed") is not None \
                    and (hist[pid]["status"]["completed"] or hist[pid]["status"].get("status_str") == "error"):
                break
            if proc.poll() is not None:
                raise RuntimeError("ComfyUI died:\n" + Path("/tmp/comfy.log").read_text()[-4000:])
            time.sleep(2)
        t["prompt_done"] = time.time()
        entry = hist[pid]
        if not entry["status"]["completed"]:
            raise RuntimeError("generation failed: " + json.dumps(entry["status"])[:3000]
                               + "\n" + Path("/tmp/comfy.log").read_text()[-3000:])
        out_dir = Path("/comfy/output/h3_smoke")
        frames = sorted(out_dir.glob("frame_*.png"))
        audio = sorted(out_dir.glob("audio_*"))
        subprocess.run(["ffmpeg", "-y", "-loglevel", "error", "-framerate", "24",
                        "-pattern_type", "glob", "-i", str(out_dir / "frame_*.png"), "-i", str(audio[0]),
                        "-c:v", "libx264", "-pix_fmt", "yuv420p", "-crf", "19", "-c:a", "aac",
                        "/tmp/h3_smoke.mp4"], check=True)
        t["muxed"] = time.time()
        media = Path("/tmp/h3_smoke.mp4").read_bytes()
        return {"timings": t, "gpu": smi, "media": media, "frames": len(frames),
                "audio_file": audio[0].name,
                "log_tail": Path("/tmp/comfy.log").read_text()[-6000:]}
    finally:
        proc.terminate()


def _summary(t0: float, t1: float, result: dict, out: str) -> dict:
    tm = result["timings"]
    return {
        "gpu": result["gpu"],
        "call_wall_s": round(t1 - t0, 1),
        "call_to_container_s": round(tm["container_entered"] - t0, 1),
        "comfy_start_s": round(tm["comfy_ready"] - tm["container_entered"], 1),
        "generation_s": round(tm["prompt_done"] - tm["prompt_queued"], 1),
        "mux_s": round(tm["muxed"] - tm["prompt_done"], 1),
        "frames": result["frames"], "out": out, "bytes": Path(out).stat().st_size,
    }


@app.local_entrypoint()
def main(prompt: str = "A woman in a red raincoat stands on a rainy city street at night and says "
                       "\"It's finally working.\" Rain patters, distant traffic hums.",
         out: str = "h3_smoke.mp4", width: int = 608, height: int = 352, length: int = 73,
         steps: int = 8, seed: int = 1234):
    t0 = time.time()
    result = generate.remote(prompt, width=width, height=height, length=length, steps=steps, seed=seed)
    t1 = time.time()
    Path(out).write_bytes(result.pop("media"))
    print(json.dumps(_summary(t0, t1, result, out), indent=2))
    Path(out + ".log").write_text(result["log_tail"])


@app.local_entrypoint()
def batch(prompts_file: str, out_dir: str = "h3_batch", width: int = 608, height: int = 352,
          length: int = 73, steps: int = 8, seed: int = 1234):
    """One clip per non-empty line of PROMPTS_FILE, run in parallel GPU containers.

    Clip i uses seed + i. Results are written as OUT_DIR/clip_000.mp4 and so on.
    """
    prompts = [ln.strip() for ln in Path(prompts_file).read_text().splitlines() if ln.strip()]
    Path(out_dir).mkdir(parents=True, exist_ok=True)
    t0 = time.time()
    kwargs = [dict(width=width, height=height, length=length, steps=steps, seed=seed + i)
              for i in range(len(prompts))]
    calls = [generate.spawn(p, **kw) for p, kw in zip(prompts, kwargs)]
    for i, (p, call) in enumerate(zip(prompts, calls)):
        out = str(Path(out_dir) / f"clip_{i:03d}.mp4")
        try:
            result = call.get()
        except Exception as e:  # keep the other clips
            print(json.dumps({"clip": i, "prompt": p, "error": str(e)[:2000]}))
            continue
        t1 = time.time()
        Path(out).write_bytes(result.pop("media"))
        Path(out + ".log").write_text(result["log_tail"])
        print(json.dumps({"clip": i, "prompt": p, **_summary(t0, t1, result, out)}))
