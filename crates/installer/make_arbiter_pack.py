"""Assemble an arbiter pack (prototype/docs/arbiter-native.md): the optional
model that re-decides close re-rankings, for `bopogram pack add-arbiter`.
Plain Python 3, no packages.

Usage:
    python make_arbiter_pack.py --version 2026.12 --engine ">=0.2" --model MODEL_DIR OUT_DIR

MODEL_DIR holds arbiter.bin, arbiter-tokenizer.json and LICENSE-arbiter (as
training/neural/export_arbiter.py writes them). Writes
OUT_DIR/bopogram-arbiter-VERSION.zip: those files, arbiter.json (the settings
tuned with this model: when to arbitrate and how much the arbiter counts) and
manifest.json (every file's size and SHA-256).
"""

from __future__ import annotations

import argparse
import datetime
import hashlib
import json
import sys
import zipfile
from pathlib import Path

# Tuned with Qwen3-0.6B in the engine's int8 format (prototype/docs/llm-arbiter.md);
# another model needs its own.
SETTINGS = {"short_context": 20, "short": {"margin": 1.5, "weight": 0.25}, "long": {"margin": 4.0, "weight": 1.0}}


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("out_dir", type=Path)
    ap.add_argument("--version", required=True)
    ap.add_argument("--engine", required=True)
    ap.add_argument("--model", type=Path, required=True)
    args = ap.parse_args()

    name = f"bopogram-arbiter-{args.version}"
    files = []

    def add(rel: str, data: bytes) -> None:
        files.append((rel, data, {"path": rel, "size": len(data), "sha256": hashlib.sha256(data).hexdigest()}))

    for rel in ("arbiter.bin", "arbiter-tokenizer.json", "LICENSE-arbiter"):
        src = args.model / rel
        if not src.is_file():
            sys.exit(f"missing: {src}")
        add(rel, src.read_bytes())
    add("arbiter.json", (json.dumps(SETTINGS, indent=1) + "\n").encode("utf-8"))
    manifest = {"format": 1, "name": "bopogram-arbiter", "version": args.version, "engine": args.engine,
                "created": datetime.date.today().isoformat(), "files": [f[2] for f in files]}
    args.out_dir.mkdir(parents=True, exist_ok=True)
    archive = args.out_dir / f"{name}.zip"
    with zipfile.ZipFile(archive, "w", zipfile.ZIP_DEFLATED, compresslevel=6) as z:
        z.writestr(f"{name}/manifest.json", json.dumps(manifest, ensure_ascii=False, indent=1) + "\n")
        for rel, data, _ in files:
            z.writestr(f"{name}/{rel}", data)
    print(f"{archive}: {sum(len(f[1]) for f in files) / 1e6:.0f} MB")


if __name__ == "__main__":
    main()
