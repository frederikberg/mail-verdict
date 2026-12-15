"""
Default values for DB-stored settings.

Single source of truth for all application settings defaults.
Categories: ai, assistant, retry, pipeline, semantic, calendar, outbox, mail,
orders.

Every key is also tagged in SETTING_SCOPE: "admin" keys are the instance's
machinery (models, providers, queues, retry and lease mechanics) and have one
value for everyone; "user" keys are a person's own preferences and each user
has their own value (stored in user_settings, see settings/service.py), with
the default here for anyone who has not set one.

Every AI task picks its own provider and model: "ai" (spam verdicts),
"semantic" (embeddings), "assistant" (the assistant), and the
`decide_`, `write_` and `read_` key groups of "orders". A provider's API key is
stored once per provider name (settings/credentials.py) and shared by
every task that names it.

"rules" is not one of them: a rule is a `match` stage in the pipeline
now (see pipeline/stages/match.py), and `settings.rules` -- if a pre-
existing deployment still has one -- is read exactly once, by the
migration that builds the first pipeline revision from it (see
alembic/versions/0006_pipeline.py), never at runtime after that.

"spam" is not one of them either, for the same reason: whether spam
detection runs at all is account_prefs.spam_enabled (a per-account
preference, PATCH /api/accounts/{id}), and auto-move/auto-mark-read are
pipeline stages an account's own pipeline document configures --
GET/PUT /api/settings/spam would read and write a category nothing
outside that same migration ever looks at again.

"""

from __future__ import annotations

import enum
from typing import Any, Literal


class SettingCategory(str, enum.Enum):
    """Valid setting categories."""

    AI = "ai"
    ASSISTANT = "assistant"
    RETRY = "retry"
    PIPELINE = "pipeline"
    SEMANTIC = "semantic"
    CALENDAR = "calendar"
    OUTBOX = "outbox"
    MAIL = "mail"
    ORDERS = "orders"


