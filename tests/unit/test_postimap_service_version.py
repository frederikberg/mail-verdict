"""Which capabilities a PostIMAP service version stands for."""

import pytest

from mail_verdict.postimap.contract import PostimapVersionInfo, supports_dav


@pytest.mark.parametrize(
    ("service_version", "expected"),
    [
        ("2.0.0", True),
        ("2.0.0-rc.1", True),
        ("1.6.0", True),
        ("1.5.9", False),
        ("1.5.9-rc.1", False),
        ("unknown", False),
        ("", False),
    ],
)
def test_a_preview_has_what_its_release_has(service_version: str, expected: bool) -> None:
    info = PostimapVersionInfo(contract_version=2, service_version=service_version)
    assert supports_dav(info) is expected
