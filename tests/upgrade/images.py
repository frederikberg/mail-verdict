"""
The released images version 10 is run from. They stay as they are: version
10.9 with PostIMAP 1.13 is what the upgrade tool reads.
"""

from __future__ import annotations

SERVER_IMAGE = "ghcr.io/frederikberg/mail-verdict:10.9.2"
POSTIMAP_IMAGE = "ghcr.io/frederikberg/postimap:1.13.7"
# Version 10 searched inside PostgreSQL and needs its vector extension.
POSTGRES_IMAGE = "pgvector/pgvector:pg18"
