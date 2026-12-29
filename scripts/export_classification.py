#!/usr/bin/env python3
"""
Export docs/classification.json: every column of every table this server
owns, with whether the database can read it.

The list is built from the models (`seal/classify.py`): a sealed column says
which key and domain it is sealed with, a readable one carries the reason a
person can be shown. A new column, or one that changes sides, is therefore a
reviewed diff of that file. PostIMAP's tables are classified in its own
repository; `src/mail_verdict/postimap/classification.json` is the copy this
server ships.

Usage:
    python scripts/export_classification.py           # rewrite the document
    python scripts/export_classification.py --check   # exit 1 with a diff if stale
"""

from __future__ import annotations

import argparse
import difflib
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
DEFAULT_PATH = ROOT / "docs" / "classification.json"
POSTIMAP_PATH = ROOT / "src" / "mail_verdict" / "postimap" / "classification.json"


def render() -> str:
    """The document, as text."""
    from mail_verdict.database.models import Base
    from mail_verdict.seal.classify import classification, owned_tables

    postimap = json.loads(POSTIMAP_PATH.read_text())
    document = classification(Base.metadata, owned_tables(Base, postimap))
    return json.dumps(document, indent=2, ensure_ascii=False) + "\n"


def main() -> int:
    """Write the document, or compare it with the models."""
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("--check", action="store_true", help="fail if the document is stale")
    parser.add_argument("--path", type=Path, default=DEFAULT_PATH)
    args = parser.parse_args()

    wanted = render()
    if not args.check:
        args.path.write_text(wanted)
        return 0
    current = args.path.read_text() if args.path.exists() else ""
    if current == wanted:
        return 0
    sys.stdout.writelines(
        difflib.unified_diff(
            current.splitlines(keepends=True), wanted.splitlines(keepends=True),
            "docs/classification.json", "models",
        )
    )
    print("\ndocs/classification.json is stale: python scripts/export_classification.py")
    return 1


if __name__ == "__main__":
    sys.exit(main())
