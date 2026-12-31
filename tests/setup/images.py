"""
Single source of truth for every container image tag used by the test
suite. Kept separate from application code so Renovate can track these
independently of the compose files' own image pins.
"""

from __future__ import annotations

# renovate: datasource=docker depName=postgres versioning=docker
POSTGRES_IMAGE = "postgres:18"

# PostIMAP, and the tag of its repository the contract copies are compared with
# (tests/setup/postimap_contract.py): the same version, moved together.
# renovate: datasource=docker depName=ghcr.io/frederikberg/postimap versioning=docker
POSTIMAP_IMAGE = "ghcr.io/frederikberg/postimap:2.0.0"
POSTIMAP_REF = "v2.0.0"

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
