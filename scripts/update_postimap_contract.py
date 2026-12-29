#!/usr/bin/env python3
"""
Refresh this repository's copies of PostIMAP's contract from the PostIMAP the
tests run: src/mail_verdict/postimap/classification.json,
tests/fixtures/seal_vectors.json and tests/setup/postimap_schema.sql.

Needs a container runtime: the schema is what PostIMAP's own migration makes of
an empty database. tests/setup/built_images.py says which PostIMAP that is.

Usage:
    python scripts/update_postimap_contract.py           # rewrite the copies
    python scripts/update_postimap_contract.py --check   # exit 1 with a diff if stale
"""

from __future__ import annotations

import argparse
import difflib
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))


def main() -> int:
    """Write the copies, or compare them."""
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("--check", action="store_true", help="fail if a copy is stale")
    args = parser.parse_args()

    from tests.setup.postimap_contract import wanted_copies
    from tests.setup.runtime import bootstrap_container_runtime

    bootstrap_container_runtime()
    stale = {
        path: wanted for path, wanted in wanted_copies().items()
        if not path.exists() or path.read_text() != wanted
    }
    for path, wanted in stale.items():
        name = str(path.relative_to(ROOT))
        if not args.check:
            path.write_text(wanted)
            print(f"wrote {name}")
            continue
        current = path.read_text() if path.exists() else ""
        sys.stdout.writelines(difflib.unified_diff(
            current.splitlines(keepends=True), wanted.splitlines(keepends=True), name, "PostIMAP",
        ))
    if stale and args.check:
        print("\nstale: python scripts/update_postimap_contract.py")
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
