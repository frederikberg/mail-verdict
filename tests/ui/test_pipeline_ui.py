"""
The Processing page's queue tiles: a suspended circuit is shown, and
"Retry now" (in the tile's menu) closes it immediately through the existing
reset endpoint rather than making a person wait out its own probe interval.
"""

from __future__ import annotations

import asyncio
from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta

from playwright.sync_api import Page, expect

from mail_verdict.queue.circuit import CircuitBreaker
from tests.setup.stack import Stack


def _suspend_pipeline_circuit(stack: Stack) -> None:
    """Suspends the breaker `PipelineRunner._circuit_name()` actually
    resolves to for a fresh install (`ai.provider` defaults to "openai",
    category "ai")."""
    async def suspend() -> None:
        async with stack.database() as db:
            await CircuitBreaker(db, "openai:ai").record_unavailable(
                reason="openai rejected the API key", probe_interval=timedelta(minutes=5),
            )

    # pytest-playwright's sync API keeps a loop running on this thread.
    with ThreadPoolExecutor(1) as pool:
        pool.submit(asyncio.run, suspend()).result()


class TestQueueCardCircuitControl:
    def test_retry_now_closes_a_suspended_circuit(
        self, page: Page, app_server: str, stack: Stack,
    ) -> None:
        _suspend_pipeline_circuit(stack)

        page.goto(f"{app_server}/pipeline")
        pipeline_card = page.get_by_test_id("queue-tile").filter(has_text="pipeline")
        expect(pipeline_card.get_by_text("Circuit suspended", exact=False)).to_be_visible(
            timeout=15_000,
        )
        expect(
            pipeline_card.get_by_text("openai rejected the API key", exact=False)
        ).to_be_visible()

        pipeline_card.get_by_role("button", name="Controls for the pipeline queue").click()
        page.get_by_role("menuitem", name="Retry now").click()

        expect(pipeline_card.get_by_text("Circuit suspended", exact=False)).not_to_be_visible(
            timeout=15_000,
        )
        pipeline_card.get_by_role("button", name="Controls for the pipeline queue").click()
        expect(page.get_by_role("menuitem", name="Retry now")).not_to_be_visible()