SETTING_DEFAULTS: dict[str, dict[str, Any]] = {
    SettingCategory.AI: {
        # The model that judges every incoming mail as spam or not (the
        # classify stage). "openai" and "anthropic" both need their provider's API key
        # configured (settings/credentials.py, or the matching env var).
        # "custom" is any OpenAI-compatible chat-completions server reached
        # at ai.base_url with its own key (settings/credentials.py's
        # "custom" entry) -- the same slot semantic.provider == "custom"
        # reads, since a custom deployment is one account serving both
        # workloads. "fake" classifies on keywords alone, for local use
        # without a key.
        "provider": "openai",
        "model": "gpt-6-luna",
        # Sent explicitly: gpt-6-luna reasons at "medium" when the field is
        # absent. Raising this is a per-model gamble, not a guaranteed quality lever: a
        # lightweight classification task may not spend any reasoning
        # tokens at higher effort either, so measure before assuming a
        # higher setting changes anything for a given model.
        "reasoning_effort": "none",
        "max_tokens": 1024,
        # Read only when provider == "custom" -- the compatible server's
        # API base, e.g. "https://api.infomaniak.com/2/ai/<product_id>/
        # openai/v1". Ignored for "openai"/"anthropic"/"fake", and required
        # by settings/ai_validation.py whenever provider is "custom".
        "base_url": None,
    },
    SettingCategory.ASSISTANT: {
        # The assistant's model: it reads whatever mail, events, contacts and
        # orders its user asks it about.
        # Its own values, apart from the ai category's: changing one never
        # moves the other. "anthropic" is the Messages API with its web
        # search; "openai" is the Responses API and "custom" (at base_url,
        # with the "custom" key) Chat Completions, both with tool calls and
        # no web search (assistant/compatible.py); "fake" answers without a
        # key, for local use. `reasoning_effort` is the provider's own effort level.
        "provider": "anthropic",
        "model": "claude-opus-5-5",
        "reasoning_effort": "medium",
        # Output tokens of one model call, thinking included.
        "max_tokens": 16000,
        "base_url": None,
        # How long one model call may go without receiving anything before
        # it counts as failed.
        "call_timeout_seconds": 60.0,
        # --- The chat assistant (assistant/) ---
        # Model calls one run may make before it pauses and asks whether
        # to go on.
        "max_steps_per_run": 25,
        # Input tokens of a chat's newest model call at which its earlier
        # messages are summarised before the next run.
        "compact_at_tokens": 100000,
        # The calls of one run that together change more things of one
        # kind than this wait for a yes even with "Ask before changes" off
        # (assistant/policy.py). 0: never.
        "bulk_confirm_threshold": 20,
        # Files one chat may hold; an upload past it is refused. The size
        # of one file is config (assistant.max_attachment_bytes).
        "max_attachments_per_chat": 20,
        # How long an unanswered confirmation, send preview or rule
        # proposal stays open.
        "confirmation_expiry_hours": 24,
        # How long a secret typed into a chat is kept if no account ends up
        # using it.
        "secret_lifetime_hours": 24,
        # Tokens a user's chats may spend per calendar month (UTC) unless
        # their own allowance says otherwise (users.assistant_monthly_
        # allowance_tokens). 0: no limit. Setup chats are not counted, up
        # to the runs below.
        "default_monthly_allowance_tokens": 10000000,
        # Runs of setup and repair chats one user may have in 24 hours
        # that do not count against the allowance; past it they count like
        # any other. A chat's own runs stop being free once its sign-in test
        # has passed. Going on past the step limit always counts.
        "setup_exempt_runs_per_day": 20,
        # Whether the assistant may search the web, through the model
        # provider's own search tool. Each query leaves this server.
        "web_lookup_enabled": False,
        # --- Each user's own ---
        # "Ask before changes": every change waits for a yes, not only the
        # kinds that always do.
        "ask_before_changes": False,
        # Show the calls, the model and the token counts behind each item.
        "show_technical_details": False,
        # The name of the model provider (AssistantState.provider) whose
        # notice the person has read: that their words and the mail the
        # assistant reads go there. The notice shows again when the
        # instance's provider is another one. Empty: none yet.
        "provider_notice_acknowledged_provider": "",
        # What apps from before the provider was recorded wrote: true counts
        # as having read the notice for Anthropic, the only provider then.
        "provider_notice_acknowledged": False,
    },
    SettingCategory.RETRY: {
        "max_retries": 5,
        "base_delay_seconds": 1.0,
        "max_delay_seconds": 20.0,
        "exponential_base": 2.0,
    },
    SettingCategory.PIPELINE: {
        # Worker claim/lease mechanics -- see queue/work_queue.py.
        "lease_seconds": 120,
        "poll_interval_seconds": 2.0,
        # Retry backoff for a stage raising StageTransient or an unmapped
        # exception; full jitter, see queue/backoff.py.
        "max_attempts": 5,
        "base_delay_seconds": 2.0,
        "max_delay_seconds": 60.0,
        # How long a suspended or throttled run waits before becoming
        # claimable again -- distinct from the circuit breaker's own
        # probe interval, which gates whether a call is attempted at all.
        "unavailable_probe_seconds": 60,
        # Reconciliation's secondary guard against a missing or stale
        # per-folder watermark: a message older than this is never
        # treated as live-eligible, however its folder's watermark reads.
        "live_max_age_days": 7,
    },
    SettingCategory.SEMANTIC: {
        # "openai" or "custom" (any OpenAI-compatible embeddings endpoint,
        # reached at semantic.base_url) -- Anthropic has no embedding model
        # of its own to select here, unlike ai.provider. "fake" produces
        # deterministic hash-derived vectors for local use without a key.
        "provider": "openai",
        "model": "text-embedding-3-small",
        # Read only when provider == "custom" -- see ai.base_url's comment;
        # the two are independent settings, so pointing both categories at
        # the same compatible server means setting this the same way there.
        "base_url": None,
        # Gates the periodic reconciler that enqueues missing embeddings
        # (embeddings/worker.py) -- search and the manual backfill endpoint
        # still work with this off, they just find nothing new to fill.
        "enabled": True,
        # Every model is asked to truncate to EMBEDDING_DIMENSIONS
        # (database/models.py) via its own dimensions parameter, so this
        # is never a setting -- changing the column width is a migration.
        "content_chars": 2000,
        # How many missing-embedding candidates the backfill reconciler
        # considers per sweep tick (embeddings/worker.py's _reconcile) --
        # not a queue claim size. The worker itself always claims one row
        # at a time; see the "embeddings" queue's concurrency instead
        # (queue_state, changed through the queue API) for how many of
        # those run in parallel.
        "batch_size": 64,
        # Neighbour hints in the classify stage's prompt: the k nearest
        # past messages carrying a human label (a user correction, or the
        # folder they currently sit in -- never the classifier's own past
        # verdicts, see pipeline/neighbors.py). Always on -- a low
        # similarity floor keeps a weak match from padding the prompt
        # with noise.
        "neighbor_k": 5,
        "neighbor_min_similarity": 0.75,
        # Retry backoff for a retryable provider error that is specific to
        # one payload (a connection drop, a 5xx, a timeout) rather than a
        # shared-resource throttle -- full jitter, see queue/backoff.py. A
        # rate limit is never capped by this: that is provider-wide, not
        # the item's fault, and release_untouched leaves it retryable
        # forever, the same way an unconfigured key is.
        "max_attempts": 5,
        "base_delay_seconds": 2.0,
        "max_delay_seconds": 60.0,
        # What happens once those attempts are spent and the row is
        # 'failed': the reconciler puts it back in the queue after
        # failed_retry_base_seconds (doubling each round, at most
        # failed_retry_max_seconds), and after failed_retry_rounds rounds
        # the next failure makes it 'skipped', keeping its last error as the
        # reason. Long waits, so a provider outage that burned the quick
        # attempts is over by the next round. A row skipped that way gets a
        # fresh set of rounds after failed_retry_skipped_revive_seconds
        # (a week), so a cause fixed since needs no manual refill.
        "failed_retry_rounds": 8,
        "failed_retry_base_seconds": 900,
        "failed_retry_max_seconds": 86400,
        "failed_retry_skipped_revive_seconds": 604800,
        # The model actually serving search and the classify stage's
        # neighbour hints right now -- distinct from `model`, which is the
        # target new mail is embedded with and the backfill reconciler
        # fills toward. None means "whatever `model` currently is" (the
        # steady state, nothing mid-migration). Changing `model` freezes
        # this to the model it resolved to just before the change
        # (api/settings_api.py's update_settings), so search keeps
        # answering from the old vector space until every in-scope message
        # has a `model` embedding (embeddings/worker.py's reconciler,
        # checked via embeddings/repository.py's coverage), at which point
        # the reconciler advances this to match and the cutover is
        # complete. Frozen and advanced together with `model` --
        # embeddings/provider.py's resolve_active_embedding_model()/
        # resolve_active_embedding_provider() are the two places that read
        # them, for embedding a fresh search query against whichever
        # vector space is actually complete.
        "active_model": None,
        "active_provider": None,
        # Embedding model -> the one-line task description a model trained
        # to embed a search query differently from the documents it searches
        # takes in front of the query (documents are embedded bare). A model
        # not listed gets the query as it is.
        "query_instructions": {
            "Qwen/Qwen3-Embedding-8B":
                "Given a search query, retrieve the emails that are relevant to it",
        },
        "active_base_url": None,
        # An optional second OpenAI-compatible embeddings endpoint serving
        # the SAME model as `model`, tried when the first provider fails
        # (embeddings/provider.py's FallbackEmbeddingProvider). Off while
        # fallback_base_url is None, and off while no `embedding_fallback`
        # key is stored. fallback_model is the name that endpoint knows the
        # model under. Vectors it returns are stored as `model`'s, so the
        # endpoint must serve the same weights; a different model belongs in
        # `model`, which re-embeds the mailbox.
        "fallback_base_url": None,
        "fallback_model": None,
    },
    SettingCategory.CALENDAR: {
        # A click on empty grid space creates an event this long; a drag
        # also snaps to boundaries this many minutes apart. One value
        # serves both, the same way the grid's own snap constant always
        # has -- a shorter snap than the default duration would let a
        # drag land on a boundary the click-created default never uses.
        "default_event_duration_minutes": 30,
        # The calendar a new event's editor opens on when nothing more
        # specific names one -- an id from dav_collections, unenforced by
        # a foreign key the same way every other reference onto a
        # PostIMAP-owned table is. None until a person picks one; the
        # event editor's own fallback (the first writable calendar) is
        # what a client uses meanwhile.
        "default_calendar_id": None,
        # Minutes before an event's start a freshly created event defaults
        # to reminding at, on a calendar with no override of its own --
        # calendar_prefs.default_reminder_minutes/reminders_enabled, and
        # calendar/prefs.py's resolve_default_reminder() resolves the two
        # together. Applied only when the editor's create form opens,
        # never implicitly on the server at save time, which would put
        # alarms on events the MCP tools or invitation intake create.
        "default_reminder_minutes": 15,
    },
    SettingCategory.OUTBOX: {
        # How long a send sits in MailVerdict's own staging table before
        # the periodic worker (outbox/pending.py) turns it into a real
        # outbox insert -- the window "undo send" cancels within. 0 skips
        # staging entirely and inserts immediately, as every send did
        # before this setting existed.
        "undo_send_seconds": 5.0,
    },
    SettingCategory.MAIL: {
        # A message the user files into Archive or the spam (Junk) folder
        # -- the toolbar action or a drag-and-drop move alike -- is marked
        # read as it moves (alerts/dispatch.py's own arrival marking is
        # unaffected; this is about the user's moves, not the pipeline's).
        # Also decides whether mail another client puts in Archive is
        # marked read (filing/read_state.py); Trash is always read.
        "mark_read_on_file_to_archive_or_junk": True,
        # Whether the notification bell's badge counts new-mail alerts.
        # Off, it counts system notifications only; the bell's own lists
        # still show every alert either way.
        "bell_badge_counts_new_mail": True,
        # How long a new-mail alert waits for that message's pipeline run
        # (rules/classification, which can still refile it) to reach a
        # terminal status before notifying anyway with whatever folder the
        # message is in by then. Long enough to outlast one
        # pipeline.unavailable_probe_seconds retry cycle of a suspended
        # provider circuit breaker, short enough that a stalled provider
        # never means a silent mailbox for long.
        "notify_wait_seconds": 120.0,
        # The order the person's accounts render in: account ids, first to
        # last. Ids of accounts that are gone, or not theirs, are ignored
        # on read; an account not listed sorts after the listed ones.
        "account_order": [],
        # Whether folder and unified-view rows show their total message
        # count beside the unread one, on the web and in the app.
        "show_folder_totals": False,
    },
    SettingCategory.ORDERS: {
        # Three model tasks, each with its own provider, server address, model,
        # reasoning effort and token budget -- same vocabulary and validation
        # as the ai category (settings/ai_validation.py), likewise not
        # inherited from it. Empty model means not chosen: an account cannot
        # be switched on until decide and write are (see api/accounts.py's
        # PATCH handler); read is optional.
        #
        # decide: which order does a mail belong to, or none. Reads every mail
        # that passes the first filter.
        "decide_provider": "openai",
        "decide_base_url": None,
        "decide_model": "",
        # A reasoning model thinks before it answers and pays for that
        # from max_tokens -- at a higher effort it can spend the whole
        # budget and return nothing. Raise max_tokens together with this.
        "decide_reasoning_effort": "none",
        # A ceiling, not a target -- an answer is a few hundred tokens.
        "decide_max_tokens": 4000,
        # write: an order's title, status and summary. Reads only mail that
        # is already in an order.
        "write_provider": "openai",
        "write_base_url": None,
        "write_model": "",
        "write_reasoning_effort": "none",
        # Thinking is paid from this budget too.
        "write_max_tokens": 8000,
        # read: transcribes an image whose OCR read poorly (a photographed
        # ticket), so its text reaches decide and write. Reads what decide
        # reads, and needs a model that takes images. Unset, such an image
        # keeps its OCR text.
        "read_provider": "openai",
        "read_base_url": None,
        "read_model": "",
        "read_reasoning_effort": "none",
        "read_max_tokens": 3000,
        # An image is read by the model when its OCR mean word confidence
        # (0-100) is below this: a photographed ticket (light print on dark,
        # a table behind it) scores around 30 to 45, a clean scan 86 to 95.
        # 100 reads every image large enough to be OCR'd; 0 never reads one.
        "read_below_confidence": 70,
        # The language titles and summaries are written in.
        "language": "English",
        # An open order the model still owns is closed automatically
        # (orders/auto_close.py): auto_close_days after its last mail when
        # the model estimated no end date for it, auto_close_grace_days
        # after the later of that date and the last mail when it did.
        # auto_close_days = 0 turns the automatic close off entirely.
        "auto_close_days": 30,
        "auto_close_grace_days": 7,
        # The first filter: a cheap pattern match that lets through
        # anything that might be an order, ticket or booking, before any
        # model is called -- see orders/filter.py and docs/architecture.md,
        # "Orders". Every entry is a Python regular expression, matched
        # with IGNORECASE against the Subject header (subject), the whole
        # From header (from) or the prepared body (body, orders/content.py).
        # A mail passes when no exclude pattern matches and at least one
        # include pattern does.
        "filter": {
            "include": {
                "subject": [
                    "bestell",
                    r"\border(s|ed|ing)?\b",
                    "auftrag",
                    r"\bkauf|gekauft|einkauf|purchase",
                    r"rechnung|invoice|receipt|quittung|\bbeleg",
                    r"zahlung|bezahl|payment|\bpaid\b",
                    "versand|versendet|verschickt|shipped|shipping|shipment|dispatch|"
                    r"\bsent\b",
                    "sendung|paket|päckchen|parcel|package",
                    "liefer|deliver|zugestellt|zustell|angekommen|arriv",
                    r"abhol|pick.?up|collect|packstation|locker",
                    r"tracking|unterwegs|auf dem (rück)?weg|on (its|the) way",
                    r"retoure|rücksend|ruecksend|rückgabe|\breturn|erstatt|refund|"
                    "gutschrift|umtausch",
                    "storn|cancel",
                    "ticket|eintrittskarte|gästekarte|bordkarte|boarding|fahrkarte|"
                    "fahrschein",
                    "buchung|gebucht|booking|booked|reserv|regist|anmeldung",
                    r"\bflug|flight|check-?in|itinerary|reiseplan|\breise|\btrip\b",
                ],
                "from": [
                    r"amazon\.",
                    r"\bdhl\b|dhl\.",
                    r"\bdpd\b|dpd\.",
                    "hermes",
                    "gls-(group|pakete|germany)|gls paket",
                    r"\bups\b|ups\.com",
                    "fedex",
                    "deutschepost|deutsche-post",
                    "sendcloud",
                    "parcel|paket|versand|shipping|tracking",
                    "paypal",
                    "klarna",
                    "saferpay",
                    "novalnet",
                    "mollie",
                    "stripe",
                    "order|bestell|shop@|store@",
                    "booking|buchung|reserv|ticket",
                    r"bahn\.de|deutschebahn",
                    "flixbus",
                    "eurowings|lufthansa|ryanair|easyjet",
                    "eurostar",
                    "eventim|reservix|ticketmaster",
                ],
                "body": [
                    r"bestell(nummer|nr)|order (number|no\.?|#)|auftrags(nummer|nr)",
                    "sendungs(nummer|verfolgung)|tracking (number|id|code)|paketnummer",
                    "buchungs(nummer|code|referenz)|booking (number|reference|code)|"
                    "reservierungsnummer|confirmation number",
                    r"rechnungs(nummer|nr)|invoice (number|no\.?)",
                    "(your|ihre|deine) (order|bestellung|booking|buchung|reservierung|"
                    "reservation|sendung|shipment)",
                    "(your|ihr|dein) (parcel|package|paket|ticket|kauf|purchase)",
                ],
            },
            "exclude": {
                "from": [
                    r"notifications@github\.com",
                    r"noreply@github\.com",
                ],
            },
        },
        # Worker claim/lease mechanics -- see queue/work_queue.py.
        "lease_seconds": 900,
        "poll_interval_seconds": 2.0,
        "max_attempts": 5,
        "base_delay_seconds": 5.0,
        "max_delay_seconds": 300.0,
        # Per-model-call timeout (both tasks), overriding the shared provider client's
        # own default (core/openai_provider.py's REQUEST_TIMEOUT_SECONDS,
        # sized for classify and embeddings' much tighter leases). A
        # reasoning model can legitimately spend several thousand hidden
        # tokens "thinking" before it answers even with reasoning_effort
        # left at "none" -- measured directly against a real model, a
        # write call routinely took 16-20 seconds, right at or past the
        # shared 20-second default, which made retries (themselves capped
        # by that same too-short timeout) the common case rather than the
        # exception. Sized to stay under lease_seconds even in the
        # pathological case where every attempt settings.retry allows
        # (max_retries + 1) times out: that many of this value, plus their
        # backoff delays, still leaves margin under the lease above.
        "call_timeout_seconds": 120.0,
    },
}


