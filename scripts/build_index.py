"""Build the canonical schema 1 index from the working manifests."""

import argparse
from pathlib import Path
import sys
from tempfile import NamedTemporaryFile

from schema import index_bytes
from validate import ROOT, catalog


def build(root):
    raw = index_bytes(catalog(root).values())
    out = root / "dist/index.json"
    out.parent.mkdir(exist_ok=True)
    with NamedTemporaryFile(dir=out.parent, delete=False) as f:
        tmp = Path(f.name)
    try:
        tmp.write_bytes(raw)
        tmp.replace(out)
    finally:
        tmp.unlink(missing_ok=True)
    return out


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--root", type=Path, default=ROOT)
    try:
        out = build(parser.parse_args().root)
        print(f"{out}: {out.stat().st_size} bytes")
    except (ValueError, OSError) as exc:
        sys.exit(f"ERROR: {exc}")
