"""
RunContext: everything a stage gets that is not the message itself.

Built fresh per run by the runner (pipeline/runner.py) and never
constructed by a stage -- a stage that could reach the database directly
could not be dry-run or unit-tested without one, which is the whole point
of the effect-returning contract in pipeline/contracts.py.
"""

from __future__ import annotations

import logging
import time
import uuid
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import timedelta
from typing import TYPE_CHECKING, Any, Literal

from sqlalchemy import select

from mail_verdict.core.errors import ModelRefused, ProviderUnavailableError
from mail_verdict.core.folder_roles import role_folder
from mail_verdict.core.provider_address import provider_address
from mail_verdict.database.models import Folder, Verdict, VerdictSource
from mail_verdict.database.repository import VerdictRepository
from mail_verdict.orders.lookup import OrderLookup
from mail_verdict.pipeline.contracts import (
    NO_ANSWER,
    JsonValue,
    StageNotAgreed,
    StageOutcome,
    StageThrottled,
    StageUnavailable,
)
from mail_verdict.pipeline.neighbors import NeighborService
from mail_verdict.queue.circuit import CircuitBreaker
from mail_verdict.settings import agreements
from mail_verdict.usage.recorder import UsageRecorder, gateway_purpose

if TYPE_CHECKING:
    from mail_verdict.core.structured_llm import PromptImage
    from mail_verdict.database.connection import DatabaseConnection
    from mail_verdict.settings.credentials import ProviderCredentialRepository

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class VerdictView:
    """The verdict a run should treat as current for its message -- latest
    user_feedback if one exists, otherwise latest ai/rule verdict. Never a
    naive "latest by created_at" across sources: a user's correction must
    not be overwritten by a model call that was already in flight when
    they made it, however the two rows' timestamps happen to land."""

    is_spam: bool
    source: VerdictSource
    reasoning: str | None
    created_at: object

    @property
    def by_person(self) -> bool:
        """Whether it is a person's own ruling, which nothing overrides."""
        return self.source is VerdictSource.USER_FEEDBACK


@dataclass(frozen=True)
class MessageHistory:
    """Durable prior verdicts for this msg_key, independent of mail_id --
    what survives a UIDVALIDITY resync or retention purge deleting the
    row a verdict was originally recorded against."""

    has_ai_verdict: bool


class BoundLog:
    """A logger with run_id/stage_id merged into every call's `extra`."""

    def __init__(self, base: logging.Logger, **bound: object) -> None:
        self._base = base
        self._bound = bound

    def _extra(self, extra: dict[str, object] | None) -> dict[str, object]:
        return {**self._bound, **(extra or {})}

    def info(self, msg: str, *, extra: dict[str, object] | None = None) -> None:
        self._base.info(msg, extra=self._extra(extra))

    def warning(self, msg: str, *, extra: dict[str, object] | None = None) -> None:
        self._base.warning(msg, extra=self._extra(extra))

    def error(self, msg: str, *, extra: dict[str, object] | None = None) -> None:
        self._base.error(msg, extra=self._extra(extra))


class FolderResolver:
    """Resolves a Move effect's folder reference against one account's
    folders. Every lookup is scoped to `account_id` at construction --
    two accounts can never resolve into each other's folders."""

    def __init__(self, db: DatabaseConnection, account_id: uuid.UUID) -> None:
        self._db = db
        self._account_id = account_id

    async def resolve(
        self, *, folder_name: str | None = None, special_use: str | None = None,
        folder_id: uuid.UUID | None = None,
    ) -> uuid.UUID | None:
        """
        Resolve a folder reference to its current id.

        Returns:
            The folder id, or None if nothing matches -- the caller raises
            StageMisconfigured, since "which reference, on which account"
            is only known at the call site.
        """
        async with self._db.session() as session:
            if folder_id is not None:
                result = await session.execute(
                    select(Folder.id).where(
                        Folder.id == folder_id, Folder.account_id == self._account_id,
                        Folder.deleted_at.is_(None),
                    )
                )
                return result.scalar_one_or_none()
            if folder_name is not None:
                result = await session.execute(
                    select(Folder.id).where(
                        Folder.account_id == self._account_id, Folder.imap_name == folder_name,
                        Folder.deleted_at.is_(None),
                    )
                )
                return result.scalar_one_or_none()
            if special_use is not None:
                # The same folder the account's buttons file into.
                return await role_folder(session, self._account_id, special_use)
        return None


