# API reference

MailVerdict is built to be driven by an agent as much as by the browser UI — the MCP server at
`/mcp` and the REST API at `/api` are both first-class surfaces over the same application. This
document is the entry point for the REST API: enough to get a client from nothing to a working,
configured instance, plus the two things about it that are easy to assume wrongly. It does not
restate the schema — every request and response shape, exhaustively, is the generated OpenAPI
document at `/api/openapi.json`, with an interactive form at `/api/docs`. Fetch that first; treat
this page as the map, not the territory.

Nothing a person wrote, searches for or names stands in an address, where every proxy on the way
would keep it: a question that carries such text is a `POST` with a JSON body, changes nothing, and
is as safe to repeat as a `GET`. The addresses hold ids, dates and the server's own words.

[docs/architecture.md](architecture.md) explains *why* the API is shaped this way — the
PostIMAP split, how live updates reach a client, the message pipeline, threading. Read it before
building anything nontrivial on top of this API; the worked examples below assume it.

## Access

Every request under `/api` and to the MCP server at `/mcp` carries an OpenID Connect JWT from the
configured issuer as `Authorization: Bearer <token>`; without a valid one the answer is `401` with
`WWW-Authenticate: Bearer`. Four routes answer without a token: `GET /api/health` (readiness),
`GET /api/auth/config` (the issuer, the native client id, scopes and redirect URI a native app
starts its sign-in with), and `POST /api/unlock` with `GET /api/unlock/transport`, where a device's
secret is the proof ([unlock.md](unlock.md)). A token issued for longer than `auth.max_token_lifetime_seconds`, or
without `iat`, is a `401` too. A user an admin has disabled gets `403` with detail `user_disabled`,
and an event stream they hold open ends;
with `auth.auto_provision` off, a subject no user has gets `403` `unknown_user`. Any other `403`
is a request for something the caller does not own.

