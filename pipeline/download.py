"""Extract: download the source files and prove they are the exact files expected.

Every file is pinned to one commit of a public mirror of the Olist dataset, and its
SHA-256 checksum is recorded in sources.json. A file that does not match is deleted
and the pipeline stops: the warehouse is never built from data that changed silently.
"""
from __future__ import annotations

import hashlib
import json
import os
import shutil
import sys
from pathlib import Path

import requests

ROOT = Path(__file__).resolve().parents[1]
RAW = ROOT / "data" / "raw"
SOURCES = json.loads((ROOT / "pipeline" / "sources.json").read_text())


def sha256(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def fetch(name: str, spec: dict, local_dir: Path | None = None) -> Path:
    target = RAW / name
    if target.exists() and sha256(target) == spec["sha256"]:
        print(f"  {name}: already present, checksum ok")
        return target
    if local_dir and (local_dir / name).exists():
        shutil.copyfile(local_dir / name, target)
    else:
        with requests.get(spec["url"], stream=True, timeout=120) as r:
            r.raise_for_status()
            with target.open("wb") as f:
                for chunk in r.iter_content(1 << 20):
                    f.write(chunk)
    actual = sha256(target)
    if actual != spec["sha256"]:
        target.unlink()
        raise ValueError(f"{name}: checksum mismatch (expected {spec['sha256'][:12]}…, got {actual[:12]}…)")
    print(f"  {name}: {spec['bytes'] / 1e6:.1f} MB, checksum ok")
    return target


def main() -> None:
    RAW.mkdir(parents=True, exist_ok=True)
    local = Path(os.environ["OLIST_LOCAL_DIR"]) if os.environ.get("OLIST_LOCAL_DIR") else None
    for name, spec in SOURCES["files"].items():
        fetch(name, spec, local)


if __name__ == "__main__":
    try:
        main()
    except Exception as exc:  # noqa: BLE001
        print(f"Download failed: {exc}")
        sys.exit(1)
