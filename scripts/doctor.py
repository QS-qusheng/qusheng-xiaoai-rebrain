"""Preflight doctor for open-xiaoai-luna.

Usage:
    python scripts/doctor.py       # full check before starting the live server
    python scripts/doctor.py --ci  # CI mode: skip optional large model binaries & live .env checks
"""
import argparse
import importlib
import os
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

REQUIRED_MODELS = (
    "encoder.onnx",
    "decoder.onnx",
    "joiner.onnx",
    "tokens.txt",
    "bpe.model",
    "silero_vad.onnx",
    "keywords.txt",
)

REQUIRED_PACKAGES = (
    "numpy",
    "websockets",
    "sherpa_onnx",
    "onnxruntime",
    "opuslib_next",
    "requests",
)

CORE_MODULES = (
    "config",
    "open_xiaoai_server",
    "xiaozhi.bridges.oh2p_led",
    "xiaozhi.bridges.open_xiaoai_bridge",
    "xiaozhi.services.audio.aec_subband",
    "xiaozhi.services.speaker",
    "xiaozhi.xiaoai",
)


def main() -> int:
    parser = argparse.ArgumentParser(description="Preflight environment checker for open-xiaoai-luna")
    parser.add_argument("--ci", action="store_true", help="Skip local model binary and .env token checks")
    args = parser.parse_args()

    errors: list[str] = []
    warnings: list[str] = []

    print(f"[1/5] Python version: {sys.version.split()[0]}")
    if sys.version_info < (3, 10):
        errors.append("Python >= 3.10 is required.")

    print("[2/5] Checking Python dependencies...")
    missing_pkgs = []
    for pkg in REQUIRED_PACKAGES:
        try:
            importlib.import_module(pkg)
        except Exception as exc:
            missing_pkgs.append(f"{pkg} ({exc.__class__.__name__})")
    if missing_pkgs:
        warnings.append(f"Missing packages: {', '.join(missing_pkgs)} -> run: pip install -r requirements.txt")
        if not args.ci:
            errors.append("Install missing dependencies before starting the server.")

    print("[3/5] Checking core module imports...")
    for mod in CORE_MODULES:
        try:
            importlib.import_module(mod)
        except Exception as exc:
            errors.append(f"Failed to import {mod}: {exc}")

    print("[4/5] Checking VAD/KWS model files in xiaozhi/models/...")
    models_dir = ROOT / "xiaozhi" / "models"
    missing_models = [name for name in REQUIRED_MODELS if not (models_dir / name).is_file()]
    if missing_models:
        msg = (
            f"Missing model files: {', '.join(missing_models)} -> "
            "download from https://github.com/idootop/open-xiaoai/releases/tag/vad-kws-models "
            "and extract into xiaozhi/models/"
        )
        if args.ci:
            warnings.append(msg)
        else:
            errors.append(msg)

    print("[5/5] Checking WebSocket auth configuration...")
    token = os.environ.get("LUNA_WS_TOKEN", "").strip()
    allow_no_auth = os.environ.get("LUNA_ALLOW_NO_AUTH", "").strip() == "1"
    if token == "change-me-to-a-strong-random-token":
        msg = "LUNA_WS_TOKEN is still the placeholder value from .env.example."
        if args.ci:
            warnings.append(msg)
        else:
            errors.append(msg)
    elif not token and not allow_no_auth:
        msg = "Neither LUNA_WS_TOKEN nor LUNA_ALLOW_NO_AUTH=1 is set; server will reject speaker connections (HTTP 403)."
        if args.ci:
            warnings.append(msg)
        else:
            errors.append(msg)

    for w in warnings:
        print(f"  WARN: {w}")
    for e in errors:
        print(f"  FAIL: {e}")

    if errors:
        print(f"Doctor finished with {len(errors)} error(s).")
        return 1
    print("Doctor passed: environment looks good!")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