A native app sends `X-Device-Name: <name>` (UTF-8, at most 64 characters; longer is cut) on every
request, the name its sign-in is listed under. A sign-in that has been revoked gets `401` with
detail `device_revoked`, and its open event stream ends; a native app's token whose sign-in the
server cannot tell apart (see [architecture](architecture.md#which-sign-in)) gets `401`
`device_unrecognised`. A client treats either like any other `401`: it is signed out.

`GET /api/me` says who the token signs in as, whether they are admin, and what the token itself may
do (`access`: `mode` `full` or `scoped`, with `scopes` and the write limits `calendar_write_ids` and
`addressbook_write_ids`), and which areas beyond mail this server carries in full (`features`:
`calendar_contacts` once every route the phone apps' calendar and contacts screens call is here and
PostIMAP mirrors calendars and contacts; absent on an older server, which lists none). A caller sees
and acts on the accounts they added, and only those;
`/api/admin` (admins only) manages users.
[docs/architecture.md](architecture.md#access) has the model.

A **scoped access key** reaches only the routes and MCP tools its scopes (`calendar:read`,
`calendar:write`, `contacts:read`, `contacts:write`) open, listed in
[docs/access-matrix.md](access-matrix.md); anything else is `403` with
`{"detail": "scope_required", "scope": "<the scope that would open it>"}`, `scope` being `null` for
what only full access reaches. Over MCP a refused call is a tool error carrying the same JSON, and
`tools/list` shows only the tools the key may call. A key's writes can also be refused by the
handler: `403` `collection_not_writable` for a calendar or address book its write limit leaves
out, and `403` `scope_forbids_scheduling` for creating an event with attendees, giving one attendees, or editing,
reverting or deleting one that has attendees anywhere in it, in the master or in any overridden occurrence (a key never causes invitations, updates or cancellations). Every
refusal is recorded and alerts the key's user (`access_key_refused`), after their next unlock if
they are locked, see
[architecture](architecture.md#access-keys).

Beside the sign-in, every request presents a device session or an agent key; without one the
answer is 403 `device_required`, and 423 `locked` while the person's keys are not on the server.
Setting a person up, unlocking, devices, the Mail Key and agent keys are in
[unlock.md](unlock.md).

## Two ways a write can be wrong, and they behave differently

Most endpoints validate synchronously and reject a bad request outright: naming a folder that
does not exist to `POST /api/messages/{id}/action` with `action: "move"`, for instance, is a
`400`. The write never happens.

The pipeline configuration API is the one deliberate exception. A stage referencing a folder by
name or `special_use` is accepted even when nothing currently resolves it — `PUT /api/pipeline`
and `POST /api/pipeline/stages` both return `200`/`201` for such a document — because folders
arrive asynchronously as PostIMAP discovers them on an account that has not finished its first
sync yet. Rejecting the write would make it impossible to configure a pipeline for an account
before its folders exist. Instead:

- Every write endpoint under `/api/pipeline` still rejects outright anything that can never
  become valid later: an unknown stage type, an unknown effect or condition type, a duplicate
  `stage_id`. That class of error is a `400` exactly like everywhere else.
- An unresolved folder reference is reported as a warning on the `warnings` array of every
  document response (`GET`/`PUT /api/pipeline`, and every stage-mutating endpoint), and the same
  information is available standalone at `GET /api/pipeline/health` — one entry per stage per
  account it applies to, `ok` and not-`ok` alike.

A client that writes a pipeline stage and only checks the status code will believe a
misconfigured folder reference succeeded. Check `warnings` (or poll `/api/pipeline/health`) if
that distinction matters.

## Quickstart

Every example assumes the server is reachable at `https://mail.example.com`, with a token in `$TOKEN`
and an agent key in `$AGENT_KEY` ([unlock.md](unlock.md)); each `curl` below carries
`-H "Authorization: Bearer $TOKEN" -H "X-Agent-Key: $AGENT_KEY"`, left out for brevity. Straight at an
install of your own, without a proxy, it is `curl -k https://localhost:8080`: the server makes itself
a certificate.

### Add an account and watch its first sync

```bash
curl -X POST https://mail.example.com/api/accounts -H 'content-type: application/json' -d '{
  "name": "Personal", "imap_host": "imap.example.com", "imap_port": 993,
  "imap_user": "me@example.com", "imap_password": "hunter2",
  "smtp_host": "smtp.example.com", "smtp_port": 465, "smtp_user": "me@example.com",
  "smtp_password": "hunter2"
}'
# -> 201, AccountResponse with "id"
```

PostIMAP picks the account up without a restart. Poll sync progress:

```bash
curl https://mail.example.com/api/accounts/{account_id}/sync-status
```

`state` moves `created` → `syncing` → `active`, or `error`. `error` alone does not mean the
account is dead — PostIMAP retries unboundedly with backoff, and only `sync_state.last_full_sync`
being non-null tells apart "never once connected, needs a fix" from "worked before, having a bad
time now, usually self-heals." Watching a first sync in more detail is in
[architecture.md](architecture.md); the practical summary is that `folders_synced`/
`folders_total` on this response are the honest progress indicator, not a byte count.

### Add a CalDAV/CardDAV account, then a calendar or address book

```bash
curl -X POST https://mail.example.com/api/dav-accounts -H 'content-type: application/json' -d '{
  "name": "Nextcloud", "discovery_url": "https://cloud.example.org/remote.php/dav/",
  "username": "alice", "password": "an-app-password"
}'
# -> 201, DavAccountResponse with "id"
```

The field is `discovery_url`, not `url` — PostIMAP's own `dav_accounts.url` column (see the
consumer contract) is named differently from the request body this endpoint accepts.

PostIMAP discovers every calendar and address book already on the server under that account and
backfills them; `POST /api/calendars` and `POST /api/addressbooks` each create a new one instead:

```bash
curl -X POST https://mail.example.com/api/calendars -H 'content-type: application/json' -d '{
  "dav_account_id": "{dav_account_id}", "display_name": "Work", "color": "#0082C9"
}'
curl -X POST https://mail.example.com/api/addressbooks -H 'content-type: application/json' -d '{
  "dav_account_id": "{dav_account_id}", "display_name": "Contacts"
}'
```

### Set a provider key

Every AI task needs a key for whichever provider it names — `ai.provider`, `semantic.provider`,
`assistant.provider`, `orders.decide_provider`, `orders.write_provider` and `orders.read_provider`
(`openai`, `anthropic`
— not for embeddings — or `custom`; a bare-metal deployment can also fall
back to the `OPENAI_API_KEY`/`ANTHROPIC_API_KEY`/`CUSTOM_AI_API_KEY` environment variables instead
of storing one). Through the API, a key is write-only — it can be set and its presence checked,
never read back:

```bash
curl -X PUT https://mail.example.com/api/settings/ai -H 'content-type: application/json' -d '{
  "data": {"openai_api_key": "sk-..."}
}'

curl https://mail.example.com/api/settings/ai
# -> {"provider": "openai", ..., "openai_api_key_configured": true,
#     "openai_api_key_hint": "...ab12"}
```

An empty string clears a stored key. `provider: "custom"` also needs `base_url` set to the
compatible server's API base, on whichever task selects it (`base_url`, or `decide_base_url` /
`write_base_url` / `read_base_url` for orders) — the credential is shared by provider name, so one `custom_api_key`
write covers every task:

```bash
curl -X PUT https://mail.example.com/api/settings/ai -H 'content-type: application/json' -d '{
  "data": {"provider": "custom", "base_url": "https://example.test/v1", "custom_api_key": "..."}
}'
```

`GET /api/settings/providers` answers `{"providers": {"anthropic": {"configured", "hint"}, ...},
"breakers": [{"name", "state", "reason", "since", "retry_after"}], "usage_export": {"key",
"last_success_at", "last_error", "last_error_at", "pending"}}`: which keys are configured, the
circuit breaker of every AI task that has called a provider (`<provider>:<task>`, `state`
`closed`, `open` or `suspended` — a suspended one is a provider out of credit or rejecting its key),
and the token usage export to Elasticsearch — its key, the last delivery, the last request's error
while it fails, and how many usage rows wait to be sent. The export's key is written like a
provider key, as `elastic_usage_api_key` (an Elasticsearch encoded API key), and appears only here,
never in a category's own fields. The key of the optional second embeddings endpoint
(`semantic.fallback_base_url`) is written the same way, as `embedding_fallback_api_key`.

`settings/defaults.py` documents every other setting category (`ai`, `assistant`, `orders`, `retry`,
`pipeline`, `semantic`) and its default with a comment — that file is the authoritative list, not repeated
here.

### Edit the pipeline: write a rule as a stage

Spam classification and rules share one mechanism — see
["The message pipeline"](architecture.md#the-message-pipeline). Every user edits their own
document; a user with none starts from the template (classify, move spam to Junk, bundle orders).
A rule is a `match` stage: a
condition tree (`subject_contains`, `sender_domain`, `has_attachment`, `verdict_is` and more,
combinable with `all`/`any`/`not`) plus the effects to apply when it matches. `GET
/api/pipeline/stage-types` returns the full vocabulary as a JSON schema, so a client discovers it
rather than working from this list.

```bash
curl -X POST https://mail.example.com/api/pipeline/stages -H 'content-type: application/json' -d '{
  "stage_id": "archive-newsletters",
  "type": "match",
  "name": "Archive known newsletters",
  "config": {
    "when": {"sender_domain": "newsletter.example.com"},
    "effects": [{"move": {"special_use": "archive"}}]
  }
}'
```

`position` (omitted here, defaults to append) controls where in the stage order this lands —
stages run in order, and an earlier `halt: true` stage stops the rest -- but only for a message it
actually matched, not for every message the stage ran against. `GET
/api/pipeline/stage-types` returns every registered stage type's JSON Schema, generated from the
same Pydantic model the write path validates against, so it can never drift from what an actual
write accepts — fetch it before hand-writing a `config` blob. Try a stage against a real message
before trusting it:

```bash
curl -X POST https://mail.example.com/api/pipeline/stages/archive-newsletters/test \
  -H 'content-type: application/json' -d '{"message_id": "...", "origin": "live"}'
```

`/test` (and the whole-pipeline `POST /api/pipeline/test`) dry-runs against an existing message
with nothing applied or persisted — the same path the runner exposes for exactly that purpose.

Every write to `/api/pipeline` (`PUT` the whole document, or the per-stage `POST`/`PATCH`/`DELETE`)
accepts an optional `base_revision`: supply the revision your edit was computed against and get a
`409` on a stale write instead of silently clobbering a concurrent editor — the browser UI and an
agent editing at the same time, most notably. Omit it to write unconditionally.

A write is rejected with `400` when a stage's `accounts` names an account the caller does not own
(`foreign_account`) or somebody without the admin role aims a `webhook` effect
at an internal address (`internal_address`). A message named in a test must be on one of the caller's accounts, else `403`, and a
revision number belonging to another user restores as `404`. `GET /api/admin/pipeline/overview`
(admin) lists every user with their document's revision number, when it last changed and how many
of their runs failed; what is in it only its owner can open.

### Send matching mail to a webhook

A `match` stage can carry a `webhook` effect, to an address on the public internet; an
administrator's may also go to one inside the server's own network. Store the token first, then reference it by name in
a header:

```bash
curl -X PUT https://mail.example.com/api/secrets -H 'content-type: application/json' \
  -d '{"name": "CANTEEN_TOKEN", "value": "..."}'

curl -X POST https://mail.example.com/api/pipeline/stages -H 'content-type: application/json' -d '{
  "stage_id": "canteen",
  "type": "match",
  "name": "Forward the canteen menu",
  "config": {
    "when": {"subject_contains": "Guten Appetit"},
    "effects": [{"webhook": {
      "name": "canteen",
      "url": "https://example.com/api/canteen/mails",
      "headers": {"Authorization": "Bearer {{secret:CANTEEN_TOKEN}}"},
      "received_at_param": "received_at"
    }}]
  }
}'
```

The request body is the message's raw RFC 822 source, unmodified, with `Content-Type:
message/rfc822`; `received_at_param` adds the message's received time to the query string as an
ISO 8601 timestamp with offset. `name` identifies the destination: one delivery per mail per name.
A header whose name suggests a credential (`Authorization`, anything with `token`, `key`,
`secret`, `cookie` or `password`) must reference a stored secret, so a token is never written into
the rule itself.

A receiver that takes only short-lived tokens is called with one fetched when the delivery runs:
store the OAuth2 client's credentials as one JSON secret and reference it as `{{oauth:NAME}}`.

```bash
curl -X PUT https://mail.example.com/api/secrets -H 'content-type: application/json' -d '{
  "name": "INBOX_CLIENT",
  "value": "{\"token_url\": \"https://login.example.com/oauth/v2/token\", \"client_id\": \"forwarder\", \"client_secret\": \"...\", \"scope\": \"openid\"}"
}'
# the rule's header: "Authorization": "Bearer {{oauth:INBOX_CLIENT}}"
```

The token comes from the client-credentials grant (HTTP Basic client authentication; `scope` is
optional) and is kept in memory until `webhooks.token_refresh_margin_seconds` before it expires.
Replacing the secret replaces the token. A provider that refuses the client fails the delivery
with an alert, like any other `4xx`; one that is busy or unreachable is retried.

`header_match` and `header_exists` read the headers PostIMAP stores. It stores a header it parses
into a structure as `[object Object]`, which includes every `List-*` header (`List-Id`,
`List-Unsubscribe`) and `Content-Type`, so those cannot be matched until PostIMAP stores them as
text.

Rules act on arriving mail only. To send mail that is already there, oldest first, one after
another:

```bash
curl -X POST https://mail.example.com/api/webhooks/backfill -H 'content-type: application/json' \
  -d '{"name": "canteen", "since": "2026-08-01T00:00:00Z", "dry_run": true}'
# -> {"scanned": 61, "matched": 58, "queued": 58, "already_queued": 0, "truncated": false,
#     "next_cursor": null}
```

The scan covers every folder except Drafts, Trash and Junk, Archive and Sent included (a live rule pass skips those, a backfill does not); mail already moved to a glacier is not scanned. Drop `dry_run` to queue them. Calling again queues only what has no delivery yet. `truncated`
means `limit` (default 1000, at most 5000) stopped the scan, and `next_cursor` then marks where: send
it back as `cursor` in the next request, with the same `since`, `until` and `limit`, to continue
after the last message looked at. A request without it starts over from `since`.
`POST /api/webhooks/deliveries` with `{"name": "canteen", "status": "failed"}` shows what gave up.
`POST /api/webhooks/deliveries/{id}/retry` re-queues one failed delivery and
`POST /api/webhooks/retry-failed` with `{"name": "canteen"}` all of one webhook's; both send to the URL, method and
headers the rule has now, falling back to what was queued when no enabled rule carries the name.
All three cover the deliveries of the caller's own accounts; retrying another user's answers
`403`.

### AI providers

Whoever runs the server chooses the AI providers; mail of a person goes to one only once that
person agreed to its address. `GET /api/me/ai-providers` lists the addresses in use that concern
the caller, `agreed` being `null` while they have not answered:

```json
[{"address": "api.openai.com", "name": "OpenAI", "purposes": ["spam", "search"], "agreed": null}]
```

`name` is `null` for a server that is no known company: show the address. `purposes` are `spam`,
`search`, `orders` and `assistant`; show one you do not know as "other AI features". Answer with
`PUT /api/me/ai-providers` and `{"answers": {"api.openai.com": true}}`, which returns the list again.
Only addresses in use are taken (409 `provider_changed`: read the list again and ask anew), and an
agent key is refused (403 `person_only`). An answer can be changed at any time.

- An answer is about the address. Another model or key at the same address asks nothing; another
  address does, under whatever provider name.
- Until the person agreed, and after a no, everything else works: rules sort the mail as it comes,
  search by meaning answers 503 `semantic_unavailable`, the assistant refuses a message with 409
  `provider_not_agreed`, orders are not collected. After a yes, mail that came in meanwhile is
  checked for spam, embedded and looked through for orders.
- A chat on the caller's own Anthropic key needs no agreement.
- The list may change with every `settings.changed`; `ai_providers.changed` says that the person
  answered on another device.

### Search semantically

```bash
curl https://mail.example.com/api/embeddings/search -H 'Content-Type: application/json' \
  -d '{"q": "that invoice about the conference trip", "received_after": "2026-01-01T00:00:00Z"}'
```

What is searched for goes in the body, for both searches: a proxy on the way writes addresses of
requests into its log. A search changes nothing on the server and can be repeated.

Complements `POST /api/search` (field- and folder-scoped text matching, ranked by field tier then
newest first, cursor-paginated with `folder_ids`/`fields`/`before`, plus an exact `total`) rather
than replacing it — semantic search wins on a half-remembered topic with none of the same words,
full-text wins on a known sender or an exact phrase; both accept `folder_ids` to scope to a set of
folders, enforced in the query itself, and `received_after`/`received_before` (inclusive) to narrow
the time window — on semantic search before the results are tiered, so the tiers are drawn within
the window. Full-text results are always ordered by field tier, then newest first.

Both search only the caller's own accounts. `account_id` narrows to one of them; an account or folder
of someone else's matches nothing. `before` takes the `next_cursor` of the page before and nothing
else (anything else is `400`); it stays valid when the message it points at is deleted meanwhile.

Both answers carry `catching_up`. It is true while the search does not hold everything yet, as for a
while after a longer outage or during a mailbox's first sync: mail can be missing, older mail first,
so a client says so beside the results instead of "nothing found". The MCP tools `search_mail` and
`semantic_search_mail` answer `{"results": [...], "catching_up": false}`. When no search process
answers, both routes give `503` with the detail `search_unavailable`, and so do
`/contacts/recent`, `/contacts/groups` and `/contacts/photo-index`; `POST /contacts/search` then
offers the address book alone.

Semantic search is single-page and has no tuning parameters. When the query cannot be embedded
in time (the provider rate-limits twice, errors, times out, or none is configured) it answers `503`
with the detail `semantic_unavailable`; a client keeps showing its text results then. Each result carries `tier`: `1` for
a likely match, `2` for a less likely one. The response lists tier 1 first, then tier 2, each
newest first (a message without a date last); anything less related than that is left out, and a
query with three or fewer candidates is all tier 1. Tiers are relative to the query's own score
spread (the best hits against the median candidate, over the 400 nearest), so a similarity score
is deliberately not returned.
Coverage is never assumed complete: `GET /api/embeddings/status` reports `reachable` (what search
can actually return) against `in_scope`, plus `unreachable` and `shadowed` for a join drift that
would otherwise show up only as an empty search; `POST /api/embeddings/backfill` enqueues whatever
is missing rather than waiting out the periodic reconciler. `active` says whether this model is
the one currently serving search (as opposed to a migration target still being filled), and —
only for an unscoped query naming a model that isn't active — `cutover_ready`/
`cutover_blocked_reason` say whether that migration is ready to switch search over and why not
when it isn't; 100% coverage is not the bar, since a real mailbox always has a few messages that
permanently fail to embed.

## The assistant

`/api/assistant` is a model that reads and changes the caller's own mail, calendar, contacts,
orders and rules, in chats kept on the server. A client sends words and button presses and draws
what comes back; it never runs a tool, never builds a sentence about what happened and never
decides whether something needs a yes. The work runs on the server whether or not a client stays
connected, so a chat continues on any device.

### A chat is a list of items

`GET /assistant/chats/{chat_id}/items` returns the transcript as items, each with a `kind` from a
closed set. Every item carries `id`, `chat_id`, `seq` (its place in the transcript), `version`,
`run_id`, `created_at`, `updated_at` and `fallback_text`.

| `kind` | What it is | What a client draws |
|---|---|---|
| `user_message` | What the person wrote | `text`, `attachments`, and on a chat's first message the `chips` of what it was opened on |
| `assistant_text` | The assistant's words | `text` as restricted Markdown, `[[chip:N]]` markers replaced by `chips[N]`, `sources` as a quiet line under it; `streaming` while it grows |
| `activity` | What it is looking at | `summary` as one line; `steps` unfold it, each a sentence with chips; `external` marks a step that sent something off the server (a web search, its query in the sentence) |
| `receipt` | Changes that were made | One row per change: `icon`, `sentence`, `chips`, `status` (`ok`, `failed` with `error`, `undone`), and Undo where `can_undo` |
| `confirmation` | Changes waiting for a yes | `title`, `rows` (imperative `sentence`, `chips` of `total_count` things, `changes` as field/before/after for an edit), tick boxes when `selectable`, `warnings`, the `actions` as buttons |
| `send_preview` | A mail waiting to be sent | From (`from_identity`, changeable among `from_options`; `identity_id` null for the account's own address), `to`/`cc`/`bcc` with `known: false` marked, `subject`, `body_text`, `attachments`, `warnings`, the `actions`; after Send, `outbox_id` and `undo_send_until` for the ordinary undo-send (`POST /outbox/pending/{outbox_id}/cancel`), which turns the item `cancelled` |
| `rule_proposal` | A change to the rules waiting for Accept | `title`, each of `rules` as `sentence_before`/`sentence_after` (JSON and `diff` for a details view), `accounts`, `test`, `warnings`, the `actions` |
| `secret_request` | The assistant needs a value only the person has | `prompt`, a masked field labelled `field_label`, Save (`PUT .../secrets` with `secret_name`), `help_url` |
| `connection_test` | A sign-in test of an account being set up | One row per half (`incoming`, `outgoing`, `server`, `folders`) with `status` and `text`; on `passed`, the `account` chip and the first sync's `folders_synced` of `folders_total` |
| `summary_divider` | Earlier messages were summarised for the assistant | `text` as a thin divider, `note` under it, `summary` on request; everything above stays in the transcript |
| `notice` | A line from the app itself | `text` by `level`; `code` says which (`stopped`, `step_limit`, `allowance_low`, `allowance_exhausted`, `unavailable`, ...); `actions` where it asks something |

Three rules keep an older client working as this grows:

- An item whose `kind` it does not know is drawn as its `fallback_text`.
- A chip whose `kind` it does not know is drawn as its `label` and opens nothing.
- Fields are only ever added. An enum value it does not know (a state, a status, an icon, a
  warning code) is drawn as the neutral case.

`assistant_text` is the only text a model wrote. Every other sentence, label, chip and warning is
written by the server from the call it made or is about to make, so where the two disagree the
card is right. A client renders no image and no HTML from `text` and loads nothing from another
server for it.

### Chips

A chip points at one real thing and is labelled from that thing: `kind`, `id`, `label`, `detail`,
and `missing` when the thing is gone (drawn greyed, opens nothing). What `id` names and where to
read more:

| `kind` | `id` | Read more | Also set |
|---|---|---|---|
| `mail` | message id | `GET /messages/{id}` | `account_id`, `folder_id`, `date` |
| `thread` | id of one message of the conversation | `GET /messages/{id}/thread` | `account_id` |
| `event` | calendar object id | `GET /calendar/events/{id}` | `collection_id` (its calendar), `recurrence_id`, `starts_at`, `ends_at`, `all_day`, `color` |
| `contact` | contact id | `GET /contacts/{id}` | `collection_id` (its address book), `address` |
| `order` | order or ticket id | `GET /orders/{id}` | |
| `rule` | the rule's `stage_id` | `GET /pipeline` | `detail` is the rule as a sentence |
| `folder` | folder id | | `account_id` |
| `account` | mail account id, or DAV account id when `dav` | | `address` |
| `calendar`, `addressbook` | collection id | | `color` |
| `secret` | the secret's name | | never a value |
| `link` | | | `url`, shown before it is opened |

An event or contact chip carries enough to draw its row, and the two read routes are enough for a
read-only sheet on a client that has no calendar or contacts screen.

### Talking

- `POST /assistant/chats` opens a chat from a `starter`: `blank`, `mail` (an open mail, with an
  `intent` of `ask`, `summarise`, `draft_reply`, `add_to_calendar` or `add_to_contacts`, the
  last adding the mail's sender to the person's contacts with what the signature says), `rule`
  (with or without a mail), `setup_mail`, `setup_dav` or `fix_account`. The server turns the starter into the
  assistant's instruction; a client sends none. With `text` the assistant starts at once, and
  `secrets` (`[{name, value}]`) are stored first. A setup chat starts at once without `text`
  too, the assistant speaking first, so "Add account" is one request: `setup_mail` with the
  address alone, after which the assistant says what the provider needs (an app password for
  Gmail, say) and asks for the password through a `secret_request`; or `setup_dav` with the
  person's own words as `text` ("add my Nextcloud calendar"), after which the server's address
  and the sign-in name are settled in the chat and only the password goes through a key field.
  `url` and `username` on a `setup_dav` starter, and `secrets` on any, are still taken. The
  server adds the starter's instruction for the model only; it never writes a message in the
  person's name.
  A `mail` starter with the intent `ask` waits for the person's own words. For `summarise`,
  `draft_reply`, `add_to_calendar` and `add_to_contacts` the server's instruction already names
  the wish, and a client that wants the assistant to start at once opens the chat with a
  visible first message as `text`, in the person's name: the iPhone app sends "Summarise this mail.", "Draft a reply to
  this mail." and "Add this to my calendar." The server accepts any text there.
  `client_id` makes a repeat answer with the chat the first request made; it needs `text`.
- `POST /assistant/chats/{chat_id}/messages` says something: `202` with the message as its item.
  `409 run_active` while the assistant is still working (stop it first), `429
  allowance_exhausted`, `503 assistant_unavailable`, `403 assistant_disabled`; a refused message
  is not stored, so the client keeps the text. `client_id` makes a repeat safe. `timezone` is the
  device's IANA zone.
- `POST .../stop` ends the run. What was changed stays, as receipts, and a `stopped` notice says
  how far it got.
- `POST .../compact` summarises earlier messages for the assistant now, refused like a message
  (`429`, `503`, `403`). It also happens by itself between two runs once the model's view of the
  chat passes `assistant.compact_at_tokens`. The transcript is never shortened.

A chat's `status` is `idle`, `running`, `waiting` (an item waits for the person:
`waiting_item_id`) or `failed`. A run that has made `assistant.max_steps_per_run` model calls
pauses with a `step_limit` notice offering `continue` and `stop`.

### Answering a waiting item

A `confirmation`, `send_preview`, `rule_proposal`, `secret_request` or `notice` that waits lists
its buttons in `actions` (`id`, `label`, `style`). Pressing one is

```bash
curl -X POST https://mail.example.com/api/assistant/chats/$CHAT/items/$ITEM/answer \
  -H 'content-type: application/json' -d '{"decision": "approve"}'
```

with `decision` set to the action's `id`. `approve_selected` names the ticked rows in `row_ids`;
`send` may pick the sender with `from_identity_id`; `decline` on a send preview removes its draft.
The first answer wins, from whichever device: a later one gets `409` with
`{"detail": "already_answered", "item": {...}}`, the item as it now is, and every client sees the item
change through `assistant.item`, with `answer` saying which decision, when and from which
sign-in. An approved change is carried out at once, while other items of the same turn may
still wait. Each thing an approval covers is checked against how it is at that moment; one that
changed meanwhile is left alone and its row says so (`outcome: skipped`). An item nobody answers
turns `expired` after `assistant.confirmation_expiry_hours`, and nothing is changed; an answer
after that time gets the `409` with the item `expired`. Sending a
chat message while an item waits declines it.

Which changes wait is decided by the server from the kind of change (`assistant/policy.py`):
what reaches another person (a mail, an invitation, an answer to one), what is destroyed for good,
any change to the rules and settings that go on acting by themselves always wait; a call that
brings what the model's calls of one kind in the same run change past
`assistant.bulk_confirm_threshold` things waits; everything else waits only
while the caller's `assistant.ask_before_changes` setting is on. That switch, and
`assistant.show_technical_details`, are ordinary user settings: `PUT /settings/assistant`, synced
by `settings.changed`.

A warning on a waiting item is `{code, level, text}` with `level` `caution` or `danger`, and for a
rule the `stage_id` it is about; `text` is what to show. A rule proposal may carry any effect a
hand-written rule may. What makes it safe is that it exists only after `accept`, and that its
warnings say what it would do: `permanent_delete`, `webhook`, `notify`, `too_broad` (with the
share of the newest mails it would have caught), `shadowed` (an earlier rule stops the mail
first), `misses_origin`. Only what a hand-written rule would also fail is refused outright.

`POST .../items/{item_id}/undo` takes back rows of a receipt where `can_undo`: a move, a flag, a
tag, something the assistant created, a change to a contact, a change to the rules, a line it
added to its notes, a send inside its undo window (`undo_until` on the row). Other edits are not
undoable, and a draft's row stops being undoable once the draft is sent. Rows of one receipt that
share a `call_id` were made by one call of the assistant's. A failed activity step says why in
`error`.
`GET .../items/{item_id}/details` returns the calls, model and token counts behind an item.

### Secrets

A value typed into a key field travels in exactly two requests: `secrets` of `POST
/assistant/chats`, and `PUT /assistant/chats/{chat_id}/secrets` with `{"name": ..., "value": ...}`
(the person's own Anthropic key, `PUT /me/assistant-key`, is the one other value no response
carries). It
is stored encrypted and used by the server to create or test an account. No response, item, event
or model input carries it: `GET .../secrets` and the `assistant.secrets` event list `name`,
`state` (`set`, `used`, `expired`, `removed`, or `refused` for a value a server turned down at
sign-in), `used_for` and timestamps. The first secret of a setup is named `password`; further
ones are named by the person, and a new value saved under a refused name replaces it. A secret
not used by an account within `assistant.secret_lifetime_hours` is forgotten. A chat message sent
while a `secret_request` is open and is what the chat waits on (no message of the person's and no
question of the assistant's came after it), and that looks like the value asked for (one word
mixing letters with digits or symbols that is not an address, a server with a port or path, or a
lowercase sign-in name; or a Google app password), is kept as that secret instead, never reaches
the model, and a `secret_in_message` notice says so; the message's item reads as a password kept
in the key field. The notice's action `not_password` (answered like any item, and never making
the chat wait) drops the value, opens the key field again and has the assistant ask what was
meant. A retry with the same `client_id` answers with the item already stored.

### Keeping a chat current

Every insert or change of an item raises the chat's `version` and stamps the item with it. Live,
each arrives whole as `assistant.item` on `/events`; a client replaces what it holds for that
`id` unless it already holds a higher `version`. After a reconnect that could not replay, or a
`resync`, `GET .../items?since_version=N` returns exactly what was added or changed since N.
`since_version` returns every change, however many; `before_seq` pages back through a long
transcript. A growing `assistant_text` arrives as repeated
`assistant.item` events, each with the whole text so far.

| Event | `data` |
|---|---|
| `assistant.chat` | `{chat}`: a chat was opened or its row changed (title, status, preview) |
| `assistant.chat_deleted` | `{chat_id}` |
| `assistant.item` | `{chat_id, item}` |
| `assistant.secrets` | `{chat_id, secrets}`: names and states |
| `assistant.notes` | `{updated_at}`: the caller's notes changed |

All five go to the chat's owner only. Their schemas are in
[`api-contract/sse-payloads.json`](api-contract/sse-payloads.json).

### Around the chats

- `GET /assistant` says whether the assistant can answer the caller (`available`,
  `unavailable_reason`: `no_provider_key`, `provider_unsupported` -- a provider the assistant does
  not speak, or `custom` without its address -- or `disabled_for_user`), which `provider` their words and mail go to
  (`Anthropic`, `OpenAI`, or a custom server's host name) and whether the caller has yet to agree to
  it (`provider_notice_pending`; a message is answered 409 `provider_not_agreed` until then). A client
  asks through [AI providers](#ai-providers). Writing the `provider` shown to the user setting
  `assistant.provider_notice_acknowledged_provider` (`PUT /settings/assistant`) agrees to that one
  provider as well. It also says whether web lookup is on
  (never on an OpenAI-compatible provider, which has no web search the assistant uses),
  the caller's `allowance` (`limited`, `used_fraction`, `exhausted`, `resets_at`, and `used_eur`,
  what the counted chats cost this month in euros), `own_key` (`configured`, `hint` -- the last
  four characters -- `used_eur` on that key this
  month, and `applies`, false while the assistant runs on an OpenAI-compatible provider, which
  does not use a key of one's own) and how many chats wait. Euros are estimated from the tokens and the prices in
  `model_prices` (config), for display only; `null` means a model used has no price there.
- `PUT /me/assistant-key` with `{"key": ...}` stores the caller's own Anthropic key, sealed
  with their own key;
  `DELETE /me/assistant-key` removes it. Both answer the `own_key` shape above, never the key.
  With a key and the assistant on Anthropic, the caller's chats are billed to it,
  `allowance.limited` is false, and their use is recorded under the purpose `assistant.own_key`;
  on another provider a stored key is kept but not used, and `PUT` answers `409
  own_key_not_used`. Before storing, Anthropic is asked whether the
  key may use the assistant's model: `422` `{"detail": "key_refused", "provider_said": ...}` when
  it refuses (nothing is stored), the same answer with `provider_said` null for a key containing
  whitespace or a control character (not sent to Anthropic at all), `429 rate_limited` with
  `Retry-After` past `assistant.own_key_checks_per_minute` checks of one person in a minute. A refused or
  rate-limited personal key is told to that person in their chat, the provider's words included.
  Full access only; a scoped access key cannot reach either route.
- `GET`/`PUT /assistant/notes` is what the assistant keeps in mind about the caller, as plain
  text they can edit, in two parts: `body`, written by the person, and `assistant_body`, the lines
  the assistant added itself (each one a receipt row with Undo; it asks first while
  `ask_before_changes` is on, and whatever the switch once the model has read words the caller
  did not write since their last message). A `PUT` leaves a part it omits (or sends as null) as it is, so saving one part never overwrites the other. The
  model reads the two apart, the assistant's own lines as its notes and never as the person's
  instructions.
- `POST .../attachments` uploads an image or PDF for a later message's `attachment_ids`. `403
  assistant_disabled` when the assistant is off for the caller; `413` past `max_attachment_bytes` or
  once the chat holds `assistant.max_attachments_per_chat` files.
- `GET /admin/assistant/users` and `PATCH /admin/assistant/users/{user_id}` (admin) show each
  user's allowance and use in tokens and euros (`used_eur_this_month`, `used_eur_last_month`,
  priced as above; the use this instance's key paid), whether their `own_key` pays for their
  chats, and set `enabled` and `monthly_allowance_tokens`. No admin route returns a chat.
- **A chat waiting for its person raises an alert** of kind `assistant_waiting` for its owner,
  on the System channel: when a run stops on a card or at the step limit. Its `url` is
  `/assistant?chat=<chat id>`, its `title` names the chat and its `body` what the card asks. It is
  dismissed (and withdrawn from devices like read mail) once the chat stops waiting -- answered on
  any device, expired, stopped, failed -- or is deleted. A client already showing that chat
  leaves the notification out.

## Endpoint groups

One line each; the OpenAPI document has every parameter, every response field, every status
code. Everything is under `/api` and every id is a UUID unless noted.

| Group | Prefix | What it's for |
|---|---|---|
| Identity | `/me`, `/me/sign-ins`, `/me/access-keys`, `/auth/config` | Who the token signs in as (`user_id`, `email`, `display_name`, `role`, `access`) and the server's `features`; the caller's own access keys, read-only (`GET /me/access-keys`, same shape as the admin list); the caller's own sign-ins (`kind` `phone`, `browser` or `machine`, `name`, first and last seen, `revoked_at`, `current` for the one making the request) and `POST /me/sign-ins/{id}/revoke` for one of them (`403` for someone else's), which removes the device it belongs to as well unless it is the caller's own ([unlock.md](unlock.md)), or `POST /me/sign-ins/current/revoke` for the one making the request (what a phone app calls at sign-out; `400` for a machine client). Revoking a sign-in deletes the push subscriptions registered under it; the sign-in parameters a native app starts from, answered without a token |
| Admin | `/admin` | Admins only: users (`GET`, `POST` one ahead of their first sign-in by token `subject`, `PATCH` `display_name`/`role`/`disabled`; the owner can be neither demoted nor disabled; `DELETE` removes a user with their mail and DAV accounts and every row of theirs, `400` for the owner or oneself, `409` while the glacier holds mail of theirs, unless `?with_archive=true` removes that too; their keys and the mailboxes they set aside, marked by `parked_for` in the list, go with them), a user's subjects (`POST /admin/users/{id}/subjects` with `subject` and optionally `label`, `access` `full` (the default) or `scoped`, `scopes` and the write limits `calendar_write_ids` / `addressbook_write_ids` (null: every collection), `409` if the subject is taken, `422` for a grant that cannot be stored (`unknown_scope`, `full_access_carries_no_scopes`, `calendar_limit_needs_calendar_write`, `addressbook_limit_needs_contacts_write`), for a write scope the key did not hold before when the request does not say where it may write (`calendar_limit_required`, `addressbook_limit_required`; `null` names every collection) or for a limit naming a calendar or address book that is not the user's own (`unknown_collection`); `PATCH /admin/users/{id}/subjects/{subject}` changes `label`, `access`, `scopes` or the limits and answers the key — `access: full` without scopes clears them, dropping a write scope clears its limit, `400` for the subject the request itself signed in with; `GET /admin/access-keys`, `?user_id=`, lists every key (a scoped subject, or one with a label or a machine sign-in) with its grant, its sign-in, when it was last seen and last refused; `DELETE /admin/users/{id}/subjects/{subject}`, which also revokes that subject's phones and machine clients, `400` for the subject the request itself signed in with), every sign-in (names and labels of other people's sign-ins and keys are `null`: they are sealed for their person) (`GET /admin/sign-ins`, `?user_id=`, `?kind=machine` for the access keys), `POST /admin/sign-ins/{id}/revoke` and `POST /admin/users/{id}/sign-out` (every sign-in of a user, answering `{"revoked": n}`), and `GET /admin/accounts`, per person how their mail and calendar accounts are doing (`user_id`, `locked`, and per account `kind`, `is_active`, `state`, `error_class`), never what they are called. Nothing here returns mail, events or contacts |
| Accounts | `/accounts` | Create, update, delete, list; folder listing; sync status and manual sync trigger. `PATCH` accepts `glacier_enabled`/`glacier_auto_days` (`409` disabling while it still holds mail); `PATCH` also accepts `imap_user`, the mailbox login (`imap_host` and `imap_port` stay fixed at creation): `501` on a PostIMAP older than 1.12.0, nothing happens when it names the login the account already has, and sync restarts when it changes; folder listing includes the one synthetic glacier folder (`kind: "glacier"`) once enabled; `glacier_sweep_last_refusal` names why the automatic sweep's last tick skipped this account, null once a tick actually proceeds — see [architecture.md](architecture.md#glacier-storage) |
| Identities | `/identities` | An account's addresses to send as — create, update, delete, list (optionally scoped by `account_id`); at most one default per account, enforced at the database level. `POST /outbox`'s `identity_id` resolves through these, and a send carries the identity's display name on its From line. `POST /identities` for an address the account already has (any case) answers with that identity, given the request's `display_name` and, when `is_default` is true, made the default, rather than a second one. Creating an account (`POST /accounts`, or through the assistant) also creates its default identity: the first sign-in name that is an address, under the name the owner's other identities use most, else the owner's own name where it reads as a person's |
| DAV accounts | `/dav-accounts` | CalDAV/CardDAV server connections, mirrored the same way a mail account is — create, update, delete, list with each account's collections, manual sync trigger. An account in `state` `error` carries `state_problem`, what PostIMAP's free-text `state_error` says went wrong: `sign_in_refused` (a 401 or 403, or the words a refusal is reported in), `account_not_found` (no principal shown, what a refused sign-in reads as without a status), `unreachable` (the network errors of the sync's fetch and socket layers) or `unknown`; `null` in every other state. The discovery URL goes under `discovery_url` (see the Quickstart example below — the underlying `dav_accounts.url` column is named differently). Every route under this and the four groups below answers `501` until PostIMAP reports `service_version >= 1.6.0` |
| Calendars | `/calendars`, `/calendar/links`, `/addressbooks` | Calendar create/update/delete/list, merged with local prefs (colour, invitation intake, linked identity, and a reminder default: `default_reminder_minutes`/`reminders_enabled` are the raw per-calendar override, `null` meaning inherit the global `settings.calendar.default_reminder_minutes`; `resolved_default_reminder_minutes` is the two already resolved together, `null` meaning no default reminder at all; `notify_reminders`, "Reminders from this calendar", is whether its events remind the person at all, on every device — on unless the calendar is `read_only` until somebody sets it, and a `PATCH` with `null` puts it back on that default); deletion destroys every event in it on the server, so `DELETE /calendars/{id}` requires a `confirm_event_count` query parameter the same way folder deletion does. `/calendar/links` reads and replaces the whole identity-to-calendar mapping as one document, optimistic on `base_revision`. `/addressbooks` creates and lists address books |
| Calendar events | `/calendar/events` | List of one month (`month=YYYY-MM`) or of a range of days (`start` and `end`, ISO days, `end` the first day not listed, at most 100 days; exactly one of the two forms, else `400`), same response either way, with recurring series expanded to instances, each carrying its own `rrule` (`null` when it doesn't repeat) and its own `recurrence_id` naming that occurrence as an absolute instant (`20260910T080000Z`, or a bare day for an all-day one) — the value every per-occurrence fetch, edit, delete and RSVP names it by; the list's own optional `tz` query parameter (an IANA zone name) windows the month against local rather than UTC boundaries, so an event stored close to midnight on the edge of a month lands in the month a browser grouping by local time actually asks for (the web client always sends its own zone) — omit it and the window is the UTC month (or UTC days); every instance carries `source_message_id`, the invitation mail it was imported from or last updated by or the mail a create named, `null` when no mail in the caller's own accounts did so or that mail is gone; `url`, the event's own link (the iCalendar `URL` property), only when it is an `http`/`https` address; each reminder's `id` and `fires_at` (below); and `reminds`, whether this occurrence reminds the person at all: it carries a reminder, is not cancelled or declined, is not an unanswered invitation whose mail is in Junk or has a spam verdict, its organizer's cancellation by mail is not waiting for the person to confirm, and its calendar is offered (`is_enabled`) with `notify_reminders` on — a hidden calendar still reminds; `held_change`, `change` or `cancellation` when the organizer changed or cancelled this occurrence (or its whole event) by a mail still waiting to be confirmed, the newest such mail speaking, else `null` — a mail in Junk or with a spam verdict, or one deleted, holds nothing; detail (`tz` as on the list, for all-day reminder times); create (`uid`, optional: your own stable identifier for the event, letters, digits and `._@:+=-`, at most 200 — with it the create is idempotent per calendar, an event already holding that uid in that calendar being answered as it is, with `200` instead of `201` and nothing changed or sent, so a retry never makes a second one, and `409` `uid_in_use` for a scoped key naming the uid of an event it can see in another calendar; `tz`, an IANA zone name, binds `dtstart`/`dtend` to a named zone rather than only a fixed UTC offset: their *wall-clock reading* is kept and the zone replaced, so send the local time as entered rather than the instant it converts to — rejected with `400` for an all-day event or an unrecognised zone); edit with `scope=this\|following\|all` (`following` — splitting a series in two — is rejected with `422`, not implemented; `tz` in an edit is also rejected with `422` rather than silently ignored, since it is not applied — an edit keeps whatever zone the event is already bound to and writes its new instants against that, so a recurring series stays correct across a daylight-saving change without one; `rrule` left out of the request leaves an existing repeat untouched, an empty string removes it — the two need to read differently since `null` already means "unchanged"); `reminders` (a whole-list replace of the event's own DISPLAY alarms — `null` means unchanged on an edit, `[]` removes every one; each entry sets exactly one of `offset_minutes` (iCalendar's own sign convention, negative before the start) or `at`; read back, each also carries `fires_at`, when it fires in UTC, and `id`, the reminder id naming that one firing — `mvr-` + 32 hex characters + `@` + `fires_at` as `YYYYMMDDTHHMMSSZ`, the same id the reminder's push carries, changing when the event moves; both are `null` for an absolute reminder on an occurrence of its series other than the first one starting at or after it, and on a series' master read as a whole; sent back on a write they are ignored. A timed occurrence's reminder fires at its start plus the offset in elapsed time; an all-day one's at midnight of its first day in the person's zone plus the offset read as a wall-clock time there, the zone being the request's `tz`, else UTC. The recipe and its vectors: `calendar/reminders.py`, `tests/fixtures/reminder_ids.json`) and `transparency` (`opaque`/`transparent`, RFC 5545's free/busy flag) round-trip the same way on every one of these, as does `url` (an `http`/`https` address; on an edit `""` removes it); a create may name `source_message_id`, a mail in one of the caller's accounts the event is made from (`404` when there is no such message), which the event then reads back; `attendees` on an edit replaces the guest list of the whole series (`422` with `scope=this`), only on an event the calendar's linked identity organizes or that has no organizer yet, which then gets that identity (`409` otherwise, or when the calendar has no identity); a guest who stays keeps their answer, `[]` removes every guest and the organizer with them; delete/cancel; `POST /{id}/occurrences/{recurrence_id}/revert` (optional body `{notify}`) drops that occurrence's stored exception so it follows its series again — everything the exception held, a moved time, a title, its own reminders and answers, goes with it — and answers the occurrence as it now reads; one that already follows its series is answered as it is, nothing written or sent, `404` when the series has no such occurrence. **Mail to guests:** only for an event the calendar's identity organizes, and only with `notify` true (the default) on the create, edit, delete or revert — `false` stores the change and mails nobody: an invitation on create and to guests an edit adds, a cancellation on delete and to guests it removes, an update to the guests who stay when an edit or a revert changes what they see — never for a change of only `reminders`, `transparency` or `calendar_id`, which are the person's own side, also when the other fields come back unchanged with them. A guest's own copy (the identity is an attendee, not the organizer) mails nobody on any edit. The answer of a create, edit or revert carries `mailed: {invited, updated, cancelled}`, the addresses each kind of mail went to (empty lists when none), `null` on every read; a delete answers `200` with `{mailed}` alone, its cancellation in `mailed.cancelled`. `POST /{id}/respond` records an RSVP and sends the `METHOD:REPLY` over the linked identity's outbox, its `comment` both in the REPLY and in the mail's text; `send_reply: false` records the answer without mailing the organizer; `reminders` (as on an edit; `null` leaves them) are the person's own reminders for what they answer — the occurrence named by `recurrence_id`, else the series — stored on their copy and never part of the reply; an answer to an occurrence (or a whole event) whose `held_change` is set is refused with `409` and a sentence saying what to do first, nothing written or sent, until that mail is confirmed. Every write here — create, edit (into the event's calendar and, for a move, the target), delete, revert and respond — is refused with `400` `This calendar is read-only` for a calendar whose `read_only` is true, and nothing is written or sent. Every list answer carries `sync_token`, minted before anything was read. **Search:** `POST /calendar/events/search` with `{q, attendee, from, to, tz, limit, cursor}` finds events in every calendar the list covers, hidden ones included (`calendar_hidden`), in every year: `q` (at most 200 characters) in the title, place, notes, or a guest's or the organizer's name or address — case and runs of whitespace ignored, folded and escaped stored text read as it shows — and, given `attendee` (repeatable), one of those addresses as a guest or the organizer; at least one of the two, else `400`. `from`/`to` (days, read in `tz`) bound which occurrences count. One hit per event: a series is its next occurrence not yet over, else its last one, with its `rrule` and the `recurrence_id` of that occurrence (an occurrence matched on its own, renamed or with its own guest, is that occurrence); each hit carries `match: {field, text}`, `field` one of `title`, `place`, `notes`, `guest`, `organizer` and `text` what a result shows for it (the notes around the match, a person as `Name <address>`), `upcoming`, and the calendar's own answer as `partstat`. Hits come upcoming first, nearest first, then past, newest first; `limit` 1–100 (default 25), `next_cursor` reads on, `truncated` says the search ran out of time before every candidate was read. **Changes:** `GET /calendar/events/changes?since=<sync_token>` answers, for every calendar the list covers, `changed` (events created, edited or moved between them, each with `object_id`, `calendar_id`, `uid`, `recurring`, `all_day` and `start`/`end`, the span its occurrences fall in — an all-day one's as days at midnight UTC, both `null` for a series and for an event not parsed yet: re-read every day held), `removed` (ids deleted, or moved to a calendar the list does not cover), `calendar_ids` (the calendars the list covers now: drop what is held of any other, read one not held whole) and the next `sync_token`; a change near the token's moment may come again. `410` and `400` as on `/contacts/changes` |
| Invitations | `/calendar/invitations` | The message-shaped view of `calendar/intake.py`: `GET /{message_id}` returns the parsed invitation plus its intake status, running the same decision live for a message intake never saw, and for a `REQUEST` what its time overlaps (`overlaps`, below); `POST /{message_id}/import` imports it (or retries a failed import) into a chosen calendar, `400` `This calendar is read-only` for a read-only one. `GET /calendar/invitations` lists everything that waits for the caller, `items` each kind in turn and by `start`: `needs_answer`, an event in a calendar with a linked address, offered and writable, whose own answer is needs-action on an occurrence ending after now and starting within twelve months, once per event at the first such occurrence (a series once, `recurrence_id` and `rrule` naming where; an occurrence answered apart from its series counts by its own answer); `pending_review`, a change (`REQUEST`, `start`/`end` the time it proposes, `old_start`/`old_end` the time held now) or cancellation (`CANCEL`, `start`/`end` the time it cancels) that came by mail for an event already held and is not applied, the newest mail per occurrence, until a newer change is held or the event is gone — while it waits (and its mail is not in Junk or with a spam verdict) it stands for the answer owed on the occurrence it changes, which is then not listed as `needs_answer` and not counted twice; `unfiled`, an invitation that reached no calendar (`status: unlinked`) or whose import the server refused (`failed`, with `error`), until its UID is in one of the caller's calendars. Mail items name their live `message_id` and sender (`from_addr`) and are applied with `POST /{message_id}/import`; a single event or occurrence leaves the list once it has ended. Every item carries `item`, the key `POST /calendar/invitations/set-aside` takes (`event:<object id>` or `mail:<account id>:<msg_key>`), `overlaps`, `set_aside` and `from_spam` (its mail is in Junk or has a spam verdict); `count` is the items neither set aside nor from spam, and `GET /calendar/invitations/count` answers it alone. `POST /calendar/invitations/set-aside` `{items, set_aside}` sets items aside or back for the caller on every device and answers the new `count` (`422` for a key the list never makes, `404`/`403` for an event or mail account not the caller's); an answer to the whole event or an import ends an item's "Not now". **`overlaps`**, here and on every event instance whose own answer is `needs-action` or `tentative` (`null` on the others), is the first three, by start, of the other events in the caller's shown calendars (offered and not hidden) that take the time: busy (not `transparent`), timed, not cancelled, not declined; an all-day invitation overlaps nothing (`calendar/overlaps.py`) |
| Contacts | `/contacts` | Every read here leaves out the contacts of a deleted address book, and a contact of one is not found by id, to read, change or delete; nothing is created in a deleted address book. `POST /contacts/list` pages through the contacts, with address-book filter, a `group` filter (see `/contacts/groups` below) and free-text search (a Nextcloud address-book group vCard is excluded, since PostIMAP has no concept of one), ordered by name (accents and case set aside) then id with a cursor naming the last row read, so a contact added or deleted between two pages shifts nothing; the first page (no `cursor`) also carries `total`, the number of contacts under the same filters (`null` under a `category:` group), and `sync_token`; `/contacts/changes?since=<sync_token>` answers what changed since that token, in every address book of the caller's whatever filters the page was read with: `changed` (contacts added, edited or moved between the caller's address books), `removed` (ids deleted or turned into a group card), and the next `sync_token` — a change near the token's moment may come again, applying it twice changes nothing; `410` means read the list again from the first page: the token is older than `dav.changes_max_age_days` (config), the caller's DAV accounts or live address books changed since it was minted (one added, deleted, or back after the server stopped listing it), or more changed than one answer carries; `400` for a token the server never minted; `/contacts/recent?limit=` (1–50, default 12) lists the contacts the caller's mail accounts last exchanged mail with, newest first, each with `last_exchanged_at`, never by one of the caller's own addresses; `POST /contacts/search` returns one row per email address for compose autocomplete, and with `recent` follows them with people the caller's mail accounts have exchanged mail with who are not among them (`source: "recent"`, `contact_id: null`, `last_exchanged_at`); `POST /contacts/resolve` (`{email}`) returns the one contact carrying that address, or null; structured create/update/delete parsed from the vCard body (refused with `400` `This address book is read-only` for an address book whose `read_only` is true), including phones, addresses, birthday, websites, categories and a photo; an entry's `type` (an address's `label`) is the custom label another app gave it, else its TYPE, and one that is not a standard vCard TYPE is stored as a custom label the other contacts apps show; a birthday without a year reads and is sent as `--MM-DD`, however the card stores it; `summary` is the name shown (vCard `FN`) and `name` the structured name (`given`, `family`, `additional`, `prefix`, `suffix`; `null` when the card has none, a name stored as one string reads with all of it in `family`); each address carries `text` (always filled: street, city, region, postal code, country joined) and its parts `street`, `postal_code`, `city`, `region`, `country`; on write, `name` and the parts are optional: an address sent with any part is written as its parts and its `text` ignored, one sent with `text` alone is written as one line; `summary` may be left out on create when `name`, `organization`, an email or a phone is given (the name shown is then the name's parts joined, else the company, else the first address, else the first phone number, which is what other contacts apps show for such a card; none of them is `422`), and `name` sent without `summary` on an edit sets the name shown from the parts too; an edit that clears the name (an empty `summary`, or an empty `name` without one) shows what a new contact with the remaining fields would, `422` when nothing is left; an edit rewrites only the vCard lines whose value changed — a field or list entry sent back as it reads, and every property the API does not model, stays byte for byte as other contact apps wrote it; `photo.version` changes whenever the picture does, and `GET /contacts/{id}/photo` sends it as its `ETag` and answers `If-None-Match` with `304` (`kind: "embedded"` is `GET /contacts/{id}/photo`, fetched only for a contact actually rendered on screen and cacheable afterward — never an inline `data:` URI; `kind: "url"` is a third party's address that must go through the remote-content allowlist before ever being fetched); `/contacts/groups` lists every group an address book's contacts are actually in — a shared `CATEGORIES` value and a `KIND:group` card's own members are both offered, as `category:<name>` and `group_card:<id>`, either of which `GET /contacts?group=` narrows the list to; `/contacts/photo-index` returns the whole address book's sender-avatar photos in one request (an embedded photo's entry with its `version`), scanned off the event loop with a bounded budget so a large address book slows that one request rather than the whole server; a scan that runs out of budget returns what it reached with `partial: true` rather than an empty index |
| Folders | `/accounts/{id}/folders`, `/folders/{id}` | Create and delete a folder, folder display prefs, custom ordering. `pipeline_enabled` on `PATCH .../prefs` switches a folder out of (`false`) or back into (`true`/`null`) classification and the semantic index; folder responses carry the effective answer, which is always `false` for Sent, Drafts, Trash, Junk, Archive and All Mail (`all`). `special_use_override` on the same route gives the folder a role (`inbox`, `sent`, `drafts`, `archive`, `junk`, `trash`, `all`, `flagged`; anything else is a `422`), `none` takes its role away even where the server flags one, and `null` hands it back to the server's flag; the role is taken from whichever other folder of the account had it, and INBOX can neither lose the inbox role nor have it given to another folder (`400`). Folder responses' `special_use` is the effective role, `null` for none — see [known limitations](../README.md#known-limitations-deliberately) for what folder management deliberately does not do. Deletion is irreversible and destroys every message in the folder on the server, so `DELETE /folders/{id}` requires a `confirm_message_count` query parameter matching the folder's current message count; a call without it (or with a stale count) is a `409` naming the actual count rather than a deletion. It also refuses (`409`) while the account has a write the mail server has not yet confirmed, or an unacknowledged write-failure notification — the folder's own message count is a mirror write, not a server confirmation, and a move still in flight can make it undercount what the server actually holds. The glacier's own synthetic folder id can never be deleted this way (`400`) and refuses `real_time`/`special_use_override`/`pipeline_enabled` on `PATCH .../prefs` (`409`) — turn it off in account settings instead |
| Messages | `/accounts/{id}/messages`, `/messages/{id}` | Cursor-paginated list (optionally threaded, each row carrying `mirrored_at`, `has_attachments` and `verdict_is_spam` -- the latest verdict, `null` if never classified; a threaded row's `conversation_count` is the whole conversation as the thread endpoint returns it, `thread_count` only its messages in this list; `to_names` names each of `to_addrs` as the mail did, in Sent and Drafts from the person's contacts where it did not, and is `null` where neither does), detail, thread, attachment streaming, `.eml` download, single and bulk actions. Detail and thread take `appearance=adaptive` for a body the client draws light or dark with one CSS variable, `--mv-flow`, on the element around it ([architecture](architecture.md#drawing-a-mail-in-light-and-dark)); each message's `body_appearance` says which form its `body_html` is in, `plain` when it could not be adapted or for a request without the parameter. The quote endpoint always returns the plain form. `move` naming the account's glacier folder id as `target_folder_id` moves a message into the glacier instead of a real folder; the same call on an already-glaciered message with a real folder id restores it. Either action, single or bulk by explicit id, still finds the message under the id a caller held before it was glaciered — its own id and that original id both resolve to the same row. Once a glacier row has itself been restored, acting on it under its own (now stale) id is refused naming the reason, rather than silently redirected onto the restored message under an id nothing asked for. `POST .../bulk-action` does the same over a selection, by explicit `ids`, by `scope` naming the glacier folder, or both — a selection mixing glaciered and live ids is applied to each through its own path, and `affected_count`/`errors`/`skipped_ids` cover both. Moving a byte-identical duplicate of an already-glaciered message removes the server's copy and counts it in `affected_count`, distinguished by `duplicate_count` (bulk) or a `message` naming it (single action) rather than folded silently into an ordinary move; a bulk move into the glacier or a bulk restore out of it above `glacier.max_manual_batch` is refused with `409` naming the cap and how many were asked for, before anything is queued. `mark_read`/`mark_unread`/`flag`/`unflag` on a glaciered selection write the glacier rows directly; `expunge` there is permanent (it is the only copy) and refused without `confirm: true`, ignored everywhere else. Detail, attachment streaming, `.eml` download, `GET /messages/{id}/location`, the thread view, listing (scoped to the glacier folder alone, to a unified view or account-wide) and both text and semantic search all resolve or reach a glaciered message the same as a live one's, unioning the two tables only when a request's own scope can reach a glacier at all (`is_glacier`/`origin_folder_name` on the detail response, `is_glacier` on a list/search row too). `before`/`has_more`/`next_cursor` continue older, as always; `after`/`has_more_newer`/`prev_cursor` continue newer, only meaningful once a page was ever centred away from the newest edge. `around` centres a *fresh* page on a given message instead — half newer, half older — rather than starting at the newest edge; in threaded mode the target is resolved to its thread's own representative row first (the latest message in that thread among those matching this list's own filters), since that is the row the list actually renders. 404 if the message doesn't exist, isn't in this account, or — threaded — its thread has no member matching the list's own filters: "not a member of this list" is a distinct answer from an ordinary empty page. `around` is mutually exclusive with `before`/`after` (400). `GET /{id}/quote` returns the message's raw body as safe-to-send HTML, for embedding as a reply or forward quote, or for reopening a saved draft; a cid: image is dropped, except with `keep_inline_images=true` (reopening a draft), which keeps every cid: image naming one of the message's own attachments -- the attachment whose `content_id` in the detail matches, for the client to attach again inline under that content id -- and turns an embedded `data:` image whose bytes are one of those attachments (how PostIMAP's parser stores a mirrored draft's inline images) back into its `cid:` reference. `GET /accounts/{id}/messages/selection` mints a "select all matching" snapshot (`snapshot_at`, `count`) for a folder/filter, from one statement so the two can't disagree; `POST .../bulk-action`'s `scope` then carries that `snapshot_at` back (required) so mail mirrored after the snapshot is excluded from the action, and `ids`/`scope` may be named together — the union of an explicit list and a predicate. A scope leaves out single messages by `exclude_ids` and whole conversations by `exclude_thread_ids` (a conversation row unticked in a threaded list). `confirm_message_count`, when given, must equal what the request actually resolves to or the whole request is a `409` naming the real count instead of acting — the same confirm-before-destroy shape folder deletion uses, for a caller (an "empty this folder" confirmation) that showed a count to a user before sending the request. `expand_threads` treats each explicit id as a conversation row — every message of its conversation in the same folder is acted on too (ignored for `expunge`) — and the response's `sources` then lists each message acted on with the folder it was in, for undoing a move. Both `POST /messages/{id}/action` and `POST .../bulk-action` accept an optional `idempotency_key` (a UUID the client generates once per user action): a repeat carrying it is answered with the first request's response and acts on nothing, a repeat arriving while the first is still being applied gets `503` with `Retry-After`, a key reused for a different request is a `409`, and a request that failed or answered `success: false` leaves the key unused. Keys are remembered for `mail_actions.submission_retention_hours` and belong to the user who sent them: another user's request carrying the same key is a separate action. A client that may send an action long after deciding on it guards it with where it saw each message: `expected_folder_id` on the single action (answered `applied: false`, writing nothing, when the message has moved), `expected_folder_ids` (id to folder) on a bulk action (those messages land in `skipped_ids`), and `expand_threads_through` (the `as_of` every list page now carries -- the newest, for rows from several pages) so a conversation does not sweep in replies that arrived after the list was read. A message already in the folder the action files it into counts as applied, not as moved elsewhere. The single action answers `404` for an expunged message. Responses say where the messages ended up -- `folder_id` on the single action, `target_folder_id` on a moving bulk action -- which is what an undo guards its move back with |
| Outbox | `/outbox` | Send, save or edit a draft (JSON or multipart with attachments); list outbox rows for send/draft status. `identity_id` picks which of the account's identities to send as, falling back to its default identity and then to `accounts.imap_user`. `body_html`, when set, is sanitised to a small mail-safe vocabulary before it reaches the row, and requires `body_text` alongside it -- nothing derives a plain-text alternative from HTML on a producer's behalf. `inline_attachment_content_ids`, aligned 1:1 with the uploaded attachment files, names which are inline images (a matching `cid:<value>` in `body_html`) rather than plain downloads. A send (never a draft) with `settings.outbox.undo_send_seconds` above zero comes back as a pending-send object instead of an outbox row -- distinguishable by the presence of `send_after` -- listed at `GET /outbox/pending` and cancellable at `POST /outbox/pending/{id}/cancel` until its window passes. A pending send lists its attachments without their content (`content_id` set for a pasted image the body references as `cid:`); `GET /outbox/pending/{id}/attachments/{attachment_id}` serves one's content, a cancelled send's included, until the send moves into the outbox. `GET /outbox/{id}` hands out one message that was given up, with its text and the list of its files (`GET /outbox/{id}/attachments/{attachment_id}`), so that it can be opened in a composer again: its `status` is `dead`, and `409` answers one that was sent or is still tried. `may_have_been_sent` is true where the connection was lost while the mail server took it; a client asks before it sends such a message again. Either way, the id returned at acceptance stays resolvable at `GET /outbox`: a still-staged send is listed there too, with `status: "pending"`, and turns into an ordinary sent/failed/dead row under the same id once its window passes. Some time after it was sent or given up its content is removed; it is then neither listed nor opened (`404`), and still answers a repeated request. A send naming no recipient in `to`, `cc` or `bcc` is refused with a 400 rather than accepted and failed a few seconds later; a draft may of course have none. An optional `idempotency_key` (a UUID the caller generates once per composed message and kind) makes a repeat safe: the same key again from the same user returns the row the first request created, with `repeated` saying whether that row holds the mail this request carries (`same`) or an earlier version of it (`different`: a recipient, the text or a file was changed since, and the change is nowhere on the server); a first request answers `null`. A repeat of a send that was taken back carries `cancelled_at`, and `409` once it is no longer held. The same key for a different kind is refused with `409`. Another user's request with that key is unrelated to it. A send naming, in `replaces_message_id`, a draft that another send is already carrying -- staged, or queued and not dead -- is refused with `409`, key or no key |
| Search | `/search`, `/embeddings/search` | Field-scoped text search ranked by field tier, cursor-paginated, and semantic search, respectively — both scopeable to a set of folders |
| Verdicts | `/verdicts`, `/verdicts/spam-review`, `/mails/{id}/verdict`, `/mails/{id}/feedback` | Spam verdict history, the user-correction feedback loop, and `/verdicts/spam-review` -- every message currently classified spam with no user ruling yet, cursor-paginated across every account and folder |
| Pipeline | `/pipeline`, `/admin/pipeline` | Read/replace the caller's own whole stage document, per-stage CRUD and reorder, stage-type schemas, revision history and restore, health, dry-run testing, and `POST /pipeline/assistant` (a rule proposed from one sentence), and for admins `GET /admin/pipeline/overview` (who has rules, since when, and failed runs) — see the quickstart above and [architecture.md](architecture.md#the-message-pipeline) |
| AI providers | `/me/ai-providers`, `/admin/ai-providers` | Which AI providers the caller's mail may go to -- see [AI providers](#ai-providers). For admins, the addresses in use with how many people have not answered, and `POST /admin/ai-providers/preview` the same for settings not saved yet |
| Secrets | `/secrets` | The caller's own named secrets, write-only: `GET` lists ids, names and timestamps, `PUT` with `{"name": ..., "value": ...}` creates or replaces, `DELETE /secrets/{id}` removes. No endpoint returns a value, and none is offered through MCP. A rule's webhook action references one as `{{secret:NAME}}` in a header value. |
| Webhooks | `/webhooks` | What the caller's rules have queued for webhooks: `POST /webhooks/deliveries` lists (`name`, `status`, `limit` in the body), `POST /webhooks/deliveries/{id}/retry` re-queues a failed one and `POST /webhooks/retry-failed` (`name`) every failed one of a webhook, and `POST /webhooks/backfill` (`name`) queues it for mail that predates its rule (see the quickstart). See [architecture.md](architecture.md#webhooks). |
| Pipeline runs | `/runs`, `/mails/{id}/runs` | Per-message pipeline execution history and trace — "why did this message get that treatment"; retry a failed run. `status` is `waiting` (for the message to be embedded), `pending`, `claimed`, `done`, `skipped` (with a code in `skip_reason`) or `failed` |
| Queues | `/queues` | Admin only. Every registered background queue's state (embedding, pipeline), live concurrency control |
| Embeddings | `/embeddings` | Coverage status and on-demand backfill (admin only), semantic search (see above) |
| Settings | `/settings` | Every runtime-configurable behaviour by category (each AI task — `ai`, `semantic`, `assistant`, and `orders`' `decide_*`/`write_*`/`read_*` keys — names its own provider and model), the write-only provider-key extension (accepted on any category), and `GET /settings/providers` for key presence and the task breakers — see [Config and settings never overlap](../README.md#configuration). `PUT /settings/{category}` takes the fields to change wrapped as `{"data": {...}}`, not the bare object — the "Set a provider key" example above shows the shape; a bare dict is a `422`, and a key the category does not have a `400`. Each key is either the instance's (admin) or the caller's own (user): an admin reads and writes every key, anyone else only the user keys (mail, calendar, `outbox.undo_send_seconds`, `orders.language`/`filter`/`auto_close_*`), and a write naming an admin key is a `403`. `GET /settings/schema` answers `{category: {key: {scope, type}}}` for everyone; `GET /settings/providers` and `POST /settings/import` are admin-only |
| Image exceptions | `/accounts/{id}/image-exceptions` | Per-sender/per-domain allowlist for remote image loading |
| Alerts | `/alerts` | The caller's durable, in-app alert list (`kind` is `mail` for new mail, `outbox_stalled` for a message stuck on its way out, `webhook_failed` for a webhook delivery that gave up, `provider_unavailable` for an AI provider that stayed suspended, `account_unowned` for a mail or DAV account nobody owns and `encryption_key_missing` for a server started without `ENCRYPTION_KEY`, which the assistant needs to add accounts — all three admins only — and `access_key_refused` when one of the caller's scoped access keys asked for something its scopes do not allow, at most once per key and day, and `assistant_waiting` while one of the caller's assistant chats waits for their answer, its `url` opening the chat, `calendar_refused` for an event or contact the person's server refused, and `calendar_waiting` while something entered waits for a server that does not answer) and its dismiss surface; every alert and every registered device is one user's, so a device id of someone else's is `403` and dismissing someone else's alert changes nothing, scoped to the caller's own folder preference the same way the SSE and push paths already are: `folder_ids` plus `folder_scoped=true` restricts it, omitted or `folder_scoped=false` leaves it unrestricted; `GET /alerts/unseen-count` reports the unseen total and `by_kind`, and `POST /alerts/dismiss-all` takes repeatable `kind` parameters to dismiss only those kinds; `GET /alerts/vapid-public-key` and `/alerts/subscriptions` are the Web Push half — the applicationServerKey a browser passes to `PushManager.subscribe()`, and registering (`read_sync: true` from an Android helper-app registration: the only Web Push device sent the silent `read-sync` message), updating (`alert_folder_ids`, `muted_channels`, `reminders_enabled`, `invitations_enabled`, `time_zone`) or removing that browser's own subscription (`400` for an endpoint that is, or resolves to, a loopback, private, link-local or other non-public address). `available: false` on the VAPID endpoint means no `ENCRYPTION_KEY` is configured server-side, the same condition that keeps a provider API key from being stored. The native half: `GET /alerts/native-push` says whether a native app can register here and through which relays (`reason` when not), `POST /alerts/subscriptions/native` registers or refreshes a device under its `installation_id` (the relay ticket and a base64 32-byte content key, both write-only; `400` for a relay not in `push.relay_urls`, `503` when native push is unavailable), and `POST /alerts/subscriptions/{id}/test` sends one device a test push (`410` if it turned out to be gone, `502` if refused). A subscription's `transport` is `webpush` (a browser) or `native` (a phone app, iPhone or Android). `GET /alerts/badge` is the notification badge — `?subscription_id=` for a registered device's own scope, or `folder_ids`/`folder_scoped` as on the list — and `POST /alerts/lookup` returns which of up to 200 alert ids still exist, dismissed or not. The calendar kinds `reminder` and `invitation` are pushed only to a device whose `reminders_enabled` or `invitations_enabled` is on — both off on every device until its app turns them on, and never written by a registration — and are never listed by `GET /alerts`, counted by `unseen-count` or the badge, or dismissed by a `dismiss-all` without `kind`, while `lookup` answers for them like any other. Every registration and the `PATCH` take an optional `time_zone` (an IANA name this server knows, else `422`; null or omitted leaves the stored one), and the zone a user's devices reported most recently as a change places their all-day reminder times on the events API and in their reminder alerts. A `reminder` alert is pushed at the reminder's time to the owner of the event's calendar; its push carries, beside the common keys, `object_id`, `recurrence_id`, `uid`, `reminder_id`, `fires_at`, `start`, `end`, `all_day`, `place` and `link` (a video-meeting link, else `null`), and `held_change: "change"` only when the organizer changed the event by a mail still waiting to be confirmed (absent otherwise; the time and place are then the ones still in the calendar), and its `title` and `body` are the event's title and its dated time and place, for a client that cannot open it, ending "· the organizer changed this, not applied yet" for such a change; a push's `resolved` lists alert ids and then the reminder ids of dismissed reminders, a `reminder` or `invitation` alert's ids only to a device whose switch for that kind is on. An `invitation` alert stands in for the `mail` alert of an invitation mail on a device whose `invitations_enabled` is on, which then gets it instead of the mail alert (every other device gets the mail alert): a new invitation (in a calendar or not), a change or a cancellation of an event the calendar holds, raised only while it waits on `GET /calendar/invitations` (not set aside, not from spam), never for a guest's reply; it carries the mail's `message_id`, `account_id`, `folder_id` and `url`, and beside them `invitation` (`new`, `change` or `cancellation`), `organizer` (a name, else an address), `summary`, `overlap` (the title of the first event it overlaps, absent when none), `object_id` and `recurrence_id` (absent when it reached no calendar), `start`, `end` and `all_day`; its `title` and `body` are dated words for a client that cannot open it (`Anna Weber invited you`, `Kickoff · Mon 21 Dec, 15:30 - 16:30 · overlaps Dentist`). It is dismissed once its mail is read or gone, once it no longer waits (answered, applied, set aside) and when a newer invitation alert about the same event replaces it. A Web Push message carries the alert's `kind` and the same keys. See [architecture.md](architecture.md#alerts-and-push-notifications) |
| Notifications | `/accounts/{id}/notifications`, `/notifications` | The durable, acknowledgeable record of a write that never reached the server, and of a mail that did not reach everybody. `headline` is what to call it where "failed" would be wrong: "Sent, but not to x@example.com", "May have been sent", "Sent, but not filed in Sent"; `error_class` is the kind of failure. A `dead` outbox row carries both as well — see [architecture.md](architecture.md#notifications). `GET /notifications` lists every account's at once, inactive accounts included, newest first |
| Unified view | `/unified`, `/accounts/{id}/emoji` | Views merging any set of folders across accounts. `/unified/views` creates, renames (the name is how the web client's address, after its `#`, and `POST /unified/mails` (`folder_name`) name a view, so it is unique -- 409 otherwise), sets or clears an emoji on, and deletes a view; deleting one touches no folder or message. `/unified/folders` lists every view in sidebar order with its member folders and counts (an active account's undeleted folders only), and `/unified/folder-order` reads and writes that order by name. Which views a folder belongs to is `unified_view_ids` on the folder itself, set as a complete list through `PATCH /folders/{id}/prefs` -- one folder may sit in several views. `/unified/mails` lists one view's messages and pages, threads and filters (`threaded`, `is_seen`, `before`/`after`/`around`) exactly as `/accounts/{id}/messages` does, a conversation spanning two member folders being one row |
| Assistant | `/assistant`, `/admin/assistant` | Chats with the assistant, their items, secrets and attachments, the caller's notes, and for admins each user's allowance -- see [The assistant](#the-assistant). A chat of another user is a `404` |
| Orders | `/orders` | The orders/tickets register — see [architecture.md](architecture.md#orders). Every route acts for the caller: an entry or file of another user is a `404`, and `POST /orders/catch-up` naming an account that is not the caller's is a `403`. `GET /orders` lists the caller's entries (`POST /orders/list`) newest activity (a mail or a file) first, cursor-paginated through `before` (the id of the last entry of the previous page; the next page continues in the same sort), hidden until an order has its first AI-written text; `state: "open"` narrows to ones still expecting something to happen, `favorites` to favorites in any state, `kind` (`ticket`, `order`, `other`) to one kind (default `all`), and `q` to orders where every word of it (any order, typo-tolerant) matches the merchant, subject, status or summary. `sort: "event"` orders by `timeline_date` instead — the ticket's `event_start`, else the UTC date of the entry's first activity, newest date first — for a timeline around today. Each entry carries `kind` (`ticket`: somewhere to be on a date; `order`: goods or a one-off service handed over; `other`: subscriptions, claims, service cases) with `kind_set_by` (`ai` or `user`), `event_start`/`event_end`, `timeline_date`, `first_activity_at`/`last_activity_at`, `mail_count`/`file_count`, `is_favorite`, `is_sealed`, `open_set_by` (`ai`, `user` or `auto`) and `expected_until` (a date or null). `PATCH /orders/{id}` (`{"is_favorite"?, "is_open"?, "is_sealed"?, "kind"?}`, an omitted field is left alone) sets the flags and answers the detail: `is_open` and `kind` record that a person decided it, which the model's rewrites then leave alone (`is_open` until a new mail arrives, as does the automatic close; `kind` for good), and a sealed order is never offered to the order agent and takes no further mail. `GET /orders/{id}` returns the full detail: title, markdown summary, `facts` (typed key facts in display order — order, booking, ticket, invoice and tracking numbers, dates, times, amounts, places, seats, persons, links and barcodes; a tracking number with a known `carrier` carries a `tracking_url` built by the server, a `code` fact a `code` with its format, printable payload and `image_url`), `documents` (every readable attachment of its mails and every file added to it, with the extraction `method`, `page_count`, `barcode_count` and a `download_url`; an inline image of a mail that held no text and no code is not listed) and its mails in time order, each resolved fresh to where it is now (`mailbox`/`glacier`/`gone`). `GET /orders/{id}/codes/{fact_id}.png?scale=8` draws a `code` fact as a PNG a scanner reads (the stored payload encoded again, 1 to 16 pixels per module). `POST /orders/files` (multipart: `file`, optional `order_id`) adds a file by hand — any type: a PDF, image, Wallet pass, calendar file, text, HTML or XML is read, anything else (a Word file, an archive, a HEIC photo) is stored and listed with extraction method `none`, the type judged by its content and name — at most `order_files.max_file_bytes` (`413`) and, with `order_id`, within the entry's file and size limits (`413`; `404` for an unknown entry). It answers `202` at once with `{file_id, order_id, status, last_error}`; the orders queue then reads the file and places it — into `order_id`, else the entry the model picks or a new one, and never refused as "not about an order" — so `status` goes from `pending` to `attached` (with `order_id`) or `failed` (with `last_error`), at `GET /orders/files/{file_id}`, and the entry announces `order.updated` once it is written. A file that failed in an entry it was added to is listed there as a document with method `failed`, and can be downloaded or deleted until it is pruned. The same bytes added again while the first copy is pending or placed answer with that copy. `GET /orders/{id}/files/{file_id}` downloads the bytes; `DELETE /orders/{id}/files/{file_id}` deletes the file with its document and codes (`204`), rewrites the entry, or deletes it when nothing else is left of it — mail attachments are never touched. `DELETE /orders/{id}` deletes the entry without touching any mail, and removes its files. `POST /orders/{id}/rewrite` re-runs the write call. `POST /orders/{id}/merge` (`{"into": "<order id>"}`) moves every mail, document, file and number into another entry and deletes this one — the repair for one purchase split into two. `POST /orders/{id}/mails/{mail_key}/detach` (`mail_key` is the mail's own row id, not its durable key; body `{"move_to": "<order id>" \| null}`) removes a mail, or moves it to another entry — that mail is never bundled automatically again either way — and answers `{"order": ...}`: the detail of the order the mail left, or `null` when removing the last mail deleted it. `POST /orders/catch-up` (`{"account_id", "days", "dry_run"}`) sweeps recent mail after switching the feature on for an account, or after widening the window; `dry_run` answers a count with nothing enqueued |
| Stats | `/stats` | Dashboard aggregates: spam metrics, accuracy trend, per-account sync summary |
| Events | `/events` | Server-Sent Events stream — see below |
| Health | `/health` | Readiness — PostIMAP contract version confirmed. The body names the server's `version` either way. Liveness is a separate, unauthenticated probe endpoint on its own port, not part of this API — see the chart README |

## Live updates

`GET /api/events` is a Server-Sent Events stream, not a resource endpoint — connect once and keep
it open rather than polling. [architecture.md](architecture.md#events-and-live-updates) covers
the mechanism (PostIMAP's notification channel, the keyed ring buffer, why folder counts
are deliberately not evented); the things a client integrating against it needs to know:

- A stream carries the caller's own events only: those of every mail and DAV account they own,
  those addressed to them (orders, alerts, their pipeline document), admin-only ones for an admin,
  and the few addressed to everyone (`resync`, `settings.changed`). Pass `?account_id=` to narrow
  the account events to one of the caller's accounts; the rest stay. A foreign account narrows to
  none.
- Reconnect with the last event id you saw, either via the standard `Last-Event-ID` header (what
  a browser's `EventSource` sends automatically on its own reconnect) or a `?last_event_id=`
  query parameter for a client that manages its own connection. A replay carries the caller's
  own events only. A gap too large to replay from the in-memory ring sends a `resync` event
  instead of the missed ones — treat it as "invalidate
  everything you cached from this stream," not as one more event to interpret.
- An idle stream carries a `ping` event every 15 seconds. It has no id and is not in the event
  list below: it only proves the connection is alive, which a client that hides SSE comment lines
  (a browser's `EventSource` does) cannot learn from a plain keep-alive. Treat a stream that has
  pinged and then goes silent for a few intervals as dead and reconnect with the last event id.
- Every stream opens with a 2 KiB SSE comment, before any event. Apple's `URLSession` delivers
  neither the response nor its body until it holds 512 bytes, so without it a reconnect with
  nothing to replay would not reach an iOS client until enough pings had accumulated.

Every event name the stream can carry is listed in
[`api-contract/sse-events.json`](api-contract/sse-events.json).

## Building a client against this API

A client mirroring the API by hand can check itself against the committed snapshot in
[`api-contract/`](api-contract/) — the same OpenAPI document `/api/openapi.json` serves (with its
version written as `0.0.0`), the SSE event names, and the JSON Schema of the assistant events'
payloads (`sse-payloads.json`). It changes only through a reviewed commit, so pinning a client to a
commit sha of it gives a fixed contract to test against. The payloads of the other events are not
in it; they are described here and in [architecture.md](architecture.md).

The MCP server at `/mcp` (FastMCP, streamable-http transport) wraps a curated subset of this
same functionality — search, read, organise, send, reply, spam feedback, semantic search, and
reading, creating, editing and deleting calendar events and contacts — as typed tools for an MCP
client, and is very often the better fit for an agent than calling REST directly. Each event tool
takes a raw `RRULE` value where recurrence applies, the same full RFC 5545 vocabulary the REST API
accepts, not a fixed preset. Reach for the REST API when the MCP surface does not cover what's
needed (folder or pipeline management, queue control, settings, or creating/deleting a calendar
or address book itself) or when building the browser UI.

Two things a tool says beside its own answer. While the person is locked every tool fails with
`{"detail": "locked", "locked_since": ..., "message": ...}`; a client whose key cannot unlock still
connects and sees its tools. The message of a changing tool that was cut short by the lock says
that the outcome is not known: look before calling it again. And while mail, calendars or contacts
are being caught up with after such a stretch, an answer carries `catching_up_since`, in the
structured content and as a text block of its own: what is stored is complete only up to then, so
something missing may still arrive.

The `reply_mail` tool derives recipients, subject, threading headers and the quoted original from
the message it is replying to or forwarding, the same rules the web UI's own Reply/Reply All/
Forward buttons apply — an agent otherwise has no browser to derive them the way the UI does.
It defaults to saving a draft rather than sending, which is the recommended flow: compose the
reply, then let a person review and press Send themselves in the web UI's Drafts, where it
reopens as an ordinary threaded reply with the quote intact. Attachments travel as base64, since
the MCP server is reached over HTTP with no access to the caller's filesystem.

One behaviour differs deliberately between the two surfaces: the undo-send window applies to
`POST /outbox` only. The MCP `send_mail` and `reply_mail` (with `send=True`) tools, and the
calendar's own invitation and RSVP messages, insert an outbox row directly and go at once — the
window exists so a person can take a send back in the seconds after pressing Send, and nothing is
watching one on an agent's behalf. Since a call that timed out may still have sent, both tools take
the same optional `idempotency_key` `POST /outbox` does: the same key again returns the first
call's row, with `repeated` as there, instead of sending a second time. A send with no recipient at all is refused where it
is offered on both surfaces, rather than accepted and failed afterwards.

Anything reading mail through this server puts sender-controlled text — subject, body, an
attachment's content — into whatever is reading it, on the same connection that can also send,
move and delete. Nothing in the code can stop a message from containing text aimed at that
reader rather than at a person; the mitigation is on the client side, in how permissive a config
is granted. Do not auto-approve the writing tools (send, move, delete, create/edit/delete
calendar and contact objects) for an agent that also reads mail from senders it has not vetted.