# How long a suspended breaker (no key, rejected key, spent credit) waits
# between the calls that test whether it has been fixed.
_SUSPENDED_PROBE_INTERVAL = timedelta(minutes=5)


class _NullCircuit:
    """A circuit breaker that never trips and never persists anything --
    used only when a ModelGateway is built with no database connection."""

    async def is_available(self) -> bool:
        return True

    async def status(self) -> Any:
        raise AssertionError("status() should never be called while is_available() is True")

    async def record_success(self) -> None:
        return None

    async def record_unavailable(self, *, reason: str, probe_interval: timedelta) -> None:
        return None

    async def try_probe(self, *, probe_interval: timedelta) -> bool:
        return False

    async def record_backoff(self, *, retry_after: timedelta, reason: str | None = None) -> None:
        return None


class ModelGateway:
    """
    Schema-validated model calls with retries, resolved per call rather
    than captured at construction.

    Every stage-level model call goes through here so the person's agreement
    to the provider, retry, provider resolution, the circuit breaker and usage
    recording are implemented once. A stage never imports structured_llm directly.
    """

    def __init__(
        self,
        db: DatabaseConnection | None,
        cred_repo: ProviderCredentialRepository,
        retry_config: Any,
        *,
        user_id: uuid.UUID | None,
    ) -> None:
        """
        Args:
            db: Database connection; None only for a call without any person's
                mail in it
            cred_repo: Provider API key repository
            retry_config: How often a call is tried again
            user_id: Whose mail the calls carry; required with a database
        """
        self._user_id = user_id
        self._db = db
        self._cred_repo = cred_repo
        self._retry_config = retry_config
        self._circuit: CircuitBreaker | _NullCircuit = _NullCircuit()

    async def structured_call(
        self,
        *,
        provider: str,
        category: str,
        model: str,
        effort: str | None,
        max_tokens: int,
        schema_name: str,
        system_prompt: str,
        user_prompt: str,
        schema: dict[str, JsonValue],
        validate: Any = None,
        base_url: str | None = None,
        timeout_seconds: float | None = None,
        images: Sequence[PromptImage] = (),
    ) -> tuple[dict[str, Any], float]:
        """
        Issue one strict-schema request.

        The circuit breaker is keyed by `(provider, category)`, not by
        provider name alone: `category` names the AI task the caller's
        model/effort/budget came from ("ai", "semantic", "assistant",
        "orders.decide", "orders.write", "orders.read"), so two tasks that happen to share
        one provider name -- both pointed at "custom", say -- each trip and
        clear their own breaker rather than one shared row. A
        misconfiguration specific to one task (a garbage model name in that
        task's own settings) therefore stalls only that task's queue. A
        genuinely broken *credential* still stalls every category that
        shares it, since each independently fails its own next call and
        opens its own breaker -- just not falsely, through a row none of
        them actually wrote to.

        Args:
            category: The AI task this call's model/effort/budget came
                from -- part of the circuit breaker's identity and, through
                usage/recorder.py's gateway_purpose, the purpose its usage
                is recorded under;
                never used to pick the provider or credential
            base_url: Required when provider is "custom" -- the compatible
                server's API base. Ignored otherwise.
            timeout_seconds: Overrides the shared client's own per-request
                timeout for this call alone. Left unset, the client's
                default holds (core/openai_provider.py,
                core/anthropic_provider.py) -- sized for classify and
                embeddings' tighter queue leases. A caller with a more
                generous lease of its own, and a workload that can
                legitimately take longer than that shared default, passes
                its own budget here rather than the default being widened
                for everyone.
            images: Sent with the user message, for a vision-capable model

        Returns:
            (parsed response, latency in milliseconds)

        Raises:
            StageNotAgreed: the person has not agreed to the provider
            StageUnavailable: no key configured, the provider rejected the
                credential outright, or it is out of credit or allowance
            StageThrottled: rate limited
            StageRefused: the model declined to answer
            StageTransient: any other failure, including retries exhausted
        """
        from mail_verdict.pipeline.contracts import StageMisconfigured

        if provider not in ("anthropic", "openai", "custom"):
            raise StageMisconfigured(f"Unknown ai.provider {provider!r}")

        if self._db is not None:
            assert self._user_id is not None
            address = provider_address(provider, base_url)
            if address not in await agreements.agreed_by(self._db, self._user_id):
                raise StageNotAgreed(f"the person has not agreed to {address}")

        # db is None only in a test building a ModelGateway with no database
        # (see tests/unit/test_llm_live.py) -- circuit tracking is a
        # production safety net, not something a call against a real
        # provider needs in order to prove the request/response shape.
        self._circuit = (
            CircuitBreaker(self._db, f"{provider}:{category}")
            if self._db is not None
            else _NullCircuit()
        )
        if not await self._circuit.is_available():
            status = await self._circuit.status()
            # A suspended breaker clears only on a successful call, so one
            # caller per probe interval is let through to make it -- without
            # that, a topped-up balance or a fixed key would never be noticed.
            if status.state.value != "suspended" or not await self._circuit.try_probe(
                probe_interval=_SUSPENDED_PROBE_INTERVAL,
            ):
                if status.state.value == "suspended":
                    raise StageUnavailable(f"{provider} circuit suspended: {status.reason}")
                raise StageThrottled(f"{provider} circuit open: {status.reason}")

        from mail_verdict.core.structured_llm import (
            call_anthropic_structured,
            call_chat_completions_structured,
            call_openai_structured,
            resolve_client,
        )

        started = time.monotonic()
        try:
            client = await resolve_client(provider, self._cred_repo, base_url=base_url)
        except ProviderUnavailableError as exc:
            await self._circuit.record_unavailable(
                reason=exc.code, probe_interval=_SUSPENDED_PROBE_INTERVAL,
            )
            raise StageUnavailable(str(exc)) from exc

        on_usage = (
            UsageRecorder(self._db, gateway_purpose(category)).for_call(
                provider=provider, base_url=base_url, model=model,
            )
            if self._db is not None
            else None
        )

        try:
            if provider == "anthropic":
                data = await call_anthropic_structured(
                    client, model, effort, max_tokens, system_prompt, user_prompt,
                    schema, self._retry_config, validate=validate,
                    timeout_seconds=timeout_seconds, on_usage=on_usage, images=images,
                )
            elif provider == "custom":
                # A compatible server serves chat completions only, not
                # OpenAI's own Responses API -- see
                # core/structured_llm.py's module docstring.
                data = await call_chat_completions_structured(
                    client, model, effort, max_tokens, schema_name, system_prompt,
                    user_prompt, schema, self._retry_config, validate=validate,
                    timeout_seconds=timeout_seconds, on_usage=on_usage, images=images,
                )
            else:
                data = await call_openai_structured(
                    client, model, effort, max_tokens, schema_name, system_prompt,
                    user_prompt, schema, self._retry_config, validate=validate,
                    timeout_seconds=timeout_seconds, on_usage=on_usage, images=images,
                )
        except Exception as exc:
            await self._map_and_raise(provider, exc)
            raise  # unreachable, _map_and_raise always raises

        await self._circuit.record_success()
        latency_ms = (time.monotonic() - started) * 1000
        return data, latency_ms

    async def _map_and_raise(self, provider: str, exc: Exception) -> None:
        """Translate a provider SDK exception into the stage vocabulary,
        recording the outcome on the shared circuit breaker.

        `retry_structured_call` (core/structured_llm.py) wraps an
        exhausted retry loop's last error in a plain `RuntimeError`,
        chained via `__cause__` -- unwrapped here so a rate limit that
        outlasts that loop's own retry budget is still classified as
        `StageThrottled` (refunded, uncapped) rather than falling through
        to the generic `StageTransient` branch below, which counts
        against `pipeline_runs.attempts` and can eventually dead-letter a
        message a sustained throttle should have kept retrying forever.
        """
        from mail_verdict.core.structured_llm import exhaustion_reason, retry_after_from_exception
        from mail_verdict.pipeline.contracts import StageRefused, StageTransient

        cause = exc.__cause__ if type(exc).__name__ == "RuntimeError" and exc.__cause__ else exc
        name = type(cause).__name__
        exhausted = exhaustion_reason(cause)
        if exhausted is not None or name in ("AuthenticationError", "PermissionDeniedError"):
            code = exhausted or "api_key_rejected"
            await self._circuit.record_unavailable(
                reason=code, probe_interval=_SUSPENDED_PROBE_INTERVAL,
            )
            raise StageUnavailable(f"{provider}: {code.replace('_', ' ')}") from exc
        if isinstance(cause, ModelRefused):
            raise StageRefused(str(cause)) from exc
        if name == "RateLimitError":
            delay = retry_after_from_exception(cause, default=timedelta(seconds=30))
            await self._circuit.record_backoff(retry_after=delay, reason="rate_limited")
            raise StageThrottled(f"{provider} rate limited", retry_after=delay) from exc
        code = NO_ANSWER if _is_no_answer(cause) else "call_failed"
        await self._circuit.record_backoff(retry_after=timedelta(seconds=30), reason=code)
        raise StageTransient(str(exc), code=code) from exc


