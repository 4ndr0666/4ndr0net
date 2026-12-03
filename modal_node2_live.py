#!/bin/python3

import os
from pathlib import Path
import modal

APP_NAME = "4ndr0net-node2-live"
CACHE_DIR = "/cache/hf"

# L40S (48 GB) or A100 (40/80 GB) for pythia-12b in bfloat16; omit A10G (24 GB)
_gpu_env = os.environ.get("MODAL_GPU", "L40S,A100")
GPU_SPEC = [g.strip() for g in _gpu_env.split(",") if g.strip()]
GPU_TYPE = GPU_SPEC if len(GPU_SPEC) == 1 else GPU_SPEC

app = modal.App(APP_NAME)
hf_cache_vol = modal.Volume.from_name("4ndr0net-hf-cache", create_if_missing=True)

gpu_image = (
    modal.Image.debian_slim(python_version="3.12")
    .pip_install(
        "torch>=2.4",
        "transformers>=4.45",
        "accelerate>=1.0",
        "numpy>=1.26",
        "scipy>=1.13",
    )
    .env({"HF_HOME": CACHE_DIR})
)

@app.function(
    gpu=GPU_TYPE,
    image=gpu_image,
    volumes={CACHE_DIR: hf_cache_vol},
    timeout=1800,
    startup_timeout=600,
)
def run_live_sweep(
    engine_files: dict[str, bytes],
    model_id: str = "EleutherAI/pythia-12b",
    num_replicas: int = 105,
) -> dict[str, bytes]:
    import subprocess
    import sys
    import torch

    print(f"CUDA: {torch.cuda.is_available()} | Device: {torch.cuda.get_device_name(0)}", flush=True)

    work_dir = Path("/tmp/4ndr0net_live")
    eng_dir = work_dir / "engine"
    out_dir = work_dir / "telemetry"
    eng_dir.mkdir(parents=True, exist_ok=True)
    out_dir.mkdir(parents=True, exist_ok=True)

    for name, data in engine_files.items():
        (eng_dir / name).write_bytes(data)

    cmd = [
        sys.executable,
        "-W", "error",
        "-B",
        str(eng_dir / "node2_pte_sweep_harness.py"),
        "--mode", "live",
        "--model-id", model_id,
        "--num-replicas", str(num_replicas),
        "--out-dir", str(out_dir),
    ]
    subprocess.run(cmd, check=True)
    hf_cache_vol.commit()

    return {p.name: p.read_bytes() for p in out_dir.iterdir() if p.is_file()}

@app.local_entrypoint()
def main(
    model_id: str = "EleutherAI/pythia-12b",
    num_replicas: int = 105,
    out_dir: str = "./telemetry",
) -> None:
    eng_dir = Path("engine")
    required = [
        "residual_stream_hooks.py",
        "node2_pte_sweep_harness.py",
        "test_node2_r8_harness.py",
    ]
    engine_files = {name: (eng_dir / name).read_bytes() for name in required}

    results = run_live_sweep.remote(
        engine_files=engine_files,
        model_id=model_id,
        num_replicas=num_replicas,
    )

    dest = Path(out_dir)
    dest.mkdir(parents=True, exist_ok=True)
    for name, data in results.items():
        target_name = "node2_live_MANIFEST.sha256" if name == "MANIFEST.sha256" else name
        (dest / target_name).write_bytes(data)
        print(f"Saved {dest / target_name} ({len(data):,} bytes)")
