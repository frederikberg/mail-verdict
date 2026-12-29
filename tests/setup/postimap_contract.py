"""
The copies of PostIMAP's contract this repository keeps, and where each comes
from: which columns are sealed, the values both services must reproduce, and
the schema its migration installs.

`scripts/update_postimap_contract.py` writes them; tests/pg/test_postimap_contract_pg.py
fails when they differ from the PostIMAP the tests run.
"""

from __future__ import annotations

import re
from pathlib import Path

from testcontainers.core.network import Network

import docker
from tests.setup.built_images import postimap_image, postimap_source
from tests.setup.containers import (
    POSTGRES_DB,
    POSTGRES_USER,
    build_postgres_container,
    postimap_database_environment,
)

_ROOT = Path(__file__).parents[2]
# Path here: path in PostIMAP's repository.
_FILES = {
    "src/mail_verdict/postimap/classification.json": "docs/classification.json",
    "tests/fixtures/seal_vectors.json": "tests/fixtures/seal-vectors.json",
}
_SCHEMA = "tests/setup/postimap_schema.sql"
_SCHEMA_HEAD = """\
-- PostIMAP's schema, contract version 2, as its migration installs it, without the
-- migration's own bookkeeping tables. Written by scripts/update_postimap_contract.py;
-- tests/setup/postimap_schema.py installs it.
SET check_function_bodies = false;
"""


def wanted_copies() -> dict[Path, str]:
    """What each copy has to hold, by its path."""
    with postimap_source() as source:
        copies = {_ROOT / here: (source / there).read_text() for here, there in _FILES.items()}
    copies[_ROOT / _SCHEMA] = _schema()
    return copies


def _schema() -> str:
    """The schema of an empty database after PostIMAP's migration."""
    with Network() as network, build_postgres_container(network) as postgres:
        docker.from_env().containers.run(
            postimap_image(), "node dist/db/migrate.js", network=network.name,
            environment=postimap_database_environment(), remove=True,
        )
        done = postgres.exec([
            "pg_dump", "-U", POSTGRES_USER, "-d", POSTGRES_DB, "--schema-only", "--no-owner",
            "--exclude-table=kysely_*",
        ])
    dump = done.output.decode()
    if done.exit_code != 0:
        raise RuntimeError(f"pg_dump failed: {dump}")
    kept = [
        line for line in dump.splitlines()
        if not re.match(r"--|SET |SELECT pg_catalog\.set_config|\\(un)?restrict ", line)
    ]
    statements = re.sub(r"\n{3,}", "\n\n", "\n".join(kept)).strip()
    return f"{_SCHEMA_HEAD}\n{statements}\n"