def _is_no_answer(cause: BaseException) -> bool:
    """Whether a call failed because the provider was not reached or could not
    answer, whatever was asked. By class name, as above: the SDKs are imported
    where a provider needs them."""
    status = getattr(cause, "status_code", None)
    return isinstance(cause, TimeoutError) or type(cause).__name__ in (
        "APIConnectionError", "APITimeoutError",
    ) or (isinstance(status, int) and status >= 500)


@dataclass
class RunContext:
    """Everything a stage gets that is not the message."""

    run_id: uuid.UUID
    account_id: uuid.UUID
    origin: Literal["live", "historical"]
    apply: bool
    settings: Mapping[str, Any]
    trace: Sequence[StageOutcome]
    facts: Mapping[str, JsonValue]
    verdict: VerdictView | None
    history: MessageHistory
    folders: FolderResolver
    neighbors: NeighborService
    models: ModelGateway
    log: BoundLog
    # The per-account "enable spam detection" toggle (account_prefs.spam_enabled),
    # read once per run by the runner so the classify stage stays free of its
    # own database access -- see pipeline/stages/classify.py.
    account_spam_enabled: bool = False
    # account_prefs.orders_enabled, the same way -- see
    # pipeline/stages/orders.py.
    account_orders_enabled: bool = False
    orders: OrderLookup | None = None
    # The run was worked before without its spam check, for want of the
    # person's agreement to the provider, and only makes up for that: a rule
    # that applied then is not applied again.
    catching_up: bool = False

    def with_trace_entry(self, outcome: StageOutcome) -> RunContext:
        """A copy with `outcome` appended to the trace and its facts merged
        in -- how the runner threads state from one stage to the next."""
        return _replace(
            self, trace=(*self.trace, outcome), facts={**self.facts, **outcome.facts},
        )