SettingScope = Literal["admin", "user"]

# Categories whose every key is the instance's machinery: a key added to
# one of them is admin without being tagged, so a new knob never reaches a
# user by omission.
_ADMIN_CATEGORIES = (
    SettingCategory.AI,
    SettingCategory.RETRY,
    SettingCategory.PIPELINE,
    SettingCategory.SEMANTIC,
)

# The orders keys a person sets for themselves; every other orders key
# (the three model tasks, their budgets, the worker's lease and retry
# mechanics) is the instance's.
_ORDERS_USER_KEYS = frozenset({
    "language", "filter", "auto_close_days", "auto_close_grace_days",
})

_ASSISTANT_USER_KEYS = frozenset({
    "ask_before_changes", "show_technical_details", "provider_notice_acknowledged",
    "provider_notice_acknowledged_provider",
})

SETTING_SCOPE: dict[str, dict[str, SettingScope]] = {
    **{
        category: {key: "admin" for key in SETTING_DEFAULTS[category]}
        for category in _ADMIN_CATEGORIES
    },
    SettingCategory.CALENDAR: {
        "default_event_duration_minutes": "user",
        "default_calendar_id": "user",
        "default_reminder_minutes": "user",
    },
    SettingCategory.OUTBOX: {
        "undo_send_seconds": "user",
    },
    SettingCategory.MAIL: {
        "mark_read_on_file_to_archive_or_junk": "user",
        "bell_badge_counts_new_mail": "user",
        "notify_wait_seconds": "user",
        "account_order": "user",
        "show_folder_totals": "user",
    },
    SettingCategory.ASSISTANT: {
        key: "user" if key in _ASSISTANT_USER_KEYS else "admin"
        for key in SETTING_DEFAULTS[SettingCategory.ASSISTANT]
    },
    SettingCategory.ORDERS: {
        key: "user" if key in _ORDERS_USER_KEYS else "admin"
        for key in SETTING_DEFAULTS[SettingCategory.ORDERS]
    },
}


