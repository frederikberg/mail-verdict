# Architecture

MailVerdict is a web mail client with an AI layer on top. It does not speak IMAP or SMTP. All
mail transport is handled by [PostIMAP](https://github.com/frederikberg/postimap), a separate
service that mirrors IMAP mailboxes into PostgreSQL in both directions.

The two services share a database and never talk to each other directly. What a person would
recognise as theirs is encrypted before either writes it, with keys of that person that a third, small
service holds in memory: the keeper ([Encrypted content](#encrypted-content)).

```
      browser
         │  HTTPS + SSE, through a proxy
         ▼
   MailVerdict  ──────────┐
   (FastAPI + React)      │  SQL + LISTEN/NOTIFY
         │                ▼
         └──────────► PostgreSQL ◄──────────  PostIMAP
                                  SQL + triggers    │  IMAP + SMTP
                                                    ▼
                                              mail server
```

## Why the database is the interface

PostIMAP has no HTTP API and is not going to grow one. A consumer reads and writes plain SQL
and listens on a notification channel. Marking a message read is:

```sql
UPDATE messages SET is_seen = true WHERE id = $1;
```

A trigger enqueues the change, PostIMAP applies `\Seen` on the IMAP server, and the row already
reflects the new state. There is nothing to poll and no request to wait on.

This is what keeps MailVerdict simple. Forty years of IMAP inconsistency lives on the other side
of the database, and this application is an ordinary Postgres-backed web app.

The full set of tables, the exact columns a consumer may write, the notification payloads and
worked SQL for every operation are defined in PostIMAP's
[consumer contract](https://github.com/frederikberg/postimap/blob/main/docs/consumer-contract.md).
That document is authoritative; this one only explains how MailVerdict uses it.

## Layers

- **`api/`** — HTTP routers. Reads the database, and performs writes exclusively by calling
  `postimap/actions.py`. No IMAP or SMTP imports exist anywhere in the codebase, and none should
  ever appear.
- **`postimap/`** — the only module that knows the contract. Holds the supported contract
  version, the event listener, the command channel, and every write the contract permits. Keeping
  all contract SQL in one file means the statements PostIMAP's triggers depend on have exactly one
  definition.
- **`database/`** — connection handling, models and queries. Models of PostIMAP's tables are a
  projection the application asserts, not a schema it owns.
- **`queue/`** — a Postgres-native work-queue engine (claim, lease, backoff, a persisted circuit
  breaker), parameterised by table and knowing nothing about what it queues.
- **`pipeline/`** — the one machinery every message passes through: stages, effects, the runner,
  and enqueueing an arrival. See "The message pipeline" below.
- **`spam/`, `settings/`** — feedback recording and application settings on top of the mail data.

## Encrypted content

The database holds the shape of everybody's mail (ids, folder membership, marks, dates, sizes, queue
states) and none of its content. [operating.md](operating.md#what-it-protects-and-what-it-does-not)
says what that achieves and where it ends; [classification.json](classification.json) lists every
column of this server with its form and, for a readable one, the reason.

- **Keys.** Each person has a *person key*. It wraps the key their own rows are sealed with, and one
  key per mail and calendar account, which PostIMAP uses as well. The database stores the person key
  only sealed to each of their *ways in*: a set-up phone or browser, the Mail Key, an agent key
  ([unlock.md](unlock.md)).
- **Sealing happens at the column type** (`seal/types.py`). A model's sealed attribute encrypts when
  it is written and decrypts when it is read, with the keys the current `Scope` bound. Without a
  scope it is an error, never plain text; SQL that would compute on a sealed column raises.
- **What only has to be compared** is a keyed hash beside the sealed value (`BlindIndex`): a
  Message-ID, an order number, a tag.
- **Search** runs on one encrypted file per person (`search/`), written by one process and read by
  two. It is made from the database and made again when it is missing.
- **The keeper** (`keeper/`) opens a way in, holds the person key and hands the server's four
  processes and PostIMAP the keys they need, each sealed to that one process. It has no database and
  no disk. Several copies fill each other, so a restart of the server, a release or a lost node locks
  nobody. It is released by itself; its pod names nothing of the app's.
- **Locked** is a state, not a failure: no keys, because everything was down at once. Routes answer
  423 before they run, queues and timers leave the person out and charge no attempt, PostIMAP waits,
  and all of them go on when a device has unlocked. Readiness and liveness do not ask about it.
- **The server's port speaks TLS** (`core/tls.py`), also behind a proxy. The way to the keeper does
  not need it: every key and secret on it is sealed.
- **Nothing leaves by the side.** The log writes text only where it is written in the code, uploads
  stay in memory, and `tests/pg/test_leak_gate_pg.py` searches the database, its files, the logs and
  every written file for content after using every route.

### Agreeing to an AI provider

Encryption at rest says nothing about where the server sends mail itself, so an operator could
point an AI feature at an address of their own. `settings/agreements.py` is asked before each of the
four places a call leaves from (`ModelGateway`, the embedding of a message, the embedding of a query,
the assistant's model): has this person agreed to this address?

- **The address** is the host the client connects to (`core/provider_address.py`), read from what
  the client is built with. The clients are given their address explicitly, since the SDKs would take
  another one from the environment, and follow no redirect.
- **The answer** is sealed with the person's key and names its address; the row beside it says in
  plain only that there is one. So a row written or copied in the database agrees to nothing, and
  whoever runs the server can be told how many have not answered without learning what anybody said.
- **Waiting costs nothing.** No breaker hears of it: that is everybody's. Queued embeddings and order
  jobs of the person are not claimed. A pipeline run leaves the spam check out and goes on with the
  rules, marked `awaits_agreement`; after a yes it is worked once more for the check alone, and a rule
  that applied on arrival is not applied again. An embeddings fallback the person has not agreed to
  is left out of their chain.
- **What is asked** is computed per request from the settings, the stored keys and what the person
  uses, so a changed setting needs no bookkeeping. Somebody who is locked is asked when they are back.
- **Exempt** are a chat on the person's own provider key, and a person in custody until they set up a
  device: the server can open their mail anyway, and there is nothing to ask them on. An address they
  said no to stays refused.

## Contract version handshake

PostIMAP publishes a contract version in a single-row table. MailVerdict asserts it at startup
and refuses to run against a version it was not built for.

A mismatch is fatal rather than degraded. The failure mode this prevents is a schema assumption
that is quietly wrong — where queries succeed, data looks plausible, and something subtle is
broken far from the cause.

Readiness stays false until the database is reachable *and* the version matches, so deployment
order does not matter. Liveness only reports that the process is up.

## Events and live updates

PostIMAP emits every change a client might care about on one channel, covering messages, folders,
accounts and the outbox. Each payload carries the row's identity, which columns changed, and an
`origin` field distinguishing PostIMAP's own sync writes from writes made by this application.

```
postimap_events ──► listener ──► EventRing ──► SSE ──► browser
```

The EventRing is an in-memory ring buffer per key with monotonic ids, so a browser that
reconnects replays what it missed via `Last-Event-ID` rather than refetching everything. Ids
restart with every process, so each one carries the ring's own random epoch; an id from another
process is answered with a resync rather than replayed from.

Every event goes on exactly one key: a mail or DAV account for what happens to its mail and
calendars, a user for what is theirs without an account (orders, alerts, their pipeline document,
their account order), `admin` for what only admins see, and `everyone` for an event that carries
nothing of anyone's (a resync, a bare "this settings category changed"). A stream reads the keys
of its caller's `Scope` (`Scope.ring_keys()`) and no others, live and on replay; the gap check
before a replay counts only those keys' rings. `?account_id=` narrows the account keys to that one
account if it is the caller's, leaving their user, admin and everyone keys. A stream resolves its
keys again from the `users` table whenever an account changes owner or an admin changes a user's
role or sign-in — `auth/ownership.py` announces each committed change — and at least every
`auth.principal_cache_seconds` besides. So an account added, deleted or given away mid-stream
starts or stops reaching it at once rather than at the next reconnect, a demoted admin stops
receiving the admin key, and a disabled user's stream, or a revoked sign-in's, ends (its reconnect
is then refused).

Two deliberate details:

- **Counts are not evented.** Folder totals change on every sync cycle and notifying on each
  would be noise. The UI re-reads counts when a message event arrives for that folder.
- **A list and its counts are refreshed by one call.** Every change to mail -- a live event, an
  action settling, a resync -- goes through `refreshMailViews` (`ui/src/hooks/use-mails.ts`),
  which re-reads each open list's whole loaded window from the newest message in one request
  and invalidates the counts in the same pass, so neither can be refreshed without the other.
  The list endpoints' `limit` ceiling is what makes one request enough for a deep list. Only the
  lists showing a folder the change touched are re-read: message events name their folder, and
  `mail.updated` for a move also names the folder it left (`old_folder_id`).
- **A client's own action is re-read once.** The server does not tag an event with who caused
  it, so the browser recognises the echo of its own request by message id and timing
  (`ui/src/lib/mail-event-buffer.ts`): an event for a message it has a request out for, arriving
  between the request leaving and a short grace after its answer, is dropped, because the
  re-read that follows the answer already covers it. Other clients' events never match and are
  handled as before.
- **The browser notices a dead stream.** An idle stream carries a `ping` event every 15
  seconds. A stream that has pinged and then stays silent is closed and reopened, as is one
  whose page comes back into view or whose network returns; the last event id replays the gap or
  answers resync.
- **A listener reconnect emits a resync event.** Notifications sent while the connection was down
  are gone for good, so clients are told once to invalidate everything rather than silently
  holding stale data.
- **`calendar.object` carries enough for a client to invalidate only what a change actually
  touches.** Beyond `id`/`dav_account_id`/`calendar_id`, it names `op` (`insert`/`update`/`delete`)
  and the object's own `dtstart`/`dtend` (ISO-8601 UTC, or `null`) and `is_recurring` (or `null`),
  read from PostIMAP's parsed `dav_objects` columns in the same query as the collection-kind
  lookup every `dav_object` event already needs. `contact.object` is unchanged. Any field coming
  back `null` — the row could not be read, or its parsed columns are still catching up to a
  just-written change — means a client cannot narrow the change and falls back to invalidating
  every month it has mounted, the way every `calendar.object` event used to be handled.
- **A write to a table this application owns rather than PostIMAP announces nothing on its own.**
  Verdicts, a rule's own tag, account/folder preferences, settings, identities, the pipeline
  document and a still-staged send all live here rather than under PostIMAP's own triggers, so
  each of those write paths pushes its own event by hand. A table with no PostIMAP trigger and
  no such push simply never reaches a second open browser.

## Acting on mail from the browser

The browser never patches a cache to show what the reader just did. Every action -- archive,
trash, move, spam (including the reader's Spam / Not spam buttons and spam review), read state,
star, and the same over an explicit selection -- becomes an *intent* (`ui/src/lib/mail-intents.ts`) in a ledger kept
in local storage (`ui/src/lib/intent-ledger.ts`), and everything on screen is the server's last
answer with the intents projected over it: the list rows of any folder, unified view or filter,
the open conversation, spam review, and every folder count. A new cache cannot be forgotten, and
a list read that lands while an action is still on its way cannot put an archived row back.

- **Until when an intent applies.** Every query the projection reads records when its request
  *left* (`ui/src/lib/read-clock.ts`); a page appended later keeps the older time. Data read
  before the intent's request succeeded is projected, data read after it is shown as the server
  has it. Counts are stricter: they take an intent only into data read before its first request
  left, since a request whose answer was lost may already be counted. Once an intent is answered,
  cached lists and conversations nobody is looking at that still predate it are dropped, so one
  opened later loads afresh rather than showing the change undone.
- **Moves made elsewhere** arrive as `mail.updated` / `mail.deleted` events and are projected the
  same way (`ui/src/lib/observed-changes.ts`), so a row another client filed leaves every list at
  once.
- **Sending.** A drainer (`ui/src/lib/intent-drainer.ts`) sends one request per account at a time,
  never one overtaking an earlier unsettled intent on the same message, each with the intent's id
  as `idempotency_key` and a timeout. An action that files or destroys messages, and every undo,
  also carries the folder each message was seen in (`expected_folder_id`, `expected_folder_ids`,
  and for a conversation the `as_of` of the list it was read from as `expand_threads_through`):
  the server leaves a message that has moved since alone
  (`applied: false`, `skipped_ids`), and the reader is told. A read state or a star follows the
  message wherever it has been filed. A network error or timeout
  waits for the network with backoff and resumes when the browser reports being online or the event
  stream reconnects; a 408, 425, 429 or 5xx retries a bounded number of times; a 404 ends the intent
  quietly; any other refusal marks it failed, shown on its row and in the header with Retry (a new
  generation, which outranks every stored copy of the refused one) and Discard. An intent still
  unsent after an hour is held and the header asks to Send or Discard it: a guard sees where a
  message is, not everything that happened to the mailbox meanwhile. An intent whose request went
  out and never got an answer, nor a refusal, may have been applied: the header says so, and
  undoing or discarding it sends it again under its key first and reverses what that answer
  reports. A reload resends what never
  got an answer, and the server (`mail_actions/submissions.py`) answers a repeated key with the
  first response instead of acting again.
- **Tabs.** Only the tab holding a Web Lock sends, or where Web Locks do not exist (plain HTTP) the
  one holding a short lease in local storage. Every tab projects the same ledger, re-reads what an
  answered intent touched, and tells its own reader the outcome of what they did there.
- **Undo.** A user action is one undo step (Ctrl+Z / Cmd+Z, or the toast), kept for a while and
  across reloads; the keys take back only steps taken in the same tab. Undoing records a request
  that the sending tab carries out once every intent in the step has an answer: one never sent is
  dropped, one applied is reversed by new intents guarded to where the server filed each message
  (`folder_id`, `target_folder_id`) -- moved back to the folder it came from and marked unread
  again if it was, or its flag set back. A message filed somewhere else since is left there, and
  the reader is told there was nothing to undo. Undo copies held by a tab that does not send take
  the sending tab's answers in the merge, so undoing from there reverses what was applied.
- **Rulings.** A spam or not-spam ruling moves a message only as the server decides
  (`rulingMoves`, after `spam/feedback.py`). One that leaves it where it is hides no row, keeps the
  reader on it and offers no undo -- the opposite ruling takes it back. Undoing one that moved
  moves the message back, which records the opposite ruling as any move into or out of Junk does.
- **Destroying a folder** confirms the server's own count, never a projected one, and is refused
  while an unanswered action involves that folder: a move still in the browser is invisible to the
  server's guards.
- **Select-all.** A predicate selection is resolved by the server and cannot be projected or
  undone; it stays a plain request that resets the lists afterwards.

## Owned tables carry no foreign keys onto PostIMAP's

MailVerdict's own tables live in the same database and reference PostIMAP rows by plain UUID
columns, with no foreign key constraints. Two independent reasons, either sufficient:

- **Grants.** PostIMAP enforces its write contract through PostgreSQL privileges. The consumer
  role is granted SELECT, INSERT and specific UPDATE columns — not `REFERENCES`. Creating a
  foreign key onto its tables fails outright on any deployment that actually uses that role.
- **Retention.** PostIMAP purges expunged messages after a configurable window. A cascading
  foreign key would delete verdicts along with them, destroying the record of what has already
  been classified.

The cost is that joins are explicit and orphaned rows need occasional cleanup. Both are cheap.

## The message pipeline

Spam classification and rules are one system: a message passes through an ordered list of
*stages*, each returning declarative *effects* for the runner to apply, and spam classification
is simply the `classify` stage. Processing is sequential per message, parallel across messages —
`pipeline_runs` is a work queue (`queue/`), claimed by an asyncio worker pool inside the same
process.

A stage never writes SQL and never calls an action directly:

```
message arrives ──► pipeline_runs row ──► runner claims it
                                              │
                                for each stage in the pipeline definition:
                                   outcome = stage.execute(view, ctx)
                                   apply outcome.effects, each guarded
                                   project the applied effects onto `view`
                                   if outcome.halt: stop
```

Two built-in stage types today: `match` (a rule, generalised — the same condition tree, plus a
`verdict_is` condition) and `classify` (one structured-output model call, writing a `RecordVerdict`
effect and nothing else — it does not move mail). "Spam moves to Junk" is an ordinary `match`
stage composed on top of `classify`'s output, not a side effect hidden inside the classifier.

Every user has their own definition, and a mail runs its account owner's alone: the runner looks
up the owner of the message's account and loads that user's current revision, so one user's rules
never touch another's mail. A user who has none yet is given the starting document
(`pipeline/template.py`: classify, move spam to Junk and mark it read, bundle orders) the first
time anything reads it. `pipeline_revisions` keeps one append-only history per user under one
serial revision number; a `base_revision` is compared with its author's own latest.

`api/pipeline.py` is how the caller's own definition is edited — inserting into
`pipeline_revisions` by hand is not the intended path. `GET`/`PUT /api/pipeline` read and replace the whole document (`PUT`
optionally carrying `base_revision` for optimistic concurrency, so an agent and the UI editing at
once get a `409` rather than one silently clobbering the other), `POST`/`PATCH`/`DELETE
/api/pipeline/stages` and `.../reorder` operate on one stage at a time, and `GET
/api/pipeline/stage-types` returns each registered type's JSON schema — generated from the same
Pydantic model `pipeline/registry.py` validates a write against, so it cannot drift from what
actually gets accepted. Validation itself splits in two: an unknown stage type, unknown effect,
unknown condition type, duplicate stage name, a stage naming an account its author does not own
(`foreign_account`) or a `webhook` aimed at an internal address by a non-admin (`internal_address`) can never become
valid later and are rejected outright; an unresolved folder reference is accepted, since folders appear asynchronously as
PostIMAP discovers them, and is reported instead as a warning on every document response and
through `GET /api/pipeline/health`. `POST /api/pipeline/test` (and `.../stages/:id/test`) dry-run
the definition, or one stage of it, against an existing message with nothing applied — the same
path `pipeline/runner.py`'s `dry_run`/`dry_run_stage` expose for that purpose alone, never
registered with the queue manager; the message must be on one of the caller's accounts. An admin
sees of every user's document only its revision, when it last changed and how many runs failed
(`GET /api/admin/pipeline/overview`) — no rule, condition, folder name or mail.

A rule change proposed in an assistant chat is built by `rules/proposals.py` from a list of
add, update and remove edits over the caller's `match` stages and stores nothing. Validation is
the write endpoints' own (`validate_document`, folder resolution); what a hand-written rule would
fail too is refused with a reason for the model, and everything else a rule can do comes back as
a warning on the card (permanent deletion, webhook, notification, too broad a share of the
account's 100 newest mails, shadowed by an earlier rule, not catching the mail it started from).
The condition and effect vocabulary in the tool's description is rendered from `CONDITION_SYNTAX`
(`rules/conditions.py`) and the `Effect` union, so a new condition or effect cannot be left out
of it unnoticed. Accepting writes the whole document with the `base_revision` the proposal was
computed against; rules edited in the meantime turn the card stale and nothing is stored.

A stage that cannot do its job raises rather than returning a success flag — a `Move` effect
whose target folder does not resolve is exactly the kind of failure a success-flag result type
would let slip through as reported success on a write that did nothing. The exception type tells
the runner whether to retry with backoff, suspend the queue (a provider outage or a rejected key,
refunding the attempt), or fail the run permanently with the offending stage named in
`pipeline_runs.failed_stage`.

### Triggered by arrival only

A run is made for one reason only (`pipeline/enqueue.py`): the reader of PostIMAP's journal finds a
line saying that a message was mirrored, `message`/`insert` with `origin = "sync"`. The journal
keeps its lines while the server is down or the person is locked, so everything that arrived gets
its run afterwards, however long the pause was. A folder's first sync writes no lines and mail
mirrored again after a renumbering is marked, so an account added again, a folder switched on later
and a UIDVALIDITY reset set no old mail off. A line is not proof of new mail, though: another client
moving or importing a message makes one too. Such a message gets no run when a copy of it was here
before (another row with its `msg_key` more than an hour older, one in Junk, or one in the archive)
or when it arrived at the server before its folder's first sync ended (`pipeline_folder_state`).
Lines the journal has lost to age are made up for from the tables.

What is known of a message follows it to a new row: its runs and verdicts, a person's ruling among
them, are repointed when the row they name is gone. A ruling is looked up by `msg_key`, ends the
classify stage before it asks a model, and is read again after a verdict was recorded, so one given
while the model was asked still decides whether the mail moves.

The run is made `waiting`, which no worker claims, and becomes `pending` once the message's
embedding reaches a terminal state, `done` or `failed`, in the same transaction as the write that
reaches it (`embeddings/repository.py`, calling `release_waiting_run`). The embedding and classify
calls may run against entirely different providers, since `ai` and `semantic` are independently
selectable settings. A permanently failing embedding still reaches `failed` and opens the gate
exactly as `done` does, just with no neighbour hints available, so an unrelated semantic-provider
outage only delays classification behind its own retries, never blocks it. This
is a scheduling gate, not the availability-tracking circuit breaker each of `pipeline`, `orders`
and `embeddings` keeps for its own provider calls (`queue/circuit.py`) — a breaker is keyed by
`(provider, AI task)` (`ai`, `semantic`, `assistant`, `orders.decide`, `orders.write`,
`orders.read`), never by
provider alone, so a misconfiguration in one task's own settings cannot suspend another task that
happens to share a provider name. A provider outage suspends the breaker and the
queue resumes when the provider answers again; nothing switches provider or model in response —
that is the operator's decision. What suspends rather than retries or fails: a missing or rejected
key, an exhausted Anthropic credit balance (HTTP 402, a `billing_error` body, or the 400 "credit
balance is too low" — the SDK has no exception class for any of them, so
`core/structured_llm.py`'s `exhaustion_reason` reads status and body) and a spent Infomaniak token
allowance (a 429 whose body says `maximum_token_reached`, which no backoff clears). The job is
released untouched and retried, and one caller per five minutes is let through the suspended
breaker to test whether it has been fixed (`ModelGateway.structured_call`); a refusal by the model
fails the job at once with `refusal` as its error. `GET /api/settings/providers` lists the keys and
every task breaker, and a breaker that stays suspended past `providers.suspended_alert_after_seconds`
raises one `provider_unavailable` alert (`alerts/provider_health.py`, system channel, no account)
that resolves when the provider answers again. A breaker's reason and a job's `error_class` are
short codes, since nobody's key could seal a provider's own words there; those are kept sealed in
the job's `last_error`. A provider that is not reached or answers 5xx uses up a run's attempts within
minutes, so a run that failed for that reason alone gets new ones every hour for three days. The
same reconciliation pass releases waiting runs whose message has no embedding to wait for.

A run can therefore be late, and so can one made up for after its person agreed to a provider. It
carries the folder its message arrived in, or the one a rule of the same run moved it to
(`pipeline_runs.folder_id`). A message found anywhere else was filed by somebody: the verdict is
recorded, orders, tags and webhooks go on, and nothing moves, deletes or marks the message.

Never on an update, either way. A stage reacting to a folder-move update could loop on its own
writes: PostIMAP's `origin` field distinguishes its own sync writes from this application's, but
not the pipeline's own write from a user's a moment later, so a move-triggered stage acting on a
message its own move-to-junk effect just relocated is one edit away from acting on itself again. A
folder move is handled by a separate, stateless listener instead (`spam/feedback.py`): it records
a correction only when the move contradicts the message's *current* verdict, which is something
the classifier can never do to what it just wrote, and excludes moving spam to Trash — deleting
mail already agreed to be spam is the ordinary use of a junk folder, not a correction.

### Never classifying the same message twice

Sending every message to a language model would be expensive and, on a first sync, absurd — a
new account against an existing mailbox would classify years of history as if it had all just
arrived.

Layered gates prevent it:

- **Backfill suppression.** During a folder's first full sync PostIMAP suppresses per-message
  events entirely and emits one completion event instead. Historical mail never reaches the
  pipeline as a live arrival at all.
- **A durable verdict record.** Verdicts are keyed by the account and a `msg_key` under a unique
  index — the message's RFC `Message-ID` header when it has one, otherwise a hash of its envelope
  (sender, subject, receipt time, size). Either form is stable across resyncs, so a folder that is
  fully resynchronised — after a UIDVALIDITY change, say, where rows are recreated with new
  identifiers — cannot trigger reclassification, including for messages with no header at all. The
  index also constrains the sender: a message forging the `Message-ID` of one already verdicted
  does not inherit that verdict, it gets its own. `classify` checks this before ever calling a
  model.
- **Folder, draft and account scope.** A message in Sent/Drafts/Trash/Junk/Archive/All Mail, or
  a draft, never enters the queue; `classify` additionally skips an account with spam detection
  disabled.

Backfill suppression only applies to a folder's *first* sync, so events from a later resync are
indistinguishable from new mail — the verdict record is what tells them apart there. A `classify`
stage instance is also structurally ineligible for anything but a live-origin run, which matters
once a deliberate historical reprocessing pass exists: a property of the stage type, not a
parameter a sweep request could get wrong.

## The semantic layer

`message_embeddings` (`embeddings/`) holds one sealed vector per message — subject, sender and the
first `content_chars` of the body, HTML-stripped when there is no plain-text body, envelope-only
when PostIMAP never fetched a body at all. It is keyed on the same `(account_id, msg_key)` identity
as `verdicts`, for the same reason: `messages.id` does not survive a UIDVALIDITY resync, and a
vector keyed on it would be silently orphaned.

The table is also its own work queue — `status`/`attempts`/`claimed_by`/`lease_expires_at` are the
generic engine in `queue/` (see its own module docstrings), parameterised by table rather than by
what it queues. Filling it is a backfill sweep: a self-advancing set-difference batch —
"messages missing a current-model embedding, `LIMIT n`" — run repeatedly rather than a cursor walk.
Inserting a row makes the message stop matching, so the query needs no persisted position, resumes
correctly after a crash, and is immune to a resync recreating message ids underneath it. `model` is
part of a row's identity, not a separate column to keep in sync — changing it in the `semantic`
settings category makes coverage for the new model start at zero rather than mixing two vector
spaces; old rows are kept, not deleted, until the new coverage completes.

A row that exhausts its quick attempts is `failed`, not final: the same reconciler tick puts a
failed row back in the queue after a wait that doubles each round (`semantic.failed_retry_*`), so
a provider outage that outlasts the quick attempts heals by itself. After the last round the next
failure makes it `skipped`, its `last_error` kept as the reason; `skipped` is not counted as
failed and still counts as tried for the cutover; after `semantic.failed_retry_skipped_revive_seconds` (a week) it gets a fresh set of rounds, so a cause fixed since needs no manual refill. A row whose message no longer exists is skipped
at once and stays so. The admin's Fill missing now revives failed and skipped rows with their rounds reset.

A model change alone would leave search reading an empty-to-partial vector space for however long
the backfill takes, which for a real mailbox is not a moment a client should ever see. So
`semantic.model` (the target the backfill fills toward) and `semantic.active_model` (what search
and the classify stage's neighbour hints actually query) are two settings, not one: changing
`model` (or `provider`/`base_url` alongside it, moving to a different compatible server) freezes
whichever identity was previously active into `active_model`/`active_provider`/`active_base_url`
(`api/settings_api.py`'s `update_settings`), and the backfill reconciler advances them to match
once `EmbeddingRepository.cutover_readiness` says the new model is ready
(`embeddings/worker.py`'s `_maybe_cutover`) — `embeddings/provider.py`'s
`resolve_active_embedding_model`/`resolve_active_embedding_provider` are the one place either is
read from. Readiness is never "every message embedded" — a real mailbox always has a few that
permanently fail (no usable content, a provider refusal), so a check waiting for exact 100%
coverage would block forever. It asks instead whether every in-scope message has been *tried* at
least once (`EmbeddingStatus.outstanding == 0` — done, failed, or covered indirectly through a
shadowed sibling's row) and whether the new model's own reachable count is at least what the
active one already reaches; `GET /api/embeddings/status` reports the same predicate
(`cutover_ready`/`cutover_blocked_reason`), computed in the one place rather than twice. A
provider is itself a setting per AI task (`ai.provider`, `semantic.provider`, `assistant.provider`,
`orders.decide_provider`, `orders.write_provider`, `orders.read_provider`): `"openai"`, `"anthropic"` (not for embeddings),
`"custom"` (any OpenAI-compatible server, reached at that task's own `base_url` with one shared
credential per provider name, `settings/credentials.py`), or `"fake"`. Nothing is inherited from
`ai`: each task's provider, model, reasoning effort and token budget are its own, validated per
task (`settings/ai_validation.py`'s `validate_task_model`; Anthropic takes `low`..`max`, never
`none`). A custom server speaks chat completions only, not the Responses API
`structured_llm.py`'s `call_openai_structured` uses for real OpenAI — `call_chat_completions_structured`
is the separate request shape a custom provider needs instead.

Every provider response is billed, so each one is recorded as an `llm_usage` row as it arrives —
retries and malformed answers included — with its purpose (`verdict`, `assistant`,
`orders.decide`, `orders.write`, `orders.read`, `embedding`, `embedding.query`), who bills it (`anthropic`,
`openai`, `infomaniak` for a custom server at Infomaniak, else `custom`), the model and its tokens,
cache reads and writes as subsets of the input (`usage/tokens.py` reads each provider's own field
names). The two places a call leaves the process record it: `ModelGateway.structured_call`, for
every task's structured call, and `embeddings/provider.py`, for stored messages and search
queries. An advisory-locked pass (`usage/export.py`) pushes new rows to an Elasticsearch data
stream as `_bulk` creates with their own `_id`, so a resend answers 409 and counts as delivered;
it keeps its position in `usage_export_state`, stops at the first refused document, sends a row
only a minute after it was written (an id becomes visible at commit, not in id order), sends
nothing without `usage_export.elasticsearch_url` and the `elastic_usage` credential, and deletes rows past `usage_export.retention_days`.

Search (`POST /api/embeddings/search`, MCP `semantic_search_mail`, one function behind both:
`embeddings/service.py`) embeds the query text and takes the 400 nearest messages by cosine
similarity from the person's search file (next section). Raw scores mean little across queries,
so the pool is tiered by its own spread (`assign_tiers` in `embeddings/search.py`): a hit's
position between the median candidate and the third-best one decides tier 1, tier 2 or dropped,
and the result is ordered by tier, then newest first. A folder or time window narrows the pool
before tiering. Only the messages that land in a tier are loaded, through the narrow projection in
`database/projection.py` (no bodies, no raw source), which text search shares for its result rows.

The query is embedded with the model's query instruction (the setting
`semantic.query_instructions`, model name to text; stored messages are embedded bare) and its
vector is kept in a small in-process cache keyed by provider, endpoint, model, instruction and the
normalised text. A search never waits
out a provider's backoff: a rate limit is retried once after a second, and a second one, a
provider error, a timeout or a missing credential answers `503` with the detail
`semantic_unavailable`, on which clients keep their text results.

**Each person's search changes models on its own.** Their file holds vectors of one model. It moves
to a newly configured one when `cutover_readiness` holds for their own mail, so somebody who was
locked meanwhile goes on with the old one until theirs is ready. With
`search.prune_superseded_models` their old vectors are then deleted. The instance's `active_model`,
which says how to reach the provider before, follows once everybody is ready.

Semantic search complements the text search at `POST /api/search` rather than replacing it: text
search wins on a known sender or an exact phrase, semantic search on a half-remembered topic with
none of the same words. Both enforce `folder_ids` where the hits are picked rather than on the
answer, which would turn a scoped search into an unscoped one with a smaller page.

## Search files

The database cannot search, sort or compare sealed content. What needs that is kept again in one
file per person (`search/`, on `search.directory`): SQLite, encrypted as a whole with a key derived
from the person's own, its log included. It holds the words and vectors of their mail, archived
mail too, with the names of attached files, the people they have exchanged mail with, and their contact list. It holds no text that
could be shown: hits are message ids, and the web process loads their rows. A file is disposable. A
lost or damaged one, one of keys the person replaced, or one of another layout is made again from
the rows, newest mail first; no mail has to change for that, and vectors are read, not computed
again.

**One process writes, two read.** The writer (`search/writer.py`) runs at the lowest priority in a
process of its own, together with the embedding queue whose vectors it takes. The search processes
answer from files opened read-only (`search/lookup.py`), so neither a rebuild nor a long search
holds up a list. A search process loads nothing but the search area, so it answers soon after a
start, and the writer starts once the search processes listen. Each person has a home process; the other helps out when that one is busy.

**Two ways lead to a complete file.** PostIMAP's journal names what changed, and the position
reached moves in the transaction that indexed. Comparing the file with the rows finds what the
journal does not name: everything after a file was lost, what a first sync or a deleted folder
brought, archived mail (a trigger on `glacier_messages` says so), and vectors. It runs when a
person's keys arrive, after such an event and once an hour. What is missing is read newest first, a
batch per person in turn. So a writer can be killed anywhere and goes on.

**An answer says when it may be incomplete.** Each one names the journal positions it was given at.
The web process compares them with the journal itself (`search/client.py`) and sets `catching_up`
when a line has waited for more than a few seconds, a file is still being filled, a first sync is
running, or there is no file. That does not depend on the writer being alive. A question about
contacts waits up to a second for the asker's own last change.

**Order of hits** (`search/words.py`): matches in the subject, then the sender, then the recipients,
then the text, whole words before beginnings of longer ones, each newest first. Mail that has what
was typed only inside a longer word, like "Rechnung" in "Stromrechnung", comes after those. When
nothing matches, the words of subjects and senders a slip or two away are looked up. Row numbers
sort by date, so no hit has to be looked up for its order.

**Words inside longer ones.** The word index only knows how words begin. Beside it the file keeps
every distinct word once (`spelling`), which is small next to the mail: a search reads through that
list and asks the index for the beginnings that end with what was typed (`_longer` in
`search/words.py`). It does so from four letters on; shorter pieces are in most mail. An address may
begin in the middle of a name, if three letters of that are left.

**Vectors** are stored with one signed byte per dimension. A pass over their sign bits picks a
thousand candidates, which are then compared exactly.

**Merging** the word index waits until nothing else is left, goes in small steps and rests after
each: it would otherwise push other people's files out of the disk cache.

## Orders

The orders register (`orders/`, tables `orders`/`order_mails`/`order_facts`/`order_documents`/
`order_files`/`order_jobs`) bundles every mail about one purchase, ticket or booking into one entry
with an AI-written title and summary, across every account that has the feature switched on
(`account_prefs.orders_enabled`).

**An order belongs to one user.** The worker stamps `orders.user_id` with the owner of the mail's
account, and an uploaded file carries its uploader in `order_files.user_id`. Candidate retrieval
(`orders/candidates.py`), the thread and number lookups (`orders/lookup.py`) and number ownership
(`orders/repository.py`) read only that user's orders, so two people's mail about one purchase
makes two orders, each holding the number. The routes act for the caller alone — another user's
order, file or account answers `404` (`403` for the account `catch-up` names) — and `order.updated`
goes on the owner's ring key. The first filter patterns and the language are the owner's
(`SettingsService.get_for_user`, handed to stages by the pipeline runner), and the hourly close
judges each user's open orders by their own `auto_close_*`. The advisory lock stays one global key.

**What rests sealed.** Everything an order says is sealed with its person's key: what a list row
shows (`orders.headline`), the summary, each fact, each mail's subject and sender
(`order_mails.snapshot`), document names, text and barcodes, and added files. Ids, dates, counts,
kind and state stay readable, so lists are filtered, sorted and paged in SQL. An order number is
found by equality through its hash (`order_facts.value_hash`); finding one inside a mail's text
opens that person's facts and compares them in memory.

**Kind, event date and activity.** `orders.kind` is `ticket` (somewhere to be on a date), `order`
(goods or a one-off service handed over) or `other` (subscriptions, claims, service cases), written
by the write call and overridable by a person (`kind_set_by`, the same pattern as `open_set_by`: a
person's choice is never overwritten). `event_start`/`event_end` are the write call's dates for a
ticket. The list's timeline date is computed once, server side (`api/orders.py`'s `TIMELINE_DATE`):
the event start, else the UTC date of the entry's first activity. Activity (`first_activity_at`/
`last_activity_at`) covers mails and files, where `mail_count` and `first/last_mail_at` count mails
only; candidate windows, number ownership and the automatic close read the activity pair, and an
entry is empty only with no mail and no file.

**Key facts, documents and files.** `order_facts` holds an entry's typed facts. The five identifier
kinds (order, booking, ticket, invoice and tracking numbers) carry `value_norm`, are what candidate
retrieval matches mail text against, and only ever accumulate; the other kinds are display facts a
write replaces wholesale, and a `code` fact points at one decoded barcode of an `order_documents`
row. A tracking link is never stored: `orders/carriers.py` builds it at read time from the fact's
carrier and number. `order_documents` rows are keyed by `(account_id, msg_key, attachment_id)` for a
mail attachment (the attachment id is a join hint only) or by `file_id` for a file, and hold the
extracted text and barcodes — never the bytes, which stay in PostIMAP or in `order_files`. They
follow their mail on detach, move and merge, and go with it on account deletion.

**The pipeline stage only enqueues; it never calls a model.** `pipeline/stages/orders.py` checks
the switch, the spam verdict, the two bypass rules (a mail whose thread already belongs to an
order, or whose text carries a number an order of the last year holds) and the first filter
(`orders/filter.py`, patterns in `settings.orders.filter`), then returns an `EnqueueOrder` effect
that inserts an `order_jobs` row — nothing more. Two reasons: a burst of mail from one sender runs
through the pipeline concurrently, and two workers deciding at once could each see no matching
order and each open one; and a model call inside the stage would delay the new-mail alert waiting
on the pipeline run for a decision the alert does not need.

**One worker, one advisory lock, so "never split" holds by construction.** `orders/worker.py`
registers the `orders` queue at concurrency 1, and every job additionally opens with `SELECT
pg_advisory_xact_lock` before its reads, its model call and its writes — held for the whole job,
not merely the write. That is what keeps two mails of one purchase from ever landing in two
different orders even if concurrency is later raised or a second replica runs; concurrency 1 alone
would not survive either of those. That transaction writes nothing until the last model call has
answered, because a transaction that has written holds up every journal reader; what a write job
reads out of attachments beforehand is committed on a session of its own.

**Decide, then write, as two separate model calls.** A single call that both filed a mail and
rewrote the order's text let the summary decay: a later mail's answer routinely dropped a fact
only an earlier mail's own text had stated, because the model was reconstructing the whole entry
from a shrinking transcript rather than from what it already knew. Deciding (`orders/prompts.py`'s
decide prompt, `orders/candidates.py`'s ranked list of existing orders) and writing (the same
module's write prompt, from the order's own mails, oldest first, with the entry's current text
handed back in) are two calls, and the second is also what a manual rewrite and a correction reuse.
Each is its own model task (`orders/model_calls.py`): `orders.decide_*` and `orders.write_*` name a
provider, model, reasoning effort and token budget apiece, so matching can stay on a private
provider while the write call runs on Claude. The queue reports the write task's breaker; an
account cannot be switched on until both tasks have a model. A third, optional task,
`orders.read_*`, transcribes images OCR could not read (*Reading attachments* below).

**A decide call that reports no identifiers is not trusted blindly.** A small model
measurably misses a number that is plainly present in the body more often than it misses the
decision itself — a carrier notice's own tracking number, most commonly, since nothing else in the
mail names it. When the model's own `identifiers` answer comes back empty, `orders/worker.py`
deterministically rescans the mail's subject and raw body for the same order/tracking/booking/
invoice labels `orders/filter.py`'s first pass already looks for and takes the identifier-shaped
token that follows one (`orders/candidates.py`'s `extract_labeled_identifiers`) — never overriding
an answer the model did give, only filling in one it gave nothing for, so a later mail carrying the
same number still finds the order rather than opening a duplicate. The attachments' text is always
rescanned, whatever the model answered: a carrier's number that only a shop's shipping PDF names is
what the carrier's own mail is matched on later.

**A shipment number inside a link target is made visible.** Some carrier templates ship an unfilled
merge field as the link text and put the real number only in the link's query string, so after link
targets are dropped the model reads a placeholder and no number — and every pickup notice from that
carrier then looks like the same shipment. `orders/content.py`'s `prepare_body` renders such a number
into the text it hands the filter and both model calls, and `extract_labeled_identifiers` stores it as
a tracking number even when the model reports none (the parameter names are one constant in
`orders/candidates.py`). The decide prompt adds that a carrier notice whose tracking number differs
from the ones a candidate holds is a different shipment.

**Sealing takes an order out of the agent's world.** A sealed order (`orders.is_sealed`) is never a
candidate, never makes a mail "known" by thread or number (`orders/lookup.py`), never captures a
sent-folder follow-up (`orders/intake.py`) and does not own its numbers, so a new order can claim
them. All of those apply the one predicate `ACCEPTS_MAIL` in `orders/candidates.py`. A sealed order
stays listed and editable, and sealing does not change open or closed.

**Who decided open or closed.** `orders.open_set_by` is `ai` (the write call), `user` (a person's
PATCH) or `auto` (the automatic close). The write call changes `is_open` only while it is `ai`, and a
new mail attached by the worker hands the decision back to the model. A person's reopen is therefore
never auto-closed until the next mail.

**Automatic close.** The write call also gives `expected_until`, its best estimate of when the order
is naturally over (an event, a trip's last day, a pickup deadline, about a week after a parcel
shipped). An hourly pass for each unlocked person (`orders/auto_close.py`, advisory-locked, taking the worker's own lock
while it updates) closes an open, model-owned, written, non-stale order `settings.orders.auto_close_grace_days`
after the later of that date and its last mail, or, when the model gave no date,
`settings.orders.auto_close_days` after its last mail, and announces it like any other order change.
`auto_close_days = 0` turns the whole sweep off.

**Deleting an order leaves nothing naming it.** `repository.delete_order` (also used for a merge's
source and an order left empty by a detach) removes the order's write jobs and clears the order
pointer on the mail jobs that bundled its mails. The mail job rows stay — they are the never-twice
gate — so a deleted order's mails are not re-bundled.

**The list filter runs over opened rows.** `POST /api/orders/list` with `q` opens the person's own orders and
keeps those where every token of the query (`orders/matching.py`) is found in the merchant, subject,
status or summary, literally or by trigram word similarity as `pg_trgm` measures it. The query
never reaches the database.

**Membership is `(account_id, msg_key)`, never `messages.id`** — the same durable identity
`verdicts` and `message_embeddings` use, for the same reason: a UIDVALIDITY resync or a move made
by another IMAP client replaces the row id, and an order keyed on it would silently lose the mail.
`order_mails` carries no foreign key onto any PostIMAP-owned table, consistent with every other
MailVerdict-owned table (see below) — and, unusually, none onto `orders` from `order_jobs` either:
a job row is also the durable "was this mail ever processed" record (`uq_order_jobs_mail`), so it
must survive its order being deleted.

**What survives a mail leaving.** The detail endpoint resolves each mail afresh on every read
(`orders/locate.py`), the same tie-break `api/mails.py`'s `locate_message` uses — a mail moved by
another client is a different row sharing only the Message-ID header, and a purged or expunged
mail resolves to "gone": the order keeps its snapshot (subject, sender, date, taken at attach
time), summary and facts, shown dimmed and unopenable, until a person deletes the order itself.

### Reading attachments

`orders/extract/` turns an attachment into text a model can read, with no model involved:
`extract_bytes(data, content_type, filename, limits)` returns an `ExtractedDocument` (text,
barcodes, `method`, page count), and an unreadable file comes back as method `failed` with the
reason rather than raising. The reader is chosen by content first and labels second.

- **PDF** (`pdf.py`): the text layer through PDFium. A page with fewer than 50 text characters is
  rendered and read by Tesseract (`ocr.py`, a subprocess with its own time limit; a page that reads
  poorly is retried turned 180 degrees). HTML mail is never rendered or OCR'd, since its content is
  text.
- **Barcodes** (`barcodes.py`): zxing-cpp decodes QR, Aztec (Deutsche Bahn tickets), Data Matrix,
  PDF417 and the 1D formats from the leading pages' renders, from image attachments and from
  inline graphics of at least 100 px. The exact payload bytes are kept (a ticket's Aztec is
  binary), with the page, the box in page points and a PNG crop. Each code appears in the text as a
  marker (`[code b1 QR "5471205382"]`, or `[code b1 Aztec 334 bytes]` for a binary or long
  payload) at its reading-order position: before the line of the first glyph that follows it.
  A stored payload can be re-encoded as an image (`render_code`).
- **Images** (`images.py`): barcodes always, OCR when the image is large enough to be a document.
  An OCR'd image also yields a JPEG copy of at most `extraction.vision_max_side`.
  `orders/documents.py` hands it to the `orders.read` model task when the OCR mean word confidence
  is below the setting `orders.read_below_confidence` (a photographed ticket, light print on dark
  with a table behind it, scores 30 to 45; 100 reads every image), and the word-for-word
  transcription replaces the OCR text before decide, write or storage see the document, the code
  markers kept after it. Without a read model, or when the call fails, the OCR text stands and a
  warning is logged. The read task sees every image decide sees, which is what its provider is
  chosen by.
- **Other types**: `.pkpass` (the pass's fields and its declared barcodes), `.ics` (one block per
  event), UBL and CII e-invoices (issuer, number, dates, totals, IBAN), HTML attachments, text.
- **Budgets** (`truncate.py`): a body or document is kept whole up to 12,000 characters, then its
  first 8,000 and last 4,000 around an omission marker; terms and conditions get 2,000 and 1,000.
  The tail is kept because totals, ticket codes and bank details end documents.
- **Isolation** (`pool.py`): PDFium and Tesseract parse untrusted files, so documents are read in
  one spawned child process with a time budget (`extraction.timeout_seconds`). A document that
  outruns it or kills the child is recorded as `failed` (`timeout` or `crash`), the child is killed
  and the pool starts a new one. Importing `orders.extract` stays light; the heavy libraries load
  only in the child.

Mail bodies take a different, lighter path: `orders/content.py`'s `prepare_body` uses the plain part
unless it is a stub, a dump of HTML source, or the HTML part carries at least twice its text plus
300 characters, and converts HTML (`html_text.py`) with table rows as `label | value` and link
targets kept.

### Documents in the pipeline

**A mail job reads the mail's attachments before it decides.** The worker reads each attachment
(at most twelve) in the extraction pool (`orders/documents.py`), so the number search sees the
attachments' whole text beside the body, and the decide prompt shows the model an excerpt of up to
six (the first 2,000 and last 1,000 characters of each, as `<attachment>` blocks inside the
`<new_mail>`). The result is stored (`order_documents`) only when the mail joins an order, together
with a `code` fact for every barcode found. Only an order mail is ever read: a mail the first
filter or the decide call turns down costs no extraction.

**A write job first makes every document current.** For each mail of the order that still exists,
an attachment with no stored document, or one read by an older `EXTRACTOR_VERSION`, is read now; a
stored document whose attachment id changed in a resync is matched by name, type and size and kept.
That is what lets rewriting an order written before documents existed repair it, and a mail that is
gone keeps the documents it left. The prompt then shows each mail with its documents' stored text
and the files added by hand, numbered across the whole prompt, with each code marker rewritten to
its document's number (`[code d2:b1 ...]`) so the model can reference a code as `d2:b1`. Over
120,000 characters the middle mails drop first, taking their documents with them.

**What the write call stores.** `kind`, `event_start`/`event_end` and at most twelve typed facts,
each with a label and a value as the source writes it. Identifier facts are added or relabelled,
never removed; display facts (`date`, `time`, `amount`, `place`, `seat`, `person`, `link`, `other`)
are replaced wholesale, except those a person typed; a `code` fact takes the model's label and is
tied to its barcode by `code_ref`. Every barcode of the order's documents has a code fact whether
or not the model named it (source `code`), and one whose barcode is gone is deleted. A person's
`kind` is never overwritten. The facts are put in the model's order.

**Files added by hand** (`orders/files.py`, `POST /api/orders/files`). The bytes go to `order_files`
and a `file` job to the orders queue, which reads the file like an attachment and places it: into
the entry named at upload, else through a decide call that offers the candidates and "new" but never
"none" — adding the file was the decision. It then joins the same flow as a mail: identifiers,
code facts, a write job. Any type is accepted: what no reader knows is stored and listed with
method `none`. An entry made only of files is an ordinary entry — it is written, found by its
numbers, closed automatically and deleted when its last file goes. Limits are the `order_files`
section of `config/config.yaml`; the size limit is enforced while the upload is read, the per-entry
limits only for a file added to a named entry (a file the model places is not counted). A file the
queue fails on is marked `failed` and deleted `order_files.failed_retention_days` after it was added
by an hourly pass (`orders/file_prune.py`); until then one added to an entry is listed there as a
document of method `failed`, one added without an entry shows at its status route only.

An entry whose text cannot be written for good (the write job fails) is not left unlisted: a
never-written entry gets a placeholder text named after its first file or mail, a written one keeps
its text and stops being marked stale. A rewrite reads every mail of the entry again where it is now
— a mail that moved into the glacier is read from `glacier_messages` — and reads again documents an
older extractor made or whose read failed (except those over the size limit).

**A code is drawn on request, never stored as an image.** `GET /api/orders/{id}/codes/{fact_id}.png`
encodes the stored payload again with zxing-cpp's writer (the one place the API process loads
it; nothing is parsed there), falling back to the crop taken from the document for a format with no
writer.

### Neighbour hints, and why the classifier's own verdicts never feed them

Mail is repetitive — the same sender, the same template, month after month — so a new message's
nearest neighbours are dominated by near-identical past mail. If the classifier's own verdicts
were part of that neighbour pool, a wrong first verdict for a sender would become permanent: every
later near-identical message would see that verdict as a neighbour, agree with it, and become
another neighbour agreeing with it — indistinguishable, from the outside, from the model actually
being right. `pipeline/neighbors.py`'s `NeighborService` closes this by construction: its pool is
exactly two kinds of *human*-originated evidence — an explicit user correction
(`verdicts.source = 'user_feedback'`), or the folder a message currently sits in — and never a
`source = 'ai'` or `'rule'` row. Folder placement is asymmetric evidence rather than a second kind
of verdict: Junk membership is a strong spam signal, but sitting in the inbox is weak evidence of
not-spam (the message may simply not have been dealt with yet), and the prompt states both
directions explicitly rather than collapsing them into one label. Always on, with no setting able
to turn it off — a person's own rulings are always what the model reads before judging the next
message; there is no near-duplicate short-circuit either, since even a very close match stays a
hint for the model to weigh, never a reason to skip classifying.

## Sending mail

MailVerdict does not open an SMTP connection. Sending is an insert into an outbox table with
structured fields; PostIMAP composes the message once, transmits it, and appends those same bytes
to the Sent folder, so the stored copy can never differ from what was actually sent. A draft uses
the same mechanism with the send step skipped.

The From line is the identity's address with its display name (`api/identities.py`'s
`from_line`), the name quoted where it needs to be and never encoded here: PostIMAP's composer
encodes the header itself. Every mail account is created with a default identity
(`accounts/provision.py`) -- its address, under the name the owner's other addresses use -- so no
path leaves an account sending as a bare sign-in name unless it has no address to send as.

The appended copy returns through the normal inbound sync, which means a sent message appears in
Sent on the next sync of that folder rather than instantly. The interface therefore reflects the
outbox row's status — which *is* evented — instead of waiting for the message to come back.

Editing a saved draft, or sending one, is the same insert with `replaces_message_id` set to the
draft's `messages.id`. PostIMAP appends the replacement first and only then removes the message it
names, so the two briefly coexist in Drafts; the composer renders from its own state rather than
by re-reading the mailbox, which is what makes that gap invisible.

Inserting an outbox row is itself the instruction to send, and nothing on PostIMAP's side notices
two rows carrying the same message. So sending once is MailVerdict's guarantee to make, and the
server makes it rather than trusting the browser: each composed message carries an idempotency key
that a repeated request is collapsed onto, and a draft already on its way out cannot be sent a
second time. The composer's own guards are what keep the button from being pressed twice; the
server's are what hold when those fail. A person can go on writing after a send whose answer was
lost, so the request that repeats it may carry another text. It creates nothing either: the
submission keeps a fingerprint of what the first one asked for (sender, recipients, subject, text,
files), and the answer's `repeated` says `same` or `different`. A client told `different` keeps the
text and says that an earlier version went out; only a person's next Send, under a new key, makes a
second message.

Finished outgoing mail does not stay twice. PostIMAP empties an outbox row
`retention.clear_outbox_after_days` after it was sent or given up and keeps the row itself, so a
repeated request, a restore from the archive and an answered invitation can always read what became
of it; one whose notification nobody acknowledged keeps its text. A send taken back with Undo is
deleted after `outbox.keep_taken_back_days`, and a request repeating its key gets `409`.

What a person writes is kept in the browser from the first second (`ui/src/lib/unsent-mail.ts`):
one entry per composer, under an id of its own, where everything else of the person is kept
(`personStorage()`), with its files in the browser's own database, which a visit does not use. An
entry goes only when the server has answered a send or a draft, or the person deletes it, so a send
whose answer was lost is sent again under its idempotency key and stays one message. A composer holds
a Web Lock on its entry, which keeps two tabs from writing over each other. A message PostIMAP gave
up is handed out by `GET /api/outbox/{id}`, as long as PostIMAP holds its text, and becomes such an entry when it is opened; the
notification about it is acknowledged once it was sent or saved. Forms that are saved in one go keep
theirs through `useKeptForm` (`ui/src/components/common/kept-form.tsx`), never a password.

A message can also simply stop on its way out -- an outbox row PostIMAP never picks up fails
nothing, so it produces no notification either. A periodic pass raises an alert, once, for anything
waiting there longer than `outbox.stalled_alert_after_seconds`. An AI provider whose breaker stays
suspended raises its own alert the same way, after `providers.suspended_alert_after_seconds`.

## Notifications

A write to a column the contract grants is accepted immediately and reaches the mail server
afterwards; between those two moments it can fail permanently — the folder is gone, the
credential stopped working, the server rejects the flag, an SMTP send never leaves. PostIMAP
writes a durable `sync_notifications` row for every such failure, mirrored read-only as
`SyncNotification` (`database/models.py`), covering a failed sync operation and a failed send
alike. `acknowledged_at` is the only column a consumer writes; everything else is PostIMAP's own
account of what it attempted and why it gave up.

The row's insert fires a `notification` event on `postimap_events`, which the listener forwards
as `notification.new` over SSE so a client refreshes rather than polls. `reverted_at` records
whether PostIMAP has since put the mirror right for that one operation — re-reading a message's
flags after a failed flag change, restoring `folder_id`/`imap_uid` after a failed move, and so
on. A row with `reverted_at` still NULL is one where the value written through this application
may still be sitting in the column looking applied, when the server never actually received it.

Available from PostIMAP `service_version` 1.3.0 onward, gated in `postimap/contract.py` the same
way folder CRUD is.

## Alerts and push notifications

An alert is something meant to interrupt the reader on their device, distinct from a notification
(above), which is PostIMAP's own record of a write that failed. Alerts are created for new mail and
for a send stuck on its way out (`outbox/stalled.py`). `dedupe_key`'s unique index — embedding `msg_key` rather than
`messages.id`, since a UIDVALIDITY resync replaces every id in a folder — is the entire
fires-exactly-once mechanism, the same `ON CONFLICT DO NOTHING` discipline `Verdict` and
`CalendarIntake` already use, whether the row lands delivered immediately or staged. `alert.new` on
the SSE ring is what lets an open page raise a browser notification and refresh its own list
without polling.

Every alert is one user's. One about an account's mail, a send, a webhook or the glacier carries
its account's owner in `user_id`, stamped from `account_owners` by the statement that writes it;
one about the instance itself
(`provider_unavailable`, `account_unowned`) has neither account nor user and is the admins'; an
`access_key_refused` alert is its key's user's, about no account, and so is an
`assistant_waiting` alert (`alerts/assistant_waiting.py`), raised when a chat's status turns
`waiting` and dismissed when it turns to anything else -- `assistant/store.py`'s `chat_write`
sees every such change -- or when the chat is deleted; its chat id is its `object_id`. An
alert of an account with no owner reaches nobody, so `alerts/ownerless.py` raises an
`account_unowned` alert once for every mail or DAV account without an owner -- one created
directly in PostIMAP, say -- naming its id, and dismisses it once the account has an
owner or is gone. An alert of the instance holds no text, since nobody's key could seal it:
`alerts/instance_text.py` makes the words from its `kind` and `code` whenever it is shown. `alerts/audience.py` names that audience the way the event stream
names its keys, and every path addresses it the same way: the list, counts, lookup and dismissal
read only the caller's alerts (`alert_visible_to`), `alert.new` and `alert.dismissed` go on the
owner's key, and a push goes only to the owner's devices.

One row is both the dispatch queue a periodic pass claims from and, once delivered, the durable
record a bell reads back — `delivered_at` distinguishes the two states, and `idx_alerts_due` is
what that pass's claim query scans. A message no `pipeline_runs` row will ever exist for --
arriving directly into a folder the pipeline never runs against (Sent, Drafts, Trash, Junk,
Archive, All Mail, or one switched off by `folder_prefs.pipeline_enabled`; `pipeline/scope.py`), a folder
whose first sync has not ended, or mail that was here before --
is delivered at insert: `pipeline/enqueue.py`'s `is_live_pipeline_possible` re-derives the whole
eligibility predicate the pipeline's own live-arrival enqueue checks, not merely the folder's
role, so waiting for a run that can never exist means waiting out the bound every time. Anything
else is inserted with `delivered_at` left `NULL` and
`folder_id` holding the arrival folder as a placeholder only; `alerts/dispatch.py`'s periodic pass
delivers it once that message's pipeline run reaches a terminal status, once the message can no
longer reach one, or once a bounded wait (the owner's `settings.mail.notify_wait_seconds`) expires, overwriting
`folder_id` with wherever the message actually is by then. That is what keeps a message a rule
files elsewhere from announcing itself against the folder it merely arrived in.

New mail is read from PostIMAP's journal (`alerts/background.py`), so mail that came while the server
was down or its person locked is announced afterwards; where lines of the journal are gone, the
reader compares with the tables by when the mail itself arrived (`arrivals_since`). What arrived
more than half an hour before is not announced one by one: `alerts/summary.py` makes it one line per
account ("12 new messages", kind `mail_summary`), sent once no more is coming, raised when more
turns up, and dismissed with the last unread mail it stands for. "Arrived" is always
`messages.arrived_at`, when the mail server took the mail, never `received_at`, the date its sender
wrote: a mail held back on its way, or written long before it was sent, is new when it comes. Each of those mails keeps its row
as a record (`mail_in_summary`) that is shown nowhere and keeps it from being announced again. Old
mail another client moved is known by its `msg_key` and announces nothing.

A mail alert resolves itself once its mail is read, by any path — `alerts/resolve.py` holds the one
predicate: the alert's own message row, or a live row in the same account with the same `msg_key`
(Message-ID and sender), is read, or no live row of that mail is left at all (deleted or moved away unread, or the alert's row purged). No live row counts only once the newest expunged copy is older than `alerts.no_live_copy_grace_seconds`, because the key half is what follows a move made in another client, which PostIMAP
mirrors as an expunge plus a fresh row, each on its own folder's sync. It is checked on every message insert and read-state
event, before an immediate alert is announced, before a staged one is delivered, and by the
periodic read-state pass below as the net for a lost event. What a badge counts is decided in one
place too, server-side in `alerts/badge.py`, all of it the device user's own: system notifications
always — a failed write on any of their accounts, inactive ones included, and every alert kind that
is not new mail — and new-mail alerts only while their `settings.mail.bell_badge_counts_new_mail`
is on, scoped to the device's folders. The web
bell reads it from `GET /api/alerts/badge` and every native push carries it, so a phone asleep and a
browser open show the same number. `ui/src/lib/bell-badge.ts` decides which kinds the bell lists
under Mail and which under System.

Two alert kinds belong to the calendar: `reminder` (carrying `object_id` and `recurrence_id`)
and `invitation` (standing in for the mail alert of an invitation mail).
Both are kept out of the bell — never listed, counted in the badge or the unseen counts, or
cleared by a `dismiss-all` without a kind (`_OUT_OF_BELL_KINDS` in `database/repository.py`) —
while `POST /api/alerts/lookup` answers for them, because a phone withdraws every notification
the lookup does not report as live. Each reaches only a device that switched it on
(`push_subscriptions.reminders_enabled`, `invitations_enabled`): false on every device until its
app sets it, since the server knows no app version and an app that predates the kinds would show
them as unknown system alerts.

**Reminder alerts** come from `alerts/calendar_reminders.py`. For each person with a device that
takes reminders, the producer reads their events of the coming days through the events API itself
(`list_events` under their scope, so the expansion, `reminds` and the all-day zone are the API's)
and keeps one row per reminder firing in the next 48 hours: `dedupe_key` is `reminder:` plus the
reminder id of `calendar/reminders.py`, `deliver_at` its firing time. Because the id carries the
time, the rows follow the calendar by set difference: an id without a row is inserted (never one
more than a minute past), an undelivered row whose id no occurrence carries is deleted, a
delivered one is dismissed, and a delivered row is dismissed once its event is over (never sooner
than five minutes after it fired). A moved event therefore reminds again, also after the old time
fired. A person is brought up to date when a DAV object, calendar or account of theirs changes
(server.py's PostIMAP events), when a device of theirs turns reminders on or reports a zone, and
when a change or cancellation of one of their events arrives by mail to be confirmed
(`calendar/intake.py`), and on a sweep (`alerts.reminder_sweep_interval_seconds`), which also
notices a calendar's reminder switch, a spam verdict, a held cancellation's mail deleted and an
event's end; passes run under one advisory lock. When a change
touches an event with a reminder row, or a pending reminder goes, the person's phones get the
silent read-sync wake so they rebuild their own copies. A second timer
(`alerts.reminder_delivery_interval_seconds`) claims due rows (`idx_alerts_due`, `FOR UPDATE
SKIP LOCKED`), reads the occurrence again through `get_event` and delivers through the ordinary
path, or deletes the row unsent when the occurrence no longer carries that id or no longer
reminds, or when the push would already have expired (a server down over the reminder's time).
The push carries the occurrence and the firing beside the common keys
(`tests/fixtures/push_envelope_reminder_v1.json`) and lives until five minutes after the event's
start, at least five minutes and at most an hour (an hour for an all-day event); its title and
body are the event's title and its dated time and place in the person's zone, for a client that
cannot open it; for a change the organizer sent by mail that waits to be confirmed, the body
says so and the push carries `held_change`.

**Invitation alerts** come from `alerts/calendar_invitations.py`, and each is the mail alert of its
message in other words. It is raised when that mail alert is delivered (`alerts/dispatch.py`,
staged or not), so it waits for the pipeline the same way and names the folder the mail is in by
then; its row copies the mail alert's message, account, folder, owner and `url`, with
`dedupe_key` `invitation:<account id>:<msg_key>`. The folder filter, the mail channel's mute and
the read-state resolution (`alerts/resolve.py`) are therefore the mail alert's own. A device that
takes invitations is sent it instead of the mail alert (`list_for_alert` leaves such a device out
of a mail alert whose message raised one); every other device gets the mail alert as it would
without. What the mail is comes from its `calendar_intake` row (`imported`: a new invitation;
`pending_review`: a change or, after a `CANCEL`, a cancellation; `unlinked`: a new invitation in no
calendar; anything else, a guest's reply among them, raises none), and it is raised only while its
item waits in `open_invitations()` — not set aside, not from spam, answerable — and only for a
person with a device that takes invitations. Its overlap is `find_overlaps()`'s first. Besides its
mail being read, `settle_user` dismisses it once its item no longer waits (answered, applied, set
aside) and when a newer invitation alert about the same event replaces it; the reminder producer
runs that for a person whose calendar changed on the DAV side and, on its sweep, for everyone with
one open. The push carries the invitation beside the common keys
(`tests/fixtures/push_envelope_invitation_v1.json`) and lives as long as a mail alert's.

Reaching a device with no page open at all is Web Push, layered on top of the mail alert path
rather than replacing it: `push_subscriptions` (one row per browser, or per Android phone that
receives through a UnifiedPush helper app, which hands it a Web Push endpoint the same way;
each row carries that device's own preferences and the user who registered it last) and `vapid_keypair`, this server's
signing identity.
The keypair is generated the first time it is asked for rather than provisioned — nothing seeds
it, and no chart value or environment variable carries it — with the private key encrypted the
same way a provider API key is (`core/encryption.py`, gated on `ENCRYPTION_KEY` exactly like a
provider key); the public key is never stored, since it is cheap to re-derive from the private key
and doing so keeps the private key the pair's one source of truth. Sending is a fire-and-forget
background task off the postimap event listener (`push/send.py`, `pywebpush`): a 404 or 410 from
the push service is its own protocol-level unsubscribe signal and deletes the row, anything else
is stamped `failed_at` and left for the next alert to try again — an outbound push is never
awaited inline in the listener, which would delay every event still queued behind it.

The endpoint is a URL the browser or helper app chose, and the server POSTs to it from wherever it runs, so it
is held to public addresses (`push/endpoint_guard.py`): registration refuses one that is, or
resolves to, a loopback, private, link-local, unique-local or otherwise non-global address, and
the send connects through a connector that checks the address it is about to reach, for every
connection including redirects, so a name that resolves elsewhere later is refused too. A send
that cannot connect at all is a failure like any other: `failed_at`, and `502` from the test
route. Native push is not affected: its relays are `push.relay_urls`, configuration rather than
client input.

A phone app, iPhone or Android, is a second transport on the same table: a `push_subscriptions` row with
`transport = 'native'`, so every rule above — folder scope, staging, exactly-once, resolution —
applies to it unchanged. Only the app's publisher can sign pushes for the app, so a server never
talks to Apple or Google itself; it goes through a stateless push relay
([`push-relay`](https://github.com/frederikberg/push-relay/blob/main/docs/api.md)), which serves
several apps: every push names this one (`push.relay_app`), and the relay refuses a ticket a device
registered for another.

```
phone ──register──► relay ──ticket──► phone ──ticket + content key──► this server
this server ──sealed envelope + ticket──► relay ──► APNs or FCM ──► the app, which opens it
```

- **Registration.** The phone registers its device token (APNs on an iPhone, FCM on an Android
  phone with Google Play services) with the relay, which returns a sealed,
  expiring ticket only the relay can open. The phone hands that ticket and a content key it
  generated to this server (`POST /api/alerts/subscriptions/native`). The ticket is stored
  encrypted under `ENCRYPTION_KEY`, so that a locked person's phone can be woken (as a browser's
  push address is, `push/browser.py`), the content key with the person's key; neither is returned, and refreshed by the app at least daily.
- **Sending.** `push/send.py` branches per row: a browser gets Web Push, a phone gets an envelope
  (`push/envelope.py`) sealed with its content key, posted to its relay by `push/relay.py`. The
  envelope carries the alert, the badge of the device's user and the ids of their mail,
  `assistant_waiting`, `reminder` and `invitation` alerts resolved in the last day, then the
  reminder ids of the dismissed reminders among them, so the phone withdraws those banners and
  its own copies. A `reminder` or `invitation` id (and a reminder id) goes only to a device whose
  switch for that kind is on (`repository.withdrawn_kinds`): an app build that predates reminders
  cannot open an envelope whose `resolved` holds a reminder id. The relay forwards ciphertext; it never sees subject,
  sender or account. `401`/`410` from the relay delete the row, anything else stamps `failed_at`.
- **Waking.** `push/wake.py` wakes the devices of people whose keys are gone after everything
  restarted at once, in three steps (`docs/unlock.md`, *Wake pushes*), and `alerts/device_approvals.py`
  tells them of a device that asks to be let in.
- **Channels.** `muted_channels` (`mail`, `system`, see `push/channels.py`) is a per-device
  opt-out, filtered in `list_for_alert` alongside the folder scope. An `invitation` rides `mail`
  and takes the mail folder scope; a `reminder` rides no channel, only its own switch.
- **Time zone.** Every registration and `PATCH` can carry the device's IANA zone
  (`push_subscriptions.time_zone`); the one a user's devices changed to most recently
  (`PushSubscriptionRepository.latest_time_zone`) is the person's zone for all-day reminder times
  (`calendar/reminders.py`'s `zone_for`), ahead of a request's `tz`.
- **Clearing.** A phone learns that mail was read elsewhere three ways: on opening the app
  (`POST /api/alerts/lookup` for the notifications it still shows), in the `resolved` list of the
  next push, and through a silent push that `announce_alerts_dismissed` schedules to every phone of
  the alerts' owner, at most once per `push.read_sync_min_interval_seconds` for each owner;
  acknowledging a failed write (`api/notifications.py`) schedules the same push for the
  account's owner, since it lowers their badge too. The same
  tick sends every Web Push device of the owner that registered with `read_sync` (the Android app
  on a UnifiedPush helper app; never a browser, which may show a notice for a push that raises
  nothing) the message `{"type": "read-sync", "resolved": [alert ids]}`; the ids are the tags of
  the notifications it withdraws, chosen per device as for the envelope.
- **Opting out.** Only relays listed in `push.relay_urls` are registered against or sent to;
  an empty list turns native push off entirely.

## Read state in Archive and Trash

Mail in Trash, and in Archive unless `settings.mail.mark_read_on_file_to_archive_or_junk` is off,
is kept read however it got there (`filing/read_state.py`). The postimap event that lands a message
in a folder — an insert, or an update whose `changed` includes `folder_id` — is recognised in one
place, `filing/landing.py`, for anything else that needs to react to mail arriving somewhere. A
periodic, advisory-locked pass is the net under the event path. It cannot rely on an index of its
own on `messages` (DDL on a PostIMAP-owned table needs ownership), so it reads what exists: the
trigger-maintained `folders.unread_count` gates each folder, and otherwise the folder is read one
range of `imap_uid` values at a time, top first, where a message another client just moved in
lands. A range rather than "the next N live rows", because PostIMAP has two `(folder_id,
imap_uid)` indexes and the planner may use either — its unique constraint's index still holds
expunged rows, so a count of live rows through it would read every expunged row in between.

## Correspondents

The compose autocomplete offers, after the address book, people an account has exchanged mail
with (`correspondents/`). They are in the person's search file, noted as each message is indexed: a
Sent folder contributes recipients, any other folder its senders — except list and newsletter mail
(`List-Id`, `List-Unsubscribe`, `Precedence: bulk`, `Auto-Submitted`) and unanswerable addresses
(`noreply`, `mailer-daemon`) — and Drafts, Trash and Junk contribute nothing. A message counts once
wherever it is moved, still counts when it is deleted, and stops counting when it is filed as junk.
The caller's own addresses are left out when suggestions are read, so a newly added identity takes
effect at once.

## Folders

Creating a folder is an insert; IMAP has no parent concept, so the full path is built by joining
onto a parent folder's name with the account's own separator before the insert happens. Deleting
one sets `deleted_at`, which destroys every message in it on the server, irreversibly — refused
outright for INBOX rather than accepted and dead-lettered later. Both require a PostIMAP version
new enough to grant them, checked the same way account deletion is: a service-version comparison
at the call site, not the contract version, since granting a permission breaks nothing a consumer
already does.

**A folder's role is one answer** (`core/folder_roles.py`). The server flags roles
(`folders.special_use`, read-only); MailVerdict keeps an explicit one per folder in
`folder_prefs.special_use_override`, where `none` takes the server's role away. Every query reads
the effective role through that module (`effective_role()`, `EFFECTIVE_ROLE_SQL`), and every
write goes through `set_folder_role`, which gives the role to one folder and takes it from the
account's others in the same transaction, never from INBOX; a folder losing a role falls back to
its server's flag only where no other folder holds that one, and an undo (`restore_roles`) is
held to the same rule. Which folder an account's role resolves to (`role_folder`) prefers an
explicit role, then a server flag, then a well-known name among top-level folders without any
role (or folders directly under INBOX on a server that nests everything there; "Projects/Archive"
is never the archive), the oldest on a tie — so the buttons, the read-state pass, rules
and the pipeline all file into the same folder. The folder holding every mail (`all`, Gmail's All
Mail) is never the archive: keeping archived mail read or sweeping it to the glacier would reach
the inbox's own copies there. The Archive action alone falls back to it while an account has no
archive folder (`archive_target`), which is what archiving in Gmail's own apps does.

**Provider defaults** (`providers.py`) are set once per folder, on its insert and when its first
sync completes, and fill only what the user has not set: the `all` folder is named by the last
segment of its server name; on Gmail every folder holding copies (labels, Starred, Important)
stops running the pipeline and the semantic index, and Gmail's container and its own copies are
hidden. Gmail's own folders are recognised by sitting under `[Gmail]` or `[Google Mail]`, never by
their names, which follow the account's language.

## Glacier storage

A per-account glacier is a place a message can be moved to where it leaves the mail server for
good and lives on only in `glacier_messages`/`glacier_attachments` — MailVerdict-owned tables,
column-compatible with `messages`/`attachments`: every column of those two exists on their glacier
counterpart with the same name and type. That is what makes a read that must span both a
mechanical `UNION` built per query in SQLAlchemy, rather than a maintained parallel query or a
database `VIEW` — a view would create a dependency object on a PostIMAP-owned table that a later
migration of PostIMAP's own could not then alter without erroring "other objects depend on it",
from another repository, on someone else's deploy.

The glacier gets a synthetic UUID used everywhere a real `folder_id` is used
(`account_prefs.glacier_folder_id`), assigned once on first enable and kept across a disable.
Moving a message into or out of it is the ordinary `move` action naming that id as the target — no
new action verb — which is what lets the existing move picker, drag-and-drop and bulk move pick it
up with no code of their own once the glacier appears in a folder listing.

The write sequence (`glacier/operations.py`) is copy, verify, expunge, each its own committed
transaction: the copy and the hash comparison never load message bytes into Python, and the
expunge step re-checks the live message's account, Message-ID header, size and received date
against what was recorded at copy time in the same statement that expunges it — the identity guard
that makes it structurally impossible to remove anything but the exact message that was copied and
verified. A verify failure never expunges; a crash between any two steps leaves the row exactly
where the previous step left it, picked up by the next tick rather than needing a human.

A copy that is not finished is shown nowhere and never counts as the archived mail. The same move
asked for again makes it anew from the message as it is by then. A message filed in another folder
before its copy was finished stays there, and the copy is dropped. When the original is gone from
the server, the copy is all there is and is shown, also for a message that was deleted while its
move into the archive was still under way. Moving a message into the glacier it is already in is
answered as done.

The row that decides whether an expunge is destructive right now — a pending move elsewhere on the
account, an unacknowledged sync failure, the account itself not currently connected — is shared
between claiming new work and finishing work already claimed: a manual move left mid-flight (a
verify that did not pass first time) is progressed toward `glaciered` on every sweep tick regardless
of whether automatic sweeping is even configured for the account, so that guard has to apply there
too, not only to the batch of new candidates a tick considers.

**A removal is done when PostIMAP says so** (`messages.removed_at`), never by the time that has
passed. A row in `removing` waits as long as the request does: while the person is locked or the
server cannot be reached nothing is removed, and a copy counted as the only one would stand beside
the mail it came from. A refusal for good is a `sync_notifications` row naming this attempt, and
withdraws the copy once the live row is back.

Restore (`glacier/restore.py`) is the reverse: an IMAP APPEND of the stored bytes verbatim,
through a `kind="append"` outbox row rather than the ordinary send/draft recomposition, which
would lose the original Message-ID, DKIM signature and every received header. It needs a PostIMAP
capability gated the same way every other one in this codebase is
(`postimap.contract.supports_message_append`); against an older PostIMAP it answers unavailable
rather than falling back to some other mechanism, since none exists. Moving a message *in* is
refused by the same gate, naming the running PostIMAP's version — restore has to work before
removal is ever offered at all, so a deployment that cannot restore never gets the chance to
remove anything in the first place.

Listing, conversation threading, text search, semantic search and unified views all reach the
glacier the same way: scoped to exactly the glacier folder, they query `glacier_messages` alone;
scoped wider (an account-wide list, a unified view, a search over all of a user's accounts), they union it with
`messages` via `glacier/rows.py`'s column-compatible helpers, aliased back onto `Message` so every
predicate, cursor and `DISTINCT ON` thread grouping downstream reads one entity regardless of
which table a row actually came from — the same trick `database/repository.py`'s own text-search
candidate query already used for its `to_addrs` branch before the glacier existed. A request whose
scope cannot reach a glacier at all — a real folder alone, or an installation with the feature off
— never builds that union, so it costs nothing. A glaciered message's semantic-search embedding
carries no `message_id` hint at all (unlike a live message's, which is repointed on a UIDVALIDITY
resync) — it is looked up by the same durable `(account_id, msg_key)` identity the glacier row
itself uses, needing no hint to go stale in the first place.

An id a caller already holds — a browser tab open before a move, a saved link, a drafted reply —
keeps resolving after the message it names has moved between `messages` and `glacier_messages`:
every read that can be reached by id (detail, thread, location, raw source, an attachment, a
quote) falls through to `glacier/rows.py`'s `resolve_glacier_id`, which checks a glacier row's own
id as well as its `origin_message_id` — the join hint set at copy time and never changed
afterward for an ordinary glacier row. `database/msg_key.py`'s `resolve_by_msg_key` is the more
general form of the same idea, for a caller holding the durable `(account_id, msg_key)` identity
rather than a specific row id: it answers with whichever table currently holds the message, live
or glacier, or neither.

A restore that does not complete leaves the archived copy as it was. One PostIMAP gave up it
reports itself (`sync_notifications`); one it counts as sent although nothing appeared in the
folder only this server can see, and `fail_stale_restores` raises a `restore_lost` alert for it,
taken back should the message turn up after all.

A restored message's INTERNALDATE is `received_at`, not the original server's own recorded
INTERNALDATE value — a limit of the consumer contract, not something fixable locally. PostIMAP's
mirror keeps no separate INTERNALDATE column at all: `received_at` is derived once, at parse time,
from the header `Date`, falling back to the original INTERNALDATE only when that header is absent.
For the overwhelming majority of mail the two already agree, so the restored APPEND's date matches
what was there before; the two can only diverge for a message whose `Date` header was wrong or
missing, and even then only by however far the sender's clock or the server's own arrival stamp
drifted from it. Nothing upstream of the mirror preserves the true original value once it has been
folded into `received_at` this way, so no local change can recover it either.

## Threading

Conversations are grouped by a thread identifier that PostIMAP resolves from the `References` and
`In-Reply-To` headers when a message is stored, merging threads that turn out to be connected.
Replies sent from this application carry those headers, so the Sent copy joins the conversation it
belongs to when it syncs back.

There is no subject-based fallback. The raw headers remain on every row if one is ever wanted.

## Drawing a mail in light and dark

A mail is designed once, for a white page, and its dark view is derived from that design on the
server, so the web reader and both phone apps draw it the same way and none of them carries colour
logic or runs script in the mail view. `core/appearance.py` rewrites the body the reading routes
are about to return, after the sanitiser and the image policy (which decides which background
images are really there); `core/dark_colours.py` holds the colour map.

- **Every declared colour becomes `light-dark(written, counterpart)`.** The counterpart keeps the
  colour's hue and maps its contrast against white onto contrast against the dark canvas, so two
  colours readable together stay readable together without the server knowing which is the text.
  A text colour also becomes the inheritable variable `--mv-c`, so text inherited into a region
  resolves in that region's scheme.
- **Regions follow what each declaration block paints.** An opaque dark or vivid background, or an
  image covering the box, keeps the sender's colours (`color-scheme: var(--mv-island)`, light); an
  opaque light, pale background follows the reader's scheme (`var(--mv-flow)`); a background that
  paints nothing (transparent, translucent, `none`, an unresolved `var()`, or painted into the text)
  takes the scheme of whatever is beneath it (`inherit`), at the same priority as the declaration,
  so a losing rule's mark never decides.
- **What would let a sender steer the scheme is removed:** their `color-scheme`, any declaration
  naming the `--mv-*` properties, `all`, blend modes, `filter`, `-webkit-text-fill-color`, colours
  that cannot be converted to sRGB, the dark half of their own `light-dark()`, and every rule that
  applies only in dark mode. Only an image behind text can still look different in the two schemes.
- **Images get a light halo in the dark view.** A logo or headline drawn in dark ink on a
  transparent background would vanish on the darkened page; the server's stylesheet gives every
  image a `drop-shadow` that follows its shape, in a `light-dark()` colour that is transparent in
  the light view and in kept regions. Photos show it as a hairline edge; an image baked onto
  white stays a white box.
- **Legacy colour attributes** (`bgcolor`, `<font color>`) are written back as the `#rrggbb` they
  parse to and become zero-specificity rules selecting that canonical form; nothing the sender
  wrote reaches the server's stylesheet.
- **The sender's `<body>`**, which the sanitiser unwraps, becomes a `.mv-body` wrapper carrying its
  class, id, style and legacy colours; `body` and `html` selectors are rewritten to the wrappers.
- **A body that would cost too much** (the budget at the top of `core/appearance.py`, or a body or
  stored source longer than `appearance.max_body_chars` in `config/config.yaml`, which spares the
  parser time a huge one would need), or that the rewrite trips over, is served as written with
  `body_appearance: "plain"`. The rewrite runs off the event loop.

The client sets `--mv-flow: dark` or `light` on the element around the body: the web reader takes
it from the theme in CSS (`--mv-theme` in `globals.css`), so a theme change recolours an open mail
without rebuilding it, and a per-message choice sets it inline on the shadow host. Only the reading
routes adapt; the quote endpoint and everything that sends mail use the body as written.

## Calendars and contacts

CalDAV and CardDAV are mirrored the same way IMAP is: PostIMAP does the protocol work, mirroring
`dav_accounts`/`dav_collections`/`dav_objects`/`dav_notifications` the same way it mirrors
`accounts`/`folders`/`messages`/`sync_notifications`, and MailVerdict never imports a DAV client
library of its own. Available from PostIMAP `service_version` 1.6.0 onward, gated in
`postimap/contract.py` (`supports_dav()`) the same way folder CRUD is. `calendar/repository.py`
holds the SELECT-only reads on those four tables, and `calendar/contact_repository.py` the contact
list's own (the page, its total, changes since a moment, the contacts last mailed with); every
write still goes through `postimap/actions.py`. PostIMAP tombstones a deleted collection's own row
and leaves its objects' rows live until retention purges the collection, so every read of
contacts filters by `contact_repository.live_contacts()`, which checks the address book's row
too, and the contacts changes feed answers a token minted over other live address books with
`410`. The event list,
search, changes feed and invitations look only inside the calendars
`CollectionRepository.list_by_kind()` returns, which leaves deleted ones out.

The unit of sync is the whole resource: one `dav_objects` row holds a whole VCALENDAR body — the
master `VEVENT` plus every `RECURRENCE-ID` exception — as verbatim text. Recurrence is never
expanded in storage. `calendar/ical.py` is where a body is parsed, expanded over a date range
(`recurring-ical-events`), and edited; `calendar/vcard.py` does the same for contacts. Neither
touches the database — the API layer hands the result to `postimap/actions.py`.

A contact is read through `vobject` but never written through it: the same address book is read by
the server's other clients, and serializing a whole card reorders its properties, rewrites their
parameters and drops what the parser does not model. `apply_contact_fields` works on the card's
own lines instead — a field or list entry sent back as the card already holds it keeps its line
byte for byte, a changed one is rendered over the line it replaces (keeping its group, so a label
another app tied to it by group still names it), and every other line stays as it was. Clients
send a list whole and without ids, so `_pair_entries` works out which stored line each entry
is: an equal one first, then one whose value closely resembles it wherever it moved, then by
position between the entries already paired. A removed line takes the label lines of its group
with it (`X-ABLabel`, `X-ABADR`), and a line given a standard type drops its `X-ABLabel`, which
phones would show in place of the type. A label that is not one of the property's standard TYPE
values (`_STANDARD_TYPES`) is written as Apple's grouped custom label (`item3.TEL` beside
`item3.X-ABLabel:Ski hut`), the one form Apple's Contacts, DAVx5 and Nextcloud's Contacts all read
and write; an unknown TYPE reads as "other" on the first two. Read, that label is the entry's
type. A label sent back as the line's first TYPE still counts as unchanged, so a client holding an
older reading does not wipe it. A birthday without a year reads as `--MM-DD` whichever way it is
stored, and is written as `--MMDD` on a vCard 4.0 card and, since 3.0 has no such date, as a date
in 1604 marked `X-APPLE-OMIT-YEAR` on any other, as those apps do. A new contact is that same edit
applied to an empty card.

The database can neither sort nor search a sealed name, so the contact list is worked out in the
server: `ContactRepository.entries` holds each contact's name and addresses for the write they were
read from, and only the cards of the page shown are opened. What is kept like this, the searchable
text and the expansions of events included, is dropped when somebody is locked
(`seal/keys.py`'s `when_locked`). An event is found by its UID through `uid_hash`; one PostIMAP has
not read yet, by its own text.

The contact list is ordered by name, accents and case set aside, then id, and its cursor names the last row read, so a
deletion between two pages shifts nothing. The two changes feeds (`GET /contacts/changes`, `GET
/calendar/events/changes`) rest on two PostIMAP facts: `updated_at` is stamped on every write, and a
deleted object stays as a tombstone until `retention.purge_dav_objects_after_days` purges it. A
sync token (`api/sync_tokens.py`) is the database's clock at the moment it was minted plus a
digest of the caller's DAV accounts, and for the contacts feed a digest of their live address
books; a feed reads a margin before that moment (`CHANGES_OVERLAP`), since a write's stamp is its
transaction's start, and answers `410` (read again) for a token older than
`dav.changes_max_age_days` — which must stay below PostIMAP's purge age — or one minted over other
DAV accounts, since an account added, removed or handed over leaves no trace in the rows. The
contacts feed also answers `410` for a token minted over other live address books: PostIMAP
tombstones a book that leaves the server's listing and
clears the tombstone when it is listed again, and neither stamps a card of it.
The event feed names each changed event with the span it occupies (from PostIMAP's parsed
columns, a series as having none), so a phone re-reads only those days, and lists the calendars
the event list covers: a deleted calendar's events are not tombstoned (PostIMAP marks the
collection and purges its objects with it), and a disabled one's leave the list without a write.

Event search (`POST /calendar/events/search`, `calendar/search.py`) cannot ask SQL: a place and
notes exist only inside the stored body, folded at 75 octets and escaped, and a text match over
whole bodies also hits time zone names, alarms and parameters. So it runs in two stages. The
first reads each event's searchable text straight off its lines — folds joined, escapes undone,
only the title, place, notes and people of each `VEVENT` — and keeps it in process per
`(object id, updated_at)`, so after the first search of an account only events written since are
read again; matching is a substring test over those texts. The second parses, with the full
iCalendar reader, only the series among the matches (whose shown occurrence decides their place
in the order, and is kept per write until it is over) and the events of the page returned.
Parsed bodies come from `calendar/expansion_cache.py`, keyed on the body itself: an edit keeps the
row's etag until the server has taken it, so an etag names two bodies meanwhile.

The month view reads only what its window could contain: `list_in_collections()` filters in SQL to
a recurring master (any occurrence could fall inside the window) or a non-recurring object whose
own `[dtstart, COALESCE(dtend, dtstart))` overlaps it, using PostIMAP's own parsed
`dtstart`/`dtend`/`is_recurring` columns rather than parsing and expanding every object in every
visible calendar on every request. The `COALESCE` matters: PostIMAP only ever writes `dtend` from
an explicit `DTEND` property, so a `DURATION`-only event or an all-day `DTSTART;VALUE=DATE` with
neither leaves it `NULL`, and comparing a `NULL` `dtend` directly would silently drop the row under
SQL's three-valued logic.
Guests are mailed only for an event the calendar's own identity organizes, and only when the write
asks for it (`notify`, default true): creating one sends a `METHOD:REQUEST` invitation, deleting one
a `METHOD:CANCEL`, and an edit or an occurrence's revert a `METHOD:REQUEST` update — but only when
`ical.changed_for_guests()` finds a difference in what guests see. Reminders, `TRANSP` and
`SEQUENCE` are the holder's own side, and a move to another calendar leaves the body alone, so a
change of only those mails nobody and leaves `SEQUENCE` where it was; a scope=this edit compares
the one occurrence as it read before (the stored exception, or what the series computed) with
the exception it stores. An edit naming `attendees` replaces the guest list on the master and every
exception (`ical.set_attendees()`: a guest who stays keeps their own line and answer), and splits
the mail: an invitation to the added, a cancellation to the removed, an update to the rest. An
exception cloned from the master for a scope=this edit, a per-occurrence cancel or answer starts at
its own occurrence's start with the master's length, so an edit naming no time leaves it in place.
Correcting a wrong password on an already-running `dav_accounts` row force-reconnects it the same
way a mail account's credential change does — an `is_active` bounce across two committed
transactions, since a credential rewritten on a running account is not re-read until it restarts.

A DAV write PostIMAP could not complete surfaces on the event it concerns: `get_write_errors()`
reads `dav_notifications` for both a still-unresolved failure and a `412` conflict PostIMAP already
resolved by re-reading the server's copy over the row (`reverted_at` set) — the one case where a
user's edit was actually discarded rather than merely still pending, worded accordingly. Each of
them, contacts included, is also one `calendar_refused` alert that names the entry and says where
what was written is now (`alerts/calendar_server.py`). A refused entry stays where it was entered;
the person's next change of it acknowledges the notification, which withdraws the alert and the
mark, and is another try even with the same content.

While the server does not answer at all, PostIMAP tries nothing and gives nothing up. An entry waits
as long as that takes, an event drawn as pending, and once something has waited
`alerts.calendar_waiting_after_seconds` (`dav_accounts.waiting_since`) one `calendar_waiting` alert
says so, until nothing waits any more.

A write the server would refuse for lack of privilege never gets that far: every route that writes
an event or a contact — create, edit, the target of a move, delete, an RSVP, an invitation import —
refuses a collection PostIMAP reports `read_only` with `400` before writing anything
(`api/calendars.py`'s `require_writable`), and automatic intake leaves such an invitation
`unlinked`.

Five tables are owned by MailVerdict, migrated alongside `identities`:

- **`calendar_prefs`** — one row per calendar, linking it to an identity and marking at most one
  calendar per identity as the one that receives its invitations (a partial unique index, the same
  shape as `identities.is_default`). `identity_id` carries a real foreign key onto `identities`
  (`ON DELETE SET NULL`) — both tables are MailVerdict-owned, so there is no grant boundary to
  cross the way there is onto a PostIMAP table. `is_enabled` is deliberately nullable: NULL means
  nobody has chosen, so the answer falls back to whether the collection can hold an event at all
  and a to-do-only calendar stays out of the sidebar. Without that third state a row written for
  any other reason answers a question nobody asked it, and every surface that reads it has to
  re-derive the fallback for itself. `notify_reminders` ("Reminders from this calendar") is
  nullable the same way, resolved by `calendar/prefs.py`'s `calendar_notifies()`: unset means on,
  except for a `read_only` calendar.
- **`calendar_intake`** — the never-classify-twice gate's calendar counterpart, keyed on the same
  `(account_id, msg_key)` identity `verdicts` and `message_embeddings` use. It is also how an
  event names the mail it came from: `source_message_id` is the newest `REQUEST` imported into or
  applied to the object from one of the caller's own mail accounts, or the mail a create named,
  resolved through `resolve_by_msg_key` (`CalendarIntakeRepository.source_mails`), so the same
  event shows no mail to a user who owns the calendar but not the mailbox the invitation arrived
  in. The same lookup says whether that mail is in Junk or carries a spam verdict. `ends_at` is
  when the row's own mail stops waiting by its time (`calendar/intake.py`'s
  `invitation_ends_at()`: a `REQUEST` about one event or one occurrence, once that ends; a series
  or a cancellation has none). Intake and an import write it; a row from before the column has
  none until the invitations list reads it and records it, a failed record skipped. A later mail
  about the same UID has a row and an `ends_at` of its own, so a moved event is judged by each
  mail's own time.
- **`calendar_event_sources`** — the mail an event was made from by hand, one row per event, keyed
  on that mail's `(account_id, msg_key)` like `calendar_intake`.
- **`invitation_set_aside`** — the open invitation items a person set aside ("Not now"), one row
  per user and item (`event:<object id>` or `mail:<account id>:<msg_key>`), with a foreign key
  onto `users`.
- **`calendar_replies`** — insert-only: every RSVP attempt gets its own row rather than overwriting
  one in place, so a reply that failed to send and was retried keeps its history. `own_reply` on an
  `EventInstance` is the latest row for `(object_id, recurrence_id)`, with its outbox status read
  live by joining `outbox_id` — never copied, since that status changes as PostIMAP processes the
  send.

**Reminders** are worked out once, in `calendar/reminders.py`, and read from there by the events
API: each stored reminder of an occurrence gets a key (a hash of the object, the occurrence and the
trigger), a firing time and an id (key `@` firing time), and `reminds()` is the one answer to
whether an occurrence reminds the person. `held_change()` says what an organizer's change or
cancellation by mail, held until the person confirms it, does to an occurrence (the events API
gathers those mails per request with `CalendarIntakeRepository.held_mails`); a held cancellation
does not remind, a held change reminds as stored and its reminder's words say so. The module
docstring has the recipe and the time rules;
`tests/fixtures/reminder_ids.json` holds its vectors, since clients store these ids. All-day
firing times depend on the person's zone, which the events API takes from the request's `tz`
(UTC without one).

**What an invitation overlaps** is decided once, in `calendar/overlaps.py` (other events that are
busy, timed, not cancelled and not declined, in a calendar the person is shown, overlapping it; the
first three), and gathered once, by `api/calendar_events.py`'s `find_overlaps()`, which reads and
expands the shown calendars over the whole days the asked-for times cover. The invitations list,
an event instance still undecided and the per-mail invitation all read that answer;
`list_events` applies the same rule to the occurrences it already holds, and asks
`find_overlaps()` only for an occurrence reaching past its window or a list narrowed by
`calendars`.

**What waits for the person** is `api/invitations.py`'s `open_invitations()`: answers owed, read
from each occurrence of events that name a calendar's linked address in their text (PostIMAP's
parsed `attendees` hold the master's guests only), expanded over the next twelve months; and the
`calendar_intake` rows still waiting (`pending_review`, `unlinked`, and an import whose event
carries an unresolved write error) whose `ends_at` has not passed, each read back from its live
mail, so a mail whose event has ended is never read again. A held change or cancellation stands
for the answer owed on the occurrence it changes, by `held_change()` over the listed mails, so
that occurrence is listed and counted once, as the change; `respond` refuses an answer to it by the
same rule until the mail is applied. The list and its count are
computed on every request rather than stored, so nothing can drift from the events and mails they
describe; "Not now" is the one stored fact, `invitation_set_aside`. Every change MailVerdict itself
makes to the count — an answer, an import, an arriving invitation (intake), a "Not now" —
announces `calendar.invitations` with the new count on the person's own ring key. A change that
arrives otherwise (another client answering over CalDAV, a mail moved to Junk, an event passing)
is not announced as such: a client re-reads the count on `calendar.object` too.

Responding to an invitation (`POST /api/calendar/events/{id}/respond`) updates the held object's
`PARTSTAT` immediately and sends the `METHOD:REPLY` iTIP message over the identity's own outbox,
never the server's own scheduling engine — every object this application stores or sends carries
`SCHEDULE-AGENT=CLIENT` on the relevant `ORGANIZER`/`ATTENDEE` line for exactly that reason. A
failing send is not rolled back; calling `respond` again inserts a fresh `calendar_replies` row and
outbox attempt, the same "retry never destroys history" shape sending mail already has.

Creating an event with attendees requires its calendar to have a linked identity — there is nothing
else to send the `METHOD:REQUEST` invitation from — and is refused with `409` otherwise.

**Invitation intake** turns an emailed `.ics` attachment into a calendar entry automatically.
`calendar/intake.py` is a listener like `spam/feedback.py`, not a pipeline stage: it reacts to
`message`/`insert` with `origin = "sync"`, and for the same reason backfilled mail is never
classified, backfilled mail is never imported either — the contract's backfill suppression means
no per-row `message` event fires at all while a folder's first sync is in progress, so an arrival
this listener ever sees is live mail by construction, with no separate watermark needed.

`CalendarIntakeHandler.decide()` is a pure read — given a message and its parsed invitation, it
works out the outcome (which calendar, which existing object, which `calendar_intake` status)
without writing anything. `handle_message_event()` writes the `calendar_intake` row first, gated
on its own uniqueness on `(account_id, msg_key)`. For an outcome `_apply()` will actually write
something for (`imported`/`updated`/`cancelled`) the row is inserted as `pending` and promoted to
its real status only once that write lands, so anything interrupting between the two leaves an
honestly-labelled row rather than a terminal status with no object behind it; a `pending` row
found on a later call is retried rather than treated as already handled. A data migration rewrites
any row a pre-`pending`-status build already stranded (`imported` with no `object_id`) to
`pending`, so it heals rather than staying permanently unprocessable. `api/invitations.py`'s `GET`
reuses `decide()` for a message the listener never saw (backfilled mail, or one that arrived before
intake was wired up) to render the same view without ever writing `calendar_intake` itself; only
the explicit `POST .../import` writes for that case, which is what keeps "backfilled mail is never
imported automatically" true while still letting a person choose "add to calendar", or confirm a
change, for it.

A `REQUEST` or `CANCEL` naming a UID already held by a `dav_objects` row is never applied
automatically, whoever it claims to be from. Matching the incoming `ORGANIZER` against the held
object's own was tried and does not authenticate anything a forger could not already produce: a
co-attendee of the real meeting already holds both the UID and the `ORGANIZER` address, since both
are lines in the same `.ics` they themselves received. Every such message becomes a
`pending_review` intake row instead, resolved wherever the UID already lives rather than imported a
second time (the hand-imported case, and what keeps two of an identity's own addresses invited to
the same event from producing two copies) but left untouched until a person confirms it through
`POST .../import` — the same endpoint the manual "add to calendar" flow uses, branching on the
invitation's own `METHOD` to apply a `CANCEL` as `STATUS:CANCELLED` rather than merging it into the
event's fields the way a `REQUEST` is (a `.ics` carrying `METHOD:CANCEL` commonly has little more
than the UID and `ORGANIZER`, and would blank the event out otherwise). The confirmation UI is the
actual defence: it shows the address the message came from next to the `ORGANIZER` it claims, and
says plainly what accepting would do. A `REPLY` is the one method still authorized and applied
automatically, against the message's own sender rather than the `ORGANIZER` — a mismatch is
`unauthorized` — before it updates the matching `ATTENDEE`'s `PARTSTAT` on the held object; the harm
a forged one can do is a wrong attendance mark, not a moved or cancelled meeting. A `REQUEST` naming
a UID nothing holds is a genuinely new invitation and keeps importing on its own, since the worst it
can do is calendar spam. The existing-object lookup is scoped to DAV accounts reachable from the
receiving mail account's own identities (`calendar_prefs.identity_id`) for the automatic listener;
`POST .../import` resolves a UID in any of the caller's own DAV accounts, since a person confirming
one named message is not the unauthenticated surface the scoping exists for, and `GET` on the same
message matches that resolution whenever the listener's own narrower one finds nothing, so the card
never describes an outcome the confirmation button would not actually produce. Both stop at the
owner: the listener decides as the receiving mail account's owner (`Scope.for_account_owner`), so
only DAV accounts that user owns are ever searched, linked or written to; a mail account nobody
owns imports nothing. Past authorization, a
lower `SEQUENCE` than the held object's own is stale and ignored -- the one case still resolved
automatically, since an old `SEQUENCE` is far more likely a resend than something worth a person's
attention, and it never writes anything either.

Identity resolution for automatic import requires the identity to actually appear in the
`ATTENDEE` list — being a `to_addrs`/`cc_addrs` recipient is not being invited, and that fallback
was also how a spam invitation (or an unbounded `RRULE`, see below) reached the calendar before the
message was ever classified. `resolve_attendee_identity()` never falls back to to/cc for anyone —
the manual "add to calendar" flow needs no identity resolution at all, since the person doing it
names the calendar directly. An invitation to an address linked to no calendar
(`calendar_prefs.intake`), or whose intake calendar is `read_only`, is left `unlinked`, surfaced by
`GET /api/calendar/invitations/{message_id}` with the candidate calendars to import into.

`ical.expand_instances()` bounds a recurring series' expansion regardless of how the RRULE (or
RDATE) that produces it is spelled: it walks the requested window in progressively wider slices,
collecting the real occurrences `recurring-ical-events` returns for each slice by identity — a
slice hands back everything *overlapping* it rather than only what starts inside it, so an
occurrence wider than the slices it touches comes back from each of them — and refuses once more
than a few thousand have come back — rather than asking the library for the whole window in one
call, which is what a `FREQ=SECONDLY` series, or one whose `BYHOUR`/`BYMINUTE`/`BYSECOND` widen a
coarser `FREQ` to the same effect, or a large `RDATE` list, turns into tens of seconds and hundreds
of MB, synchronously, on the same event loop as mail sync and health checks — inspecting the
RRULE's own text first was tried and does not reliably catch any of those. Creating or editing an
event refuses `FREQ=SECONDLY`/`MINUTELY` outright, as a cheap first line rather than the only one.
`list_events` skips an object it cannot expand or parse rather than failing the whole request.
`SEQUENCE` only advances when the calendar's own identity organizes the event (or the
event has no `ORGANIZER` at all) — bumping it on an edit to an event held only as an attendee would
make the real organizer's next genuine update compare as stale against the check above and be
silently discarded.

## Webhooks

A `match` stage's `webhook` effect sends the message's raw source to an HTTP endpoint. Like the
orders stage, the effect only enqueues: it inserts a `webhook_deliveries` row and nothing in a
rule pass waits on the network. One worker on the `webhooks` queue (`webhooks/worker.py`, one
concurrent delivery by default) makes the request.

- **Identity.** One row per `(webhook name, account, msg_key)`, kept in every status. That unique
  key is what stops a resync, a repeated backfill or a re-evaluated rule from sending a mail
  twice, and a delivered row is never claimed again.
- **Outcomes.** A 2xx is final. A 5xx, 408, 429, network error or timeout is retried with
  jittered backoff up to `webhooks.max_attempts`. Any other response, redirects included (they are
  not followed), ends the delivery at once. Every delivery that ends failed raises a
  `webhook_failed` alert and stays in the table, still blocking a re-enqueue until it is
  re-queued explicitly (`POST /api/webhooks/deliveries/{id}/retry`, or `POST
  /api/webhooks/retry-failed` for all of one webhook), which re-reads the rule's current URL,
  method and headers. The delivery routes cover the caller's own accounts: a
  delivery carries its message, so somebody else's are neither listed nor re-aimed at the caller's
  URL by a retry. `webhooks.request_timeout_seconds` bounds the whole request. A timeout, or a
  crash after the receiver processed the request, is retried and can reach a receiver without its
  own de-duplication twice. A delivery whose worker died on its last attempt is failed, with the
  alert, by a periodic sweep.
- **Source.** The raw bytes come from the mirror, expunged rows included (a rule that sends and
  expunges in one pass has expunged the mail before the delivery runs), or from the glacier when
  the mail has moved there since. A mail in neither fails with an alert. A message PostIMAP never stored the source for (`is_truncated`) fails rather than
  sending something partial.
- **Whose.** Deliveries and secrets belong to a person and are sealed with their key, the webhook's
  name, its destination and the error text included; `error_class` says the kind of failure as a
  code. A locked person's deliveries wait and are charged no attempt.
- **Secrets.** `secrets` holds a person's named values (`settings/secret_store.py`); two people may
  use one name. A rule's header values reference one as
  `{{secret:NAME}}`, or the access token of a stored OAuth2 client as `{{oauth:NAME}}` (the
  secret holds the client's credentials as one JSON object; `webhooks/oauth.py` fetches the token
  with the client-credentials grant and keeps it in memory until shortly before it expires); the
  delivery row stores the reference, and the worker substitutes the value when the request is
  made. No value, rendered header, response body or transport error text is
  logged or stored, and no endpoint returns a value. Deleting a secret a rule still names makes
  that rule's next delivery fail loudly.
- **Backfill.** `webhooks/backfill.py` evaluates the named webhook's rule conditions against mail
  received since a date, in every folder but Drafts, Trash and Junk (unlike a live pass, Archive and Sent are included; the glacier is not scanned), and queues the matches behind live mail, ordered by received time. A call looks at most `limit` messages
  and returns a cursor to continue after the last one.
- **Reach.** Everybody may write a `webhook` effect, and the server stands next to its database and
  other internal services. So a person without the admin role reaches public addresses only,
  decided for every attempt by the role they have then (`push/endpoint_guard.py`): the host is
  resolved once, every address of the answer has to be public, and the connection goes to one of
  them, with the name kept for the receiver's certificate. The token request of an
  `{{oauth:NAME}}` header takes the same way. An administrator's webhook may also go to an internal
  address. A host that does not resolve is refused in the same words as an internal one, so nobody
  can look for internal names, and is tried again like any failure. Writing a rule whose URL
  visibly names an internal address is refused at once. The retry and backfill routes read the webhook from the caller's own document, and a
  backfill reaches only the caller's accounts, whatever the rule's own `accounts` say.

## The assistant

A model that reads and changes one person's mail, calendar, contacts, orders and rules through
tools, in chats stored on the server (`assistant/`, routes in `api/assistant.py`, wire shapes in
`api/assistant_schemas.py`). [api.md](api.md#the-assistant) describes it from a client's side.

**Two transcripts per chat.** `assistant_items` is what a person reads: one row per item, its
`payload` exactly the fields the API returns for its kind, never shortened. `assistant_model_messages`
is what the model reads: one provider message per row, content blocks stored as sent and
received, append-only, never returned by a route. Summarising a long chat starts a new
`context_epoch` whose first message is the summary; the old epoch stays untouched, which is what
lets thinking blocks be replayed unchanged within an epoch and is why the person's view loses
nothing.

**A run is a row.** A message of the person's queues an `assistant_runs` row, which the worker in
the server process (`assistant/runner.py`) claims under a lease and works through
(`assistant/loop.py`): call the model, carry out the tool calls it asks for, store the results,
repeat until the model is done. Nothing about it lives in a request, so it finishes with no client
connected and resumes on another device. A run stops being worked on when it waits for the person
(`waiting`, with the open turn's finished tool results in `pending`), when it is stopped, or when
it reaches its `step_budget` and asks whether to go on. Answering a card queues the run again at
once: a yes is carried out then, and the run goes back to waiting for any card of the turn still
open. Only runs of unlocked people are claimed, and a run is worked on with its person's content
open. When they are locked meanwhile, the run goes back to the queue as its row stands -- nothing
can be recorded without their keys, so what a tool made of the lock is never taken for an answer --
and goes on once the keys arrive. A lease that runs out -- the process was restarted -- puts the
run back in the queue too (a timer behind its own advisory lock). Each claim carries an id of its own, so the task that lost
the lease can write nothing more even when its own process claims the run again; a tool call
recorded as begun and not finished is then reported to the model as of unknown outcome and shown
as such, never made a second time. A second timer expires cards nobody answered. How many runs
one server works on and how long a lease lasts are the `assistant` config section.

**One lock per chat orders everything in it.** Every write to a chat's items holds its
`assistant_chats` row locked (`assistant/store.py`) and takes the next value of its `version`,
so two answers to one card are decided one after the other -- the first wins, the second sees the
card answered -- and a message, a stop and an answer never interleave. What changed is announced
after the commit.

**The model is Anthropic's Messages API** (`assistant/model.py`), streamed, with adaptive
thinking at the `assistant.reasoning_effort` effort. The system prompt (`assistant/prompts/`, the
same text for every chat) and the conversation are cached by the provider; what is personal --
accounts, notes, where the chat was opened, the date -- opens the conversation instead, each
account and sign-in name as one quoted string (a name the assistant gives an account is one
line of printable characters). The notes come in their two parts under headings of the app's:
the person's own text, then each line the assistant wrote itself as one quoted string
(`assistant/tools/notes.py`), so no line of its own can pass for the person's word. A
thinking block bound to an earlier system prompt or tool set is dropped by the API rather than
failing the call, which is what keeps old chats working across upgrades. `fake` answers with a
stand-in sentence.

**Or OpenAI's APIs** (`assistant/compatible.py`), when the admin sets `assistant.provider` to
`openai` (the Responses API, stateless: OpenAI takes function tools together with reasoning only
there) or `custom` (Chat Completions at `assistant.base_url`, with the shared `custom` key). The
conversation stays stored in the Messages API's block shape, and the model translates it for each
request and the answer back, so the loop, compaction and every stored chat are the same whichever
provider answers, and a chat carries on when the provider changes: tool calls become function
calls and their results the calls' outputs (moved ahead of anything else in the same message, an
app note between a call and its results after them), a mid-conversation system message a user
message marked as the app's, images and PDFs data URLs; thinking and web search blocks are left
out. Arguments that are not a JSON object come back under `INVALID_ARGUMENTS` and the loop
answers the call with an error instead of running it. Neither API returns reasoning in a form the
conversation keeps, and neither offers the provider's web search, so web lookup is Anthropic's
alone. A person's own key is not read on these providers (below).

**Tools act as the chat's owner.** A run builds the owner's `Scope` (`Scope.for_user`, with admin
dropped) anew before every step, so an account a tool added is within reach of the next call and
of the chips in the answer, and every tool goes through the same functions the REST routes and
the MCP tools use,
so the access check is the one in [Access](#access). The set is curated (`assistant/tools/`): no
admin route, no provider keys, no webhooks, no deleting a folder or an account. A tool that
turns a call down raises a refusal whose text goes back to the model, and no card is shown. A
mail is sent only as a draft the tool saved first: the send preview shows that draft, and Send
sends it.

**Everything on screen but the model's own words is written by the server.** A tool that changes
something names its kind of change (`assistant/policy.py`, `ActionKind`) and renders its own
receipt row, confirmation row or card from its arguments and its result; chips are built from
the objects themselves, through the scope. The model's text sits beside them as an
`assistant_text` item and never inside them.

**Whether a change waits is data.** `CONFIRM_POLICY` maps each kind of change to `always`,
`switch` or `never`; `assistant.bulk_confirm_threshold` adds the bulk rule and the caller's
`assistant.ask_before_changes` setting is the switch. A note of the assistant's own, and a change
to an account's switches, its sending addresses or a folder (`ASK_AFTER_OTHERS_WORDS`), also
waits whatever the switch once the model has called a reading tool that returns someone else's
words (any reading tool not marked `own_data`) or searched the web since the person's last
message: each goes on acting on later mail and chats, so an injected wish would otherwise
outlive the chat that read it. Setting up a new account reads only the person's own data
(folders, accounts, views, the name on their Sent mail), so it runs without a card. The decision is taken from the calls the model made,
before it is carried out, and no text the model read takes part in it. An approval
re-checks each thing against its current state with the guards mail actions already carry
(`expected_folder_id`).

**A deleted thing is found by its hash.** `assistant_items.refs` holds a keyed hash of each event
and contact an item's chips name, and of the mail a send preview sent (`item_refs` in
`database/envelope.py`), so that turning a chip `missing` or a send `cancelled` opens the items
concerned and no others.

**A secret is used and never read.** A value typed into a key field is stored in
`assistant_secrets`, sealed with the person's own key like the rest of the chat, and read in one
module, which hands it to the code that inserts or updates an account and to nothing else. It is
dropped when its time is up, also while its person is locked. The model, the items, the events
and the logs hold its name. A value a server refused at sign-in is dropped and the secret shown
`refused` until a new one is saved under its name. A chat message sent while a key field is open
and shaped like the value asked for (`assistant/setup/requests.py`) is stored as that secret
instead of as a message, so it never reaches the model -- only while the key field is what the
chat waits on, with nothing of the person's and no question of the assistant's after it, and the
notice saying so offers to drop the value again. A request carrying a value that fails validation is answered without
the values it sent (`api/quiet_validation.py`), unlike FastAPI's default 422. Saving one fills
the key field and tells the model in a note from the app, which starts a run; while a run is in
progress the note waits in it and starts its run once that one ends (not after a stop), or goes
with the message the person writes instead of answering a waiting card. A note never starts a
run the allowance would refuse.

**A sign-in is tested before anything exists.** A new account, and a new password for an
existing one, go to PostIMAP's sign-in probe first (`sign_in_probes`, PostIMAP 1.13.0 or later):
one row with the credentials, sealed with a key made for this row alone, and a result per half --
incoming, outgoing, calendars and contacts -- with the kind of failure and the server's own words,
and no account. Only when every half signed in is the account
created, owner row in the same transaction, or the new password written. The probe row is
deleted once read; a probe PostIMAP did not get to in time counts as not tested. Against an
older PostIMAP the tools say a sign-in cannot be tested and change nothing. A typed password
goes, without a yes, only to the address's provider's own servers or a server under the
address's domain, for the address the person typed when the chat was opened, and only on
the usual encrypted ports (993 or 143 incoming, 465 or 587 outgoing, https on its own port for
calendars) (`assistant/setup/providers.py`); any other server or port the model names waits for
a yes that shows it. The server is parsed once, strictly -- a plain host name, a calendar
address without user name, backslash or control characters, rebuilt from its parts -- and that
one result is what is checked, shown on the card and handed to PostIMAP, so no second parser
can read another host out of it. A repair chat gives a new password only to the account it was
opened for.

**Summarising is a new epoch.** Between two runs -- on request, or when the newest call's input
passed `assistant.compact_at_tokens` -- one model call writes a summary of the current epoch, and
the next epoch opens with the conversation's facts and that summary; a `summary_divider` item
carries it. Never while a turn is open.

**Usage belongs to a user.** Every model call of a run is recorded in `llm_usage` with the chat
owner's `user_id` and a purpose of `assistant.chat`, `assistant.setup`, or `assistant.own_key`
for a person whose own Anthropic key pays (`assistant/own_key.py`: sealed with their own key on
their `users` row, never returned, gone with the user). With a key stored and the assistant on
Anthropic, `build_model` builds the model on it and the allowance does not apply. On an OpenAI-compatible provider a stored key is kept but not read (`own_key.applies`), the
allowance applies, and no new key is taken. What a month's use cost in
euros is priced from `model_prices` in config (`usage/cost.py`), by the reported model name or that
name without a trailing snapshot date, for display only; a model with no price (a custom provider's, say)
makes the sum unknown. A month's
`assistant.chat` tokens against the user's allowance (`users.assistant_monthly_allowance_tokens`,
else `assistant.default_monthly_allowance_tokens`) decide whether a new message, a summary on
request or another round after the step limit is taken. A setup chat's runs are
`assistant.setup` until its sign-in test has passed, and only while the user has had fewer than
`assistant.setup_exempt_runs_per_day` such runs in the last 24 hours, over all their chats
(`setup_exempt` in `assistant/loop.py`); going on past the step limit always counts. The provider's web search is limited per request (`max_uses`), since its searches are billed and
counted nowhere.

## Configuration and settings

Two separate mechanisms that must not overlap:

- **Config** is infrastructure — server, database, the encryption key. It comes from files and
  environment variables and takes effect at startup. `config/config.yaml` holds every default with
  a comment and is the only place a default exists; the application fails at startup rather than
  substituting a fallback for something missing.
- **Settings** are application behaviour — each AI task's provider, model and reasoning effort,
  spam handling, rules, and provider API keys. They live in the database and change at runtime through the API.

Every settings key belongs either to the instance or to each user (`SETTING_SCOPE` in
`settings/defaults.py`, which a test holds to cover every key). The **admin** keys are the
machinery: the models and providers, the queues and their retry and lease mechanics, the
embedding settings, the three order model tasks. One value serves everyone, and only an admin
reads or writes it. The **user** keys are a person's own preferences: the `mail` and `calendar`
categories, `outbox.undo_send_seconds`, `orders.language`, `orders.filter` and the two
`orders.auto_close_*` keys, and the order their accounts are listed in (`mail.account_order`).
A user's values sit in `user_settings` beside the instance's rows in `settings`; a user who has
set nothing gets the default from `settings/defaults.py`, not another user's value.
`SettingsService.get()` is the instance view and is for code that acts for nobody;
`get_for_user()` is one person's view — the instance's admin keys with that person's user keys —
and is what anything acting for a user reads (the owner of the account in hand, for background
work). The settings routes follow the same line: an admin sees and writes every key, with user
keys going to their own values; anyone else sees only user keys, is refused (403) a category that
has none, and is refused any write naming an admin key. `GET /api/settings/schema` lists every key
with its scope and type so a client shows a person only what they may change. Queues, provider status, the embedding coverage and backfill routes and settings import are
admin-only.

Provider API keys are write-only: settable, reportable as present with a last-four-character hint,
never returned by any read. One key per provider name (`settings/credentials.py`'s
`PROVIDER_ENV_VARS`) rather than per task — every task whose provider is `"custom"` shares the one
`"custom"` key, since a compatible deployment is one account serving all its workloads,
distinguished by whichever `base_url` each task's own settings carry. Keys are
encrypted at rest with `security.encryption_key` (AES-256-GCM), the one config value in this system
that protects a setting rather than being one itself. An environment variable (`ANTHROPIC_API_KEY`,
`OPENAI_API_KEY`, `CUSTOM_AI_API_KEY`) is the fallback for a deployment that would rather keep a key
out of the database entirely — read fresh on every call, so switching from the env var to a stored
key, or rotating a stored one, takes effect on the next request with no restart.

The `embedding_fallback` credential (`EMBEDDING_FALLBACK_API_KEY`) belongs to no provider name: it
is the key of the second embeddings endpoint `semantic.fallback_base_url`/`fallback_model` name.
`embeddings/provider.py`'s `FallbackEmbeddingProvider` tries the configured provider first and, when
it fails provider-side (not for a request rejected as malformed), the second endpoint with the
model's name there; the caller files the vectors under the model it asked for, so the endpoint must
serve the same weights. It is attached only to calls for the live model and endpoint, never to a
re-embed target or a previous model's query mid-migration. With the address, model name or key
unset, or a fallback that fails too, the primary's own error propagates and queue retry, the
circuit breaker and search's 503 behave as without one.

## Access

### Who is calling

Every request under `/api` and `/mcp` carries an OIDC JWT as `Authorization: Bearer ...`, and the
application validates it itself (`auth/tokens.py`): signed by a key the issuer publishes, naming
the configured issuer, unexpired, with an audience shared with `auth.audiences`, and issued (`iat`)
for no longer than `auth.max_token_lifetime_seconds`, and not issued to a client in `auth.refused_client_ids` (its `azp`, `client_id` or one of its audiences). The same validator serves every caller. A browser's token is the ID token an authenticating proxy in front
of the application forwards; a native app or an agent sends its own access token. Only
`/api/health` (readiness has no token), `/api/auth/config` (how a native app starts a sign-in),
`POST /api/unlock` and `GET /api/unlock/transport` (a device's secret is the proof there)
answer without one, plus the bare `/mcp` redirect. A missing or invalid token is 401 with
`WWW-Authenticate: Bearer`.

The gate is a pure ASGI middleware (`auth/middleware.py`) innermost of the application's own
middleware, so it runs in the task that routes and serves the request: the principal it resolves
is bound to a context variable every endpoint, MCP tool and the event stream read, MCP tool calls
included (each call sees the caller of the request that carried it, not whoever opened the MCP
session — `tests/unit/test_auth_middleware.py` holds FastMCP to that).

A token's subject is a user through `user_identities`, so one person can sign in under several
subjects (their login, their machine tokens). The **owner** is the first user, created at
startup; it is always an enabled admin.
`auth/bootstrap.py` links the subjects in `auth.owner_subjects` to it at startup only while it has
no subject at all, so configuration gives a new instance its first admin and is not read again:
an admin adds and removes the owner's subjects like anyone's (`/api/admin/users/{id}/subjects`),
and a removed one stays removed across restarts. An unknown subject becomes an ordinary user on
first request while `auth.auto_provision` is on, and is refused with 403 `unknown_user` otherwise.
A `disabled` user gets 403 `user_disabled`. Roles (`admin`, `user`) live in the `users` table
rather than in a token claim, so they do not depend on how an identity provider shapes its claims;
the token decides only who may sign in at all.

### Which sign-in

The identity provider authenticates; the application decides whether one particular sign-in of an
authenticated user may still be used. Past the token check, the gate matches every request to a
`sign_ins` row (`auth/sign_ins.py`), created on first sight, and refuses a revoked one with 401
`device_revoked`, which every client treats as being signed out:

- A **phone** is a token from the native app's client (`azp` or `client_id` equal to
  `auth.native_client_id`), or from another app listed in `auth.app_client_ids` that forwards its
  own user's token to this server (its audience naming this server). The handle is the provider's
  sign-in session (`auth.native_sign_in_handle: session`), which stays the same across every refresh
  of one sign-in: Zitadel names each access token `<OIDC session>-at_<token>` in its `jti`, and
  where the `jti` has no such shape the `sid` claim is read, which Keycloak and authentik put into
  their access tokens. Zitadel's shape is its internal format, so a token with neither is refused
  (401 `device_unrecognised`) rather than let through unlisted. Signing in again is a new session
  and a new row. The app names itself with `X-Device-Name`. With `subject`, phones are one row per
  person, for a provider whose access tokens name no session; a removed phone gets back in with a
  sign-in later than the removal, which only a token carrying `auth_time` shows.
- A **browser** is an ID token, as the authenticating proxy forwards it (`auth_time` or `sid`
  present), one row per sign-in at the identity provider: the user with `auth_time`, which a
  refreshed token keeps and a fresh sign-in changes, or with `sid` where there is no `auth_time`.
  A revoked one stays refused until its person signs in there again, which is a new row.
- A **machine** client is any other token, by subject: a client-credentials token starts a new
  provider session every time, so nothing narrower stays the same. A revoked one stays refused
  however many tokens it mints.

A phone's or browser's row belongs to a device once that is set up: `openers.sign_in_id` names the
sign-in a device was last used with, the gate moves it when the device comes with a newer one and
ends the earlier, and removing the device ends its sign-in (`auth/ways_in.py`). A name is sealed
for the person it belongs to, so an admin's list shows other people's sign-ins without names.

A revoked row stays, so the same handle is refused when it comes back. Revoking it also deletes
the push subscriptions registered under it: a subscription records the sign-in that registered or
last refreshed it (`push_subscriptions.sign_in_id`), so a lost phone signed out remotely stops
receiving notifications even though its push service would still deliver them. It also records the
way in of the device (`push_subscriptions.opener_id`) and goes with that, which is what ends it where
several phones share one sign-in (`auth.native_sign_in_handle: subject`). A phone app signing
itself out calls `POST /api/me/sign-ins/current/revoke` while it still holds its token; a machine
client cannot sign itself out that way. The identity provider is
not told: Zitadel offers no per-session revocation to anyone but the token's holder, so a revoked
phone's refresh token keeps working there and every token it yields is refused here. The result
is remembered for `auth.principal_cache_seconds`, which also paces how often `last_seen_at` is
written; a revocation counts at once on the replica that made it, ends the sign-in's open event
streams, and reaches the others within that window. Removing a subject from a user revokes its
phones and machine clients with it. Under `auth.auto_provision`, a removed subject's next request
makes it a new, empty user; its revoked sign-ins stay refused.

### Access keys

A token subject is **full** or **scoped** (`auth/grants.py`). A full subject is everything its user
may do, which is what a person's login is and what every subject was before scopes existed. A
scoped subject — an *access key*, in the apps — may do exactly what its grant names and is never
admin, whatever its user's role. The credential itself is made at the identity provider (a machine
user); attaching it to a user, and what it may do from then on, is MailVerdict's own, kept in the
database like roles are rather than in a token claim: `user_identities` carries `access`, `scopes`,
an optional `label`, and two optional write limits (`calendar_write_ids`, `addressbook_write_ids`),
and every existing subject is full. A change takes effect within `auth.principal_cache_seconds`, or
at once on the replica that made it. A change by somebody else than the key's person that lets it do
more (`auth/grants.py`'s `widens`) ends its agent key in the same transaction (`end_agent_keys`),
since the person agreed to less when they made it. An agent key made for a limited access key has no
way in, which its check value covers, and `DeviceGate` refuses it for a subject with full access: a
grant changed in the database opens no mail either.

| Scope | Opens |
|---|---|
| `calendar:read` | list calendars, list and read events |
| `calendar:write` | create, change and delete events; includes `calendar:read` |
| `contacts:read` | list address books, list, search, resolve and read contacts and their photos |
| `contacts:write` | create, change and delete contacts; includes `contacts:read` |

Everything else — mail, settings, accounts, secrets, webhooks, the pipeline, admin, sign-ins, the
event stream, answering invitations, creating or deleting calendars — is for full access only.
A grant can also carry a limit on where a key may write: a list of calendars (or address books)
its writes are confined to, none meaning every one the user can write to. The handlers that write
events and contacts ask the scope: creating, editing, moving into or deleting outside the limit is
403 `collection_not_writable`. A scoped key also never causes scheduling mail: creating an event
with attendees, giving one attendees, or editing, reverting or deleting one that has attendees
anywhere in it (the master or any overridden occurrence), is 403 `scope_forbids_scheduling`, since those paths send invitations,
updates and cancellations from the user's own address, and a calendar server with its own
scheduling engine may mail the guests itself. A key may not give a new event the `uid` of one it
can see in another calendar (409 `uid_in_use`).

A write scope comes with its write limit: giving a key `calendar:write` or `contacts:write` it
did not hold before is refused (422 `calendar_limit_required`, `addressbook_limit_required`) unless
the request names the limit, an explicit null meaning every collection. Otherwise a scope
dropped and later given back would quietly unconfine the key.

Two layers hold a key to its grant, independently of each other:

- **The gate.** `AuthMiddleware` asks `auth/grants.py` whether the key may call the route, after the
  sign-in check and before any handler or body read. `ROUTE_SCOPES` lists "method and path" under
  the scope that opens it; a route nobody listed is closed to every scoped key, so a new route is
  closed until someone opens it on purpose. A path is matched with the patterns Starlette builds
  for routes, the one with the fewest parameters winning (`/contacts/changes` over
  `/contacts/{contact_id}`). A refusal is 403 `{"detail": "scope_required", "scope": "<scope>"}`,
  the scope being the one that would open the route, or `null` where none does. MCP tools are decided
  by the same module and `TOOL_SCOPES`, through a FastMCP middleware (`auth/mcp_gate.py`): the tool
  list shows only what the key holds, a call to anything else is an error carrying the same JSON, and
  `/mcp/` itself is open only to a key that holds a scope some tool is listed under. Resources and
  prompts belong to no scope, so a key sees none.
- **The data scope.** `Scope.for_principal` hands a scoped key no mail accounts and no admin rights,
  and DAV accounts only with a calendar or contacts scope. A route that the table wrongly opened
  therefore still finds no mail or calendar data the key holds no scope for, since those are read
  through the accounts a scope lists; rows keyed by user rather than by account (orders, alerts,
  settings) are held back by the table alone. The grant travels on the `Scope`, which also answers the questions a scope name cannot:
  `require_calendar_write()` and `require_addressbook_write()` for the write limits, and
  `forbid_scheduling()` for the rule above.

`docs/access-matrix.md` lists what each scope opens, route by route and tool by tool. It is
generated by `scripts/export_access_matrix.py` from the served application, asking the real
matcher, and `tests/unit/test_access_matrix.py` fails when the two disagree, when a listed route or
tool is not served, and when a route that is not listed is reachable. Adding a route changes the
document: regenerate it and read the row as the decision about who may call it.

`api/access_keys.py` and `api/admin.py` manage keys (`docs/api.md`). Attaching, changing,
removing and signing out a key is written to `access_key_events`, which names its subject without
a foreign key so a removed key's history stays.

A refused request is recorded as well (`alerts/access_key_refused.py`, called by both gates): one
`refused` row per key, request and hour with the repeats counted in `detail.count`, and at most 50
rows an hour per key, after which further refusals only raise `detail.suppressed`. The request is
named by the route table entry it matched (`GET /api/contacts/{contact_id}`), a tool by its name
when the server offers it, and anything else generically (`GET (unlisted route)`, `tool
(unknown)`): the path and the tool name are the key holder's to choose, so neither is stored or
shown, and the name is cut at 200 characters. A key that suddenly asks for mail is the sign of a stolen credential, so the
key's user also gets an `access_key_refused` alert, once per key and day, through the ordinary
alert and push path. Neither can turn the refusal into an error: a failure to record is logged and
the request is refused anyway.
Each of those pushes `access_key.changed` (`{subject, user_id, op}`, `op` being `created`,
`changed` or `removed`) to the key's user and to the admins, so an open list of keys refreshes.

### A device beside the sign-in

Whoever runs the identity provider can make a sign-in, so a sign-in alone opens nothing. Past
the token and the sign-in check, the gate (`auth/devices.py`) holds every request under `/api`
and `/mcp` to a second proof that only something of the person's holds: a **device session**
(`X-Device-Session`, or a browser's `mv_session_<id>` cookie) or an **agent key**
(`X-Agent-Key`), each a `device_sessions` row. Without one the answer is 403 `device_required`.
`SIGN_IN_ONLY` there lists what a sign-in reaches without: where one stands, set-up, asking to
be let in, starting over. [unlock.md](unlock.md) is the contract clients build from.

A person's **ways in** are `openers` rows: a set-up phone or browser, the Mail Key, an agent
key, or the server's own for a person in custody. Each is a secret its holder keeps and, in the
row, the person's key sealed to that secret. Only the keeper opens one. `auth/ways_in.py` asks
it and commits its answers; `api/unlock.py` is the routes.

- **A row written from outside is refused.** Ways in and sessions carry a check value made with
  the person's key, covering the way in a session belongs to, its token's hash, the sign-in it
  is limited to and its end. The keeper confirms it, which it can only while it holds that key,
  so a request of a locked person is answered 423 and the device unlocks. A row the keeper
  refuses is deleted at the next key change rather than blocking it.
- **Another way in needs the secret of one that exists, in the same request.** Approving a
  device, a new Mail Key, a new agent key and changing all locks take the calling device's
  secret again; a sign-in with a session is not enough. A step elsewhere that needs the same
  takes `Depends(proven("<purpose>"))` (`api/unlock.py`).
- **The web client** sends every request through one door (`ui/src/lib/unlock/access.ts`): refused
  with 423 or `device_required`, it unlocks with the browser's cookie, once for however many
  requests are waiting, and sends them again. Only the answer `refused` ends a browser's way in;
  a proxy's own 403, a server that is starting or no network never do. A stream that breaks asks
  `GET /api/unlock/state` before it reconnects, since a browser does not say why a stream was
  refused. `ui/src/components/user-gate.tsx` renders the mailbox only for a browser that is in, of a
  person who is unlocked, so a locked mailbox is never drawn as an empty one. On a visit everything
  the client keeps goes into the tab's own storage (`personStorage()` in `ui/src/lib/user-storage.ts`).
- **Unlocking needs no sign-in**, since the secret is the proof: a notification extension or a
  service worker does it in the background. Sessions are issued there and nowhere else, one per
  way in.
- **A browser's secret and session are cookies its page cannot read**, named by way in, the
  secret limited to `/api/unlock`. That is why every step that shows the secret again is a
  route under that path.
- **Removing a way in changes the person's key** (`WaysIn.change`): committed where the version in
  `key_holders` and the set of ways in, sessions and keys are still the ones read, with every
  wrapped key and check value made anew. "Change all locks" also retires the key the person's content is sealed
  with and each account's; `seal/reseal.py` seals this server's rows again and deletes a
  retired key once no value names it, and the sync service does the same for its tables.
- **What is wrapped or tagged with a person's key is stored under that key's version.** The
  transaction holds the `key_holders` row (`held_version`, `FOR SHARE`), so a key change waits for
  it and then finds the new row. The keys of an account are made in the transaction that writes the
  account (`KeyService.new_account` takes its session). A way in or a session is made first and
  stored through `WaysIn._storing`, which starts the step again if the key changed meanwhile, so no
  connection is kept while the keeper is asked.
- **Only a secret that does not open is refused.** A database behind the keeper, or any other
  answer of the keeper than "does not open", is 503: a device that hears `refused` forgets its
  secret.
- **An account whose stored key does not open** is left out of its owner's scope and out of key
  changes (`Vault.broken`), and logged; the person and their other accounts go on.
- **Custody** is a way in whose secret the server keeps under the instance key, for somebody
  the operator set up before they came. It ends, with all locks changed, once the
  person has two proven ways in of their own (`WaysIn.settle`), never earlier. A device counts when
  it came back: the answer that set it up may never have arrived.
- **Starting over parks, never deletes** (`auth/parking.py`): the `users` row with everything
  of the mailbox is set aside and the person's subjects lead to a new row; any device or the Mail Key
  of the parked one swaps them back. A parked mailbox is at rest: its accounts are inactive, `KeyService` holds
  no keys for it (the keeper's copies do until all have restarted), and its push registrations are
  deleted. `users.parked_account_ids` keeps which
  accounts were in use, so that one the person had paused stays paused when the mailbox comes back.

### Who owns what

`account_owners` and `dav_account_owners` map every mail and DAV account to its user, without a
foreign key onto PostIMAP's tables (the section above on owned tables). An account's owner row is
written in the same transaction as the account. What the person calls it is sealed. Rows a user owns
that carry no account key — alerts, orders, unified views, push subscriptions, pipeline revisions,
submissions, usage — carry a `user_id`, and `user_settings` holds the settings a user sets for
themselves.

### The one access check

Everything that reads or writes a user's data goes through a `Scope` (`auth/scope.py`): the user it
acts for, whether they are admin, and the accounts they own. A request gets it from
`api/deps.py`'s `current_scope()`; background work builds one with `Scope.for_user()` or
`Scope.for_account_owner()` for the user it acts for.

- A list over a table keyed by account filters with `scope.account_filter(Table.account_id)`; a
  table keyed by user filters on `Table.user_id == scope.user_id`. An empty scope matches nothing —
  a filter never turns into no filter.
- A read or write by id loads the row, then calls `scope.require_account(row.account_id)`: a
  missing row is 404, someone else's is 403.
- An account id a client names (a query parameter, a body field, an MCP argument) is intersected
  with what the caller owns (`scope.narrow()`), never trusted.
- Mail routes state the check as a route dependency, not a parameter of the endpoint function
  (`api/access.py`): `owned_account` on a `{account_id}` path, `owned_message` and `owned_folder`
  on a message or folder id, which resolve the id to its account whichever table holds it -- a
  live row, a glacier row, the id a message had before it was glaciered, a glacier's synthetic
  folder. The endpoint functions keep their plain signatures, so the MCP tools and tests that call
  them directly are unaffected; an endpoint that needs the caller itself (`user_id` for a
  stored key, a list filtered by owned accounts) takes the `Scope`.
- Text search, semantic search and every MCP tool take the caller's account ids -- never "all
  accounts" -- so a hit, a glacier folder or a cursor of anyone else's is out of reach whatever
  folder or message id the request names. A tool that names a message or account resolves it to
  its account and answers `forbidden` for someone else's, in the tool's own error shape.
- A unified view carries its owner's `user_id` and is only ever read, changed or deleted by them. It
  shows folders of the caller's accounts only, and a folder is put into a view only if the owner of
  the folder's account owns the view (`set_folder_views`). Its change events go on the owner's ring key.
- A conversation is read within the account of the message it was opened from: the same mail
  delivered to two accounts carries one `thread_id` in both.
- An idempotency key is stored under a value derived from the user and the key
  (`mail_actions.submissions.scoped_key`), for message actions and for sends.
- Admin is not "every account". An admin's scope covers their own accounts like anyone's. Reaching
  other users is the `/api/admin` routes' job — users, and per person how many accounts they have and
  in which state — and none of them reads mail, events or contacts, or what an account is called. An
  account stays with the person whose keys open it: there is no route that gives it to somebody else.

`tests/e2e/test_multiuser_isolation.py` holds every route and MCP tool to this. It enumerates the
live application and fails on anything not classified, either by a case in an area module of
`tests/e2e/isolation/` (checked as one ordinary user against another's data) or by an entry in
`tests/e2e/isolation/pending.py`, the routes not yet made per-user, which only ever shrinks.
