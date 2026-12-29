"""
Single source of truth for every container image tag used by the test
suite. Kept separate from application code so Renovate can track these
independently of the compose files' own image pins.
"""

from __future__ import annotations

# renovate: datasource=docker depName=pgvector/pgvector versioning=docker
POSTGRES_IMAGE = "pgvector/pgvector:pg18"

# PostIMAP. No published image carries contract version 2, so the tests build one from
# POSTIMAP_REF of its repository (tests/setup/built_images.py). With a release, POSTIMAP_IMAGE
# names it, `ghcr.io/frederikberg/postimap:<version>`, below the line
#   renovate: datasource=docker depName=ghcr.io/frederikberg/postimap versioning=docker
# and POSTIMAP_REF is its tag, `v<version>`: the contract copies are compared with that.
POSTIMAP_IMAGE = ""
POSTIMAP_REF = "v2"

# renovate: datasource=docker depName=dovecot/dovecot versioning=docker
DOVECOT_IMAGE = "dovecot/dovecot:2.4.5"

# renovate: datasource=docker depName=axllent/mailpit versioning=docker
MAILPIT_IMAGE = "axllent/mailpit:v1.28.3"

# renovate: datasource=docker depName=tomsquest/docker-radicale versioning=docker
RADICALE_IMAGE = "tomsquest/docker-radicale:3.7.6.0"

# CloudNativePG, the operator the chart's example database needs: the release whose manifest the
# Kubernetes install test applies.
# renovate: datasource=github-releases depName=cloudnative-pg/cloudnative-pg
CNPG_RELEASE = "v1.31.0"