def setting_scope(category: str, key: str) -> SettingScope:
    """
    Who owns a setting's value: "user" if each user has their own, "admin"
    if the instance has one.

    A key with no tag -- one outside SETTING_DEFAULTS, such as a stray field
    in a request -- is "admin": it is never a user's to set or see.

    Args:
        category: Setting category name
        key: Key within the category
    """
    return SETTING_SCOPE.get(category, {}).get(key, "admin")


def user_keys(category: str) -> frozenset[str]:
    """The keys of a category each user has their own value of."""
    return frozenset(
        key for key, scope in SETTING_SCOPE.get(category, {}).items() if scope == "user"
    )


def schema() -> dict[str, dict[str, dict[str, str]]]:
    """
    Every category's keys with their scope and value type, for a client
    deciding which settings to show: {category: {key: {scope, type}}}.
    A nullable key (default None) has no type to report and says "any".
    """
    return {
        str(category.value): {
            key: {
                "scope": setting_scope(category.value, key),
                "type": _type_name(default),
            }
            for key, default in SETTING_DEFAULTS[category].items()
        }
        for category in SettingCategory
    }


def _type_name(default: Any) -> str:
    """The JSON type name of a default value; "any" for a nullable key."""
    if default is None:
        return "any"
    if isinstance(default, bool):
        return "boolean"
    if isinstance(default, int | float):
        return "number"
    if isinstance(default, str):
        return "string"
    if isinstance(default, list):
        return "array"
    return "object"
