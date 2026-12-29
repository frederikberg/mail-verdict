"""
The copies of PostIMAP's contract are those of the PostIMAP the tests run: a
column it seals, renames or stops granting reaches this repository as a diff.
"""

from __future__ import annotations

import pytest

from tests.setup.postimap_contract import wanted_copies


@pytest.mark.usefixtures("_container_runtime")
@pytest.mark.timeout(600)
def test_the_contract_copies_equal_postimap() -> None:
    copies = wanted_copies()
    stale = [
        path.name for path, wanted in copies.items()
        if not path.exists() or path.read_text() != wanted
    ]
    assert copies
    assert not stale, f"{stale} are stale: python scripts/update_postimap_contract.py"