def _replace(ctx: RunContext, **changes: object) -> RunContext:
    from dataclasses import replace

    return replace(ctx, **changes)  # type: ignore[arg-type]


async def current_verdict_for_mail(
    db: DatabaseConnection, mail_id: uuid.UUID,
) -> VerdictView | None:
    """The verdict a run should treat as current for a message
    (`VerdictRepository.get_current_verdict`), or None if there is none."""
    row = await VerdictRepository(db).get_current_verdict(mail_id)
    if row is None:
        return None
    return VerdictView(
        is_spam=row.is_spam, source=row.source, reasoning=row.reasoning,
        created_at=row.created_at,
    )


async def history_for_msg_key(
    db: DatabaseConnection, *, account_id: uuid.UUID, msg_key: bytes,
) -> MessageHistory:
    """
    Whether an AI verdict already exists for this (account, msg_key) -- the
    never-classify-twice gate, keyed on the durable identity rather than on
    mail_id so it survives retention purge and a UIDVALIDITY resync. The key
    covers the sender, so a forged mail reusing a known Message-ID is judged.
    """
    async with db.session() as session:
        result = await session.execute(
            select(Verdict.id)
            .where(
                Verdict.account_id == account_id,
                Verdict.msg_key == msg_key,
                Verdict.source == VerdictSource.AI,
            )
            .limit(1)
        )
        return MessageHistory(has_ai_verdict=result.scalar_one_or_none() is not None)
