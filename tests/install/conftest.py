"""A failed install test says what every service reports."""

from __future__ import annotations

from collections.abc import Callable, Generator

import pytest

# The running install's own report, set by its fixture.
REPORTS: list[Callable[[], str]] = []


@pytest.hookimpl(wrapper=True)
def pytest_runtest_makereport(
    item: pytest.Item, call: pytest.CallInfo[None],
) -> Generator[None, pytest.TestReport, pytest.TestReport]:
    """Add the services' last words to a failure."""
    report = yield
    if report.failed and REPORTS:
        report.sections.append(("services", REPORTS[-1]()))
    return report
