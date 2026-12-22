"""
What GET /api/me lists in `features`, which the phone apps read to decide
whether to show the areas a feature names.
"""

from __future__ import annotations

from mail_verdict.api.me import CALENDAR_CONTACTS, server_features
from mail_verdict.postimap.contract import PostimapVersionInfo


def test_calendar_and_contacts_are_listed_only_when_postimap_mirrors_them() -> None:
    mirrors = PostimapVersionInfo(contract_version=1, service_version="1.6.0")
    too_old = PostimapVersionInfo(contract_version=1, service_version="1.5.9")

    assert server_features(mirrors, complete=True) == [CALENDAR_CONTACTS]
    assert server_features(too_old, complete=True) == []
    assert server_features(None, complete=True) == []


def test_a_build_without_every_route_lists_nothing() -> None:
    mirrors = PostimapVersionInfo(contract_version=1, service_version="1.6.0")

    assert server_features(mirrors, complete=False) == []
