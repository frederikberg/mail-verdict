# Development

## One-time setup

```bash
python3 -m venv .venv
. .venv/bin/activate
pip install -e '.[dev]'
```

The orders OCR tests also need Tesseract with the languages named in `extraction.ocr_languages`
(`config/config.yaml`); on Debian or Ubuntu that is
`apt install tesseract-ocr tesseract-ocr-deu tesseract-ocr-eng tesseract-ocr-nld`. Those tests fail
rather than skip when it is missing.

That is enough to run the test suite. The tests start their own containers, so nothing needs to
be running first.

For frontend work, or to run the `ui` test layer, you also need the UI dependencies and a build:

```bash
cd ui && npm install && npm run build
```

The `ui` layer additionally needs Playwright's own browser, once:

```bash
playwright install chromium
```

## Running the tests

```bash
pytest tests/unit         # fast, no containers
pytest tests/pg           # against a real PostgreSQL and PostIMAP
pytest tests/e2e          # full flows, including a real mail server
pytest tests/ui/test_mail_actions_ui.py   # the same, driven through a real browser
```

One layer per invocation, and one module at a time within the browser layer -- see
"Before pushing" for why a single invocation over several of them is a different and
unsupported thing.

Anything beyond the unit layer needs a container runtime. Docker works; so does rootless Podman,
which needs its socket enabled once:

```bash
systemctl --user enable --now podman.socket
```

The suite finds the socket itself. If it cannot, it fails with that exact command rather than
skipping — a test that quietly skips itself is indistinguishable from one that passes, and this
project does not have any.

Containers are started once per session, not per test, because starting them is slow enough to
dominate the run otherwise.

Rootless Podman has no Ryuk-compatible reaper, so a run that gets killed rather than exiting
cleanly (a timeout, a stopped agent, this machine under load) leaves its containers running with
nothing else watching for them. Every container this project's own tooling starts is labelled
with the PID and a liveness fingerprint of the process that started it, and every test session
and `scripts/devstack.py` run sweeps and removes anything so labelled whose owning process is
confirmed dead before starting anything of its own -- never by age, since a genuine orphan and a
`scripts/devstack.py` instance someone is still using accumulate age identically.
`scripts/prune_orphaned_containers.py` runs the same sweep standalone, for whenever containers are
suspected to have accumulated and nothing is about to start a session anyway.

The same leak applies to the Docker network each session's containers share -- nothing sweeps that
the way containers are swept, so hundreds can accumulate across enough killed runs. The symptom is
not a startup failure: every container comes up and every readiness check passes, but two
containers on a *freshly created* network can no longer reach each other -- a subnet-pool
exhaustion that manifests as one specific container-to-container connection failing (in this
project, most visibly PostIMAP reaching Radicale) while the host's own connections to every
container keep working. `podman network ls | wc -l` in the hundreds, with `podman ps -a` showing
nothing currently running, is the tell; `podman network prune -f` only removes networks with no
attached container, so it is safe to run even with other sessions' work nearby, as long as nothing
of theirs is actively running at that moment.

### The layers

| Marker | What it covers | What it needs |
|---|---|---|
| `unit` | Pure logic: rules, config loading, sanitizers, prompt rendering, cursors | Nothing |
| `pg` | Migrations alongside PostIMAP's schema, the contract version gate, the notification listener, and every write the contract permits | PostgreSQL holding PostIMAP's schema; a keeper or PostIMAP itself where a test asks for one |
| `e2e` | Whole flows across the running services: accounts, mail actions, sending, spam, rules, search, calendars and contacts, restarts and unlocking | The server as processes of its own, PostIMAP, three copies of the keeper, PostgreSQL, Dovecot, Mailpit and Radicale |
| `ui` | What the browser does with state: row/reading-pane/keyboard/bulk/drag controls, compose, drafts, SSE-driven refresh, mobile layout | The above plus a built `ui/` and Playwright's Chromium |
| `install` | The compose file and the Helm charts as somebody installs them: a fresh start, a person set up, a mail read, releases of the app and of the keeper that lock nobody, a backup restored into another fresh install and opened by a phone | Docker with Compose; for the charts `kind`, `kubectl` and `helm`, and the internet for the database operator |
| `upgrade` | The upgrade from version 10 end to end: its released images are used, stopped in the middle of things and carried over, and this version goes on from there ([upgrading.md](upgrading.md)) | Docker; pulls the images of `tests/upgrade/images.py` |
| `llm` | Classification against the real model on each provider, and the orders decide and write calls on Claude and on Infomaniak | `ANTHROPIC_API_KEY`, `OPENAI_API_KEY` and `CUSTOM_AI_API_KEY`. Excluded from CI (`pytest tests/unit/ -m "not llm"`); run it deliberately |

The `e2e` layer owns state reconciliation -- does an action reach PostIMAP, does a count change,
does the Sent copy come back. The `ui` layer owns what's rendered and what a control actually
sends; a `ui` test that only re-asserts a database row is duplicating `e2e` and should assert the
request body or the DOM instead. `pytest tests/ui/`
fails immediately, naming the build command, if `ui/build` doesn't exist or is older than
`ui/src` -- there is no silent skip for a missing frontend build.

The `llm` layer asserts its keys are present and fails loudly without them.

The `install` layer (`tests/install/`) runs the production images, the example files and the commands
of [operating.md](operating.md): change one, and run its module. Each takes ten to twenty minutes;
`MAIL_VERDICT_TEST_SERVER_IMAGE` names a server image that is built already. The cluster is made for
the run and has a kubeconfig of its own. Only this layer notices a chart whose pod differs from the
shape it publishes, which would leave everybody locked.

The `upgrade` layer (`tests/upgrade/`) is one file whose tests are the steps of one upgrade, in
order: run the whole file, about ten minutes, with `-x`. It runs in CI whenever the server, the keeper,
the schema or the tool changes. A new column, constraint or reshaped value in this version's schema
needs its line in `upgrade/from_v10/plan.py` and, where the two versions store it differently, in
`check.py`.

### The services together

`tests/setup/stack.py` starts everything a deployment has: the server (`python -m mail_verdict`
with the processes it starts), PostIMAP, three copies of the keeper, the database and the mail and
calendar servers. The e2e and the `ui` layer each share one such stack for the whole session, and
`scripts/devstack.py` runs on the same one.

```python
def test_something(stack: Stack) -> None:
    ada = stack.person("ada")                  # signed in, with a set-up phone, unlocked
    account = ada.add_mailbox("ada@test.local")  # mirrored when this returns
    stack.deliver(build_eml(...), "ada@test.local")
    ada.client.get(f"/api/accounts/{account['id']}/messages")
```

- `app_client` sends requests as the instance owner, who is set up and unlocked.
- Every request needs a device beside its sign-in. The stack's clients add what belongs to the
  person whose token is in the header, so `headers=bearer(token)` is enough once
  `stack.person(...)` was asked for them; an access key gets its agent key from
  `person.agent_key(subject)`. Somebody never asked for is answered 403 `device_required`.
- Content in the database is sealed. A test that reads or writes it does so inside
  `with ada.unsealed():`, or takes the `owner_keys` fixture for the owner's.
- `stack.restart_everything()` is an update, after which nobody has to unlock again;
  `stack.lock_everybody()` is a power cut, after which every request answers 423 until
  `ada.unlock()`.
- The server is a process of its own, so nothing in it can be patched. Live updates are read with
  `tests/helpers/live_events.py`; a model provider is an HTTP endpoint of the test's own.
- A failed test prints what each service reports: every kind of warning or error with its count,
  the latest last, and where the server's full log is. `stack.report()` is the same text.

The images of PostIMAP and the keeper are built when they are missing and named after the source
they came from (`postimap:src-<commit>`, `mail-verdict-keeper:src-<digest>`), so only a changed
source costs a build. `docker images '*:src-*'` lists what has accumulated. The keeper comes from
`keeper/` of the checkout. PostIMAP is the published image `tests/setup/images.py` names; a version
asked for by `MAIL_VERDICT_TEST_POSTIMAP_REF` is built from a clone called `postimap` beside this
repository, else from GitHub.

| Variable | What it changes |
|---|---|
| `MAIL_VERDICT_TEST_POSTIMAP_REF` | Another PostIMAP branch, tag or commit |
| `MAIL_VERDICT_TEST_POSTIMAP_IMAGE` | A finished PostIMAP image; nothing is built |
| `MAIL_VERDICT_SERVER_TLS` | `true` in an install; the tests and the development stack set it to `false`, so that `http://` reaches the server |
| `MAIL_VERDICT_TEST_SERVER_IMAGE` | Runs a built image of the server in place of the checkout, which is how CI tries the one it built: `MAIL_VERDICT_TEST_SERVER_IMAGE=mail-verdict:x pytest tests/e2e/test_a_day.py` |

### The copies of PostIMAP's contract

This repository keeps three files of PostIMAP's: the list of sealed columns
(`src/mail_verdict/postimap/classification.json`), the values both services must reproduce
(`tests/fixtures/seal_vectors.json`) and the schema its migration installs
(`tests/setup/postimap_schema.sql`). They come from the PostIMAP version the tests run:

```bash
python scripts/update_postimap_contract.py           # rewrite them
python scripts/update_postimap_contract.py --check   # a diff and exit 1 if one is stale
```

`tests/pg/test_postimap_contract_pg.py` is the same check in CI.

### The leak gate

Whoever runs the server must not come across anybody's mail, so nothing a person would recognise
may be readable outside the server's memory. `tests/pg/test_leak_gate_pg.py` checks it: it puts
marks -- random words that stand for content -- into every sealed column, every route and every
MCP tool, runs the shipped server against a real keeper with a phone, a browser and an agent, whose
secrets, sessions, Mail Key and agent key are looked for as well, and then searches the database value by
value, every statement the server sent, Postgres' files and write-ahead log, all logs, and every
file the server wrote, deleted ones included. New columns, routes and tools are covered by being
there; [`tests/leaks/`](../tests/leaks/__init__.py) has the parts.

A red gate names the place and what was found there. What to do:

- `column t.c`, `database file ... (t)` -- the column holds content in plain: give it a `Sealed`
  type, or a `BlindIndex` where it is only compared
- `sent to the database: SELECT ...` -- content reached Postgres as a parameter: compare through
  the blind index, or look in the person's search file
- `log line <logger> at <file>:<line>` -- a value went into the log under a name in `CODE_NAMES`
  (`src/mail_verdict/core/logging.py`) that is content after all: log an id instead
- `file opened by <file>:<line>` -- keep it in memory, or encrypt it
- *readable columns that take any text* -- a new readable column: seal it, or give it a check
  constraint that takes codes only. `tests/leaks/allowed.py` is for the rest, a reviewed decision
- *never ran, for want of a sample* -- a new route or tool refuses the made-up input: add what it
  needs to `tests/leaks/samples.py`
- *these failed; plant what they can read* -- a route met a row the server would never write: give
  the column its shape in `tests/leaks/rows.py`. Where a real mail or calendar can carry the value,
  the server is at fault
- a check constraint refuses the planted row -- give the column a value in `VALUES`
  (`tests/leaks/rows.py`)

Where a mark is not content (a filter word, an administrator's text), the field goes into
`NOT_CONTENT` in `samples.py`.

What the gate does not see: a file a C library writes and deletes by itself, content that leaves
for a provider or a push service, and a path no call reaches with the made-up input. A test of a
feature with a flow of its own checks that part itself, with `places.in_columns` and a mark.

**Log lines.** Text is written only when it is a literal in the code; ids, numbers and exceptions
pass as arguments; any other string needs a name: `logger.warning("Refused", extra={"provider":
name})`. Everything else reads `[withheld]`. Pass an exception itself, never `str(exc)`: it
becomes its class, SQLSTATE, constraint or HTTP status, and frames.

### Who a test acts as

The application validates a token on every API request, so every test session runs its own token
issuer: `tests/setup/auth.py` generates a key, serves its key set on a loopback port, and points
the application's `auth:` config at it through the environment, with `OWNER_SUBJECT` as the
instance owner. Mint a token for any subject with the `auth_issuer` fixture
(`auth_issuer.mint("someone")`); a new subject becomes an ordinary user on its first request.

- `e2e`: `app_client` sends the owner's token by default; pass `headers=bearer(token)` to act as
  someone else.
- `ui`: the app is served so that a request without a token acts as the owner, on a phone that is
  set up -- the browser cannot add a header to every request it makes, its event stream included.
  A page that is to go through set-up or be let in belongs to a context that brings its own token
  (`tests/ui/test_unlock_ui.py`). `seed(stack, *rows)` in `tests/ui/helpers.py` writes rows sealed
  with the owner's keys.
- `pg` tests mount bare routers with no gate in front: `act_as(app, owner_scope(...))` from
  `tests/helpers/auth.py` answers every `Depends(current_scope)`, and `as_principal(...)` covers
  code that resolves its own scope (MCP tools called through an in-memory client).
- MCP tools called over HTTP, with a token per call: `tests/helpers/mcp_http.py`.

`tests/e2e/test_multiuser_isolation.py` checks every route and MCP tool as one user against
another's data; [architecture.md](architecture.md#access) describes the model, and
`tests/e2e/isolation/__init__.py` how to classify a new route.

The orders prompts are measured separately, by hand: `scripts/eval_orders.py` runs known-answer cases
against real models and `tests/eval/orders/README.md` explains the harness and how to change a prompt
with it. CI scores the recorded answers offline (`tests/unit/test_eval_scorer.py`).

## Running the application

```bash
cp .dev.env.example .dev.env      # fill in the secrets
podman compose --env-file .dev.env -f compose.dev.yaml up -d
```

This brings up MailVerdict with hot reload, PostIMAP, PostgreSQL, and a throwaway mail world:
Dovecot as the mail server and Mailpit as an SMTP sink that shows you what was actually sent. The
interface is on <http://localhost:18080>.

The application validates an OpenID Connect token on every API request and has no way to switch
that off, so this stack needs an issuer: set `MAIL_VERDICT_AUTH_ISSUER`, `..._JWKS_URL`,
`..._AUDIENCES` and `..._OWNER_SUBJECTS` in `.dev.env`, and reach the API with a token from that
issuer. `scripts/devstack.py` (below) needs none of that -- it runs its own issuer -- and is the
quicker way to a working stack.

The production compose file (`compose.yaml`, port 8080) runs the same application without the fake
mail world, against real accounts. The two can run at once.

### Getting mail to work against

The development mail server creates a mailbox for any username on first login, so there are no
accounts to provision — mail just needs delivering:

```bash
python scripts/seed_dev.py
```

That delivers the test corpus — spam, legitimate mail, phishing, an attachment, and a handful of
awkward edge cases — over LMTP, so it arrives as genuinely inbound mail rather than being written
straight into the database. Each message is stamped with the current date and a fresh Message-ID
on the way out, which is what makes the pipeline treat it as mail that just landed and classify
it; `--keep-dates` delivers the fixtures verbatim instead. Then add the account through the
interface. PostIMAP picks up a new account without a restart.

Mailpit's own interface shows everything the application sends, so you can check a send worked
without needing a real mailbox anywhere.

### Calendars and contacts

The dev stack runs Radicale as a throwaway CalDAV/CardDAV server, the same role Dovecot plays for
mail — no provisioning step: any Basic auth is accepted and the principal is auto-created on first
request. `python scripts/seed_dev.py` seeds two calendars and an address book on it directly, the
same "talk to the throwaway server before any account exists" approach it already uses for mail over
LMTP, and prints what to do next. The events are dated from the moment of seeding: one a few minutes
later with a reminder, an all-day event, a weekly series and an invitation not answered yet; one
invitation mail goes out with the corpus. Running it again moves them to the new "now";
`--skip-mail` leaves the corpus out, `--skip-invitation` the invitation mail. Then add a DAV account through the interface (or `POST
/api/dav-accounts` directly) with `url` set to `http://radicale:5232/` — the container's own network
alias, since PostIMAP (not this host) is what connects to it — and the username the script seeded
under. PostIMAP mirrors it the same way it mirrors mail, and needs `service_version >= 1.6.0` to do
so, which is what `compose.dev.yaml` and `tests/setup/images.py` both pin.

Pointing a DAV account at a real server instead (Nextcloud, or anything else) still works exactly
as before — Radicale is additive, not a requirement.

### Running more than one stack at once

`compose.dev.yaml` has one fixed name, six fixed host ports, and one fixed pgdata directory, so
only one instance of it can exist on a machine — and two checkouts on different Alembic revisions
can never share its one database, since the application runs `alembic upgrade head` at startup and
refuses to start against two heads. Working in more than one checkout at a time (a second worktree,
a branch under review) needs a second, independent stack rather than a second copy of the compose
file:

```bash
python scripts/devstack.py
python scripts/devstack.py --to bob@test.local
python scripts/devstack.py --as second
python scripts/devstack.py --set-up
```

This starts Postgres, Dovecot, Mailpit, Radicale, PostIMAP and the keeper on a private network with
random host ports, and that checkout's server as processes of its own — the stack of the `e2e` test
layer. It migrates the database, delivers the test corpus, creates and waits for the account and the DAV account,
links the Personal calendar to the mailbox's identity so its invitations can be answered, and
prints where to reach the application and Mailpit, the ports `scripts/seed_dev.py` seeds it again
through, and its containers' ids. Ctrl-C, or a plain `kill` of the process, stops the application
and removes every container it started; nothing it creates is shared with another instance,
including one started from the same checkout a second time. It warns rather than failing if
`ui/build` doesn't exist, since the API alone is often enough — build the frontend first if you
need pages to render.

Nobody is set up at first: the first browser to open the stack, or the first phone app to sign in,
goes through the real first set-up, and the accounts are added right after it. With `--set-up` the
script does that itself with a phone of its own, and a request without a token is let in as that
phone, which is what `curl` needs.

Type `restart` to restart the server, PostIMAP and the keeper as an update does: nobody has to
unlock again. `lock` is a power cut, after which a device has to unlock (`unlock` does it for
`--set-up`), `report` prints what each
service says about itself.

It runs its own token issuer, and serves the application so that a request without a token -- the
browser's, or a plain `curl` -- acts as one user: the instance owner (admin) by default, or an
ordinary second user with `--as second`. The seeded accounts belong to that user. Both users'
tokens are printed at startup; a request carrying one as `Authorization: Bearer ...` acts as that
user instead, which is how to look at the same stack as the other one. It names no push relay
unless `MAIL_VERDICT_PUSH_RELAY_URLS` is set, so nothing it sends reaches a production relay.

### Signing a phone app in to a stack

```bash
python scripts/devstack.py --port 18310 --issuer-port 18311
adb reverse tcp:18310 tcp:18310
adb reverse tcp:18311 tcp:18311
```

The issuer also runs the sign-in a phone app does: `GET /api/auth/config` names it and the native
client id, its discovery document names an authorize, a token and a revocation endpoint, and the
authorize page (in the app's browser tab) offers the owner and the second user as links back to
`mailverdict://auth/callback`. The token endpoint checks the PKCE verifier, issues an hour's access
token and a refresh token rotated on every use; the access token carries the native client in
`azp` and a per-sign-in `jti`, so the phone shows in the user's signed-in devices and can be revoked
there. A debug build accepts plain HTTP to `127.0.0.1` only, which is why both ports go through
`adb reverse` and the app is given `http://127.0.0.1:18310`. Signing in as the second user shows a
person with no calendar server.

`--without-features` makes `GET /api/me` list no `features`, which is what an app sees from a
server older than its calendar and contacts areas; the routes themselves stay.

### A corpus the size of a real account

```bash
python scripts/devstack.py --large
```

The default corpus is seventeen messages, a handful of events and five contacts — enough to see a screen
render, not enough to see it behave. `--large` additionally seeds what a personal account actually
holds: over a thousand threaded messages across several folders, thirty calendar collections of
which most are to-do-only (what a Nextcloud task list is), a few thousand calendar objects
including series that started years ago, and a few thousand contacts across several address books,
a fifth of them carrying an embedded photo and grouped both ways an address book groups people.
Seeding and the first sync take several minutes.

`scripts/seed_large.py` does the seeding and runs against any stack on its own, given the host
ports to reach; `--scale` shrinks every count proportionally.

## Frontend

```bash
cd ui && npm run build
podman compose --env-file .dev.env -f compose.dev.yaml restart app
```

The static export is served by the backend, which mounts `ui/build` into the container. **The
restart is not optional**: the build replaces that directory rather than writing into it, so the
running container's mount is left pointing at the old one and every page 404s until the container
picks the new directory up.

For faster iteration `npm run dev` runs the Next.js dev server directly against the backend's API,
with no rebuild and no restart.

The export is prerendered to static HTML at build time, so anything a component derives from the
clock or from the browser's timezone is baked from the build machine's own. Rendering such a value
during the prerender means the first client render disagrees with the shipped HTML, React reports
a hydration mismatch and rebuilds the tree -- which costs the handlers attached during hydration.
Wrap a view that needs the clock in `ClientOnly` (`ui/src/components/client-only.tsx`), as the
calendar does.

## Before pushing

The default, for an ordinary change — seconds to a couple of minutes:

```bash
ruff check .
mypy src/ upgrade/
python scripts/export_api_contract.py --check
pytest tests/unit -m "not llm"
cd ui && npx tsc --noEmit && npm run build     # only if the frontend changed
```

Then push, and let CI run the rest: it covers lint, the unit, pg and e2e layers, the UI type
check, its unit tests and the production build, the image and chart builds, and, when what they
prove was touched, a fresh install and the upgrade from version 10, as parallel jobs. Checks run on pull requests only; `main` accepts rebase merges of a branch
whose `CI ok` check passed against the current `main`, and a release is cut from a tag, so a red run
is caught with nothing shipped.

Add the layer that covers what the change actually touched — `pytest tests/pg` for a query or a
migration, `pytest tests/e2e` for a route, the one or two `tests/ui` modules covering a screen you
changed. Each browser module starts the whole stack before its first assertion, so the whole
directory is half an hour and is worth it only when the change reaches across the interface.

The full sweep below is for a change whose blast radius is genuinely wide — a contract every area
reads, a dependency upgrade, anything touching deletion or the mail server:

```bash
pytest tests/pg && pytest tests/e2e
for f in tests/ui/test_*.py; do pytest "$f" || break; done
```

Two things are never worth skipping, because they are cheap and they gate a release: do not tag
before CI is green, and run the tests covering anything irreversible — deletion, expunge, a write
to the mail server — watching them fail first.

One layer per invocation, which is also how CI runs them. A single invocation over the
whole tree is not the same thing and is not supported: the layers share one set of
containers for the run, so every account a test leaves behind — including the
deliberately unreachable ones the error-handling tests create — keeps retrying inside one
mail service for the rest of it, and the accumulated reconnect traffic starves the
calendar and contact syncs of later tests. The failures that produces look like defects in
whichever tests happen to run last.

The browser layer needs it one module at a time for the same reason: its own modules share a set
of containers across the directory, and running all of them together fails the ones that run
last.

CI runs these as parallel jobs, so a local failure is a CI failure. Check exit codes rather than
reading the last few lines of output — linters print their error count above the final lines, and
reading the tail is how a red run gets mistaken for a green one.

## The API contract snapshot

`docs/api-contract/` holds the `/api` OpenAPI document, the list of SSE event names and the JSON
Schema of the event payloads that are declared models (`EVENT_PAYLOADS` in
`api/assistant_schemas.py`), generated from the code. Any change to a schema, a route, an event
name or such a payload changes it:

```bash
python scripts/export_api_contract.py           # regenerate, then commit the result
python scripts/export_api_contract.py --check   # what CI runs: a diff and exit 1 if stale
```

The package version is written as `0.0.0`, so a release bump alone leaves it unchanged. A
FastAPI or Pydantic upgrade can change how the document is rendered with no code change here;
regenerate and read the diff before committing it. Changing the snapshot is also the trigger for
[IOS_PARITY.md](IOS_PARITY.md) and [ANDROID_PARITY.md](ANDROID_PARITY.md): a user-facing change
reaches the web, the iPhone app and the Android app together.

A new SSE event name goes into `SSE_EVENT_TYPES` (`api/events.py`) first; `EventRing.add` refuses
anything else.

## A note on what you can and cannot write

MailVerdict shares its database with PostIMAP, and PostIMAP enforces what a consumer may write
using PostgreSQL grants. Writing outside that set fails with a permission error rather than
silently doing the wrong thing.

Every permitted write lives in `src/mail_verdict/postimap/actions.py` and nowhere else. If you
find yourself writing SQL against PostIMAP's tables somewhere else, that is the bug — the
statements its triggers depend on need exactly one definition.

The authoritative list of what is readable and writable is PostIMAP's
[consumer contract](https://github.com/frederikberg/postimap/blob/main/docs/consumer-contract.md).

## Releasing

Version lives in `pyproject.toml` and nowhere else. The chart repeats it because Helm requires it,
and a guard fails the release if they disagree:

```bash
python scripts/check_release_versions.py v1.2.3
```

The order matters and is not optional:

- Bump the version and move the changelog's unreleased section under it
- Open a pull request with the bump and rebase-merge it once CI is green
- Fast-forward the local `main`, then tag the merged commit and push the tag

The tag is what publishes the image, the chart and the release. Tagging before the merge means
publishing something that was never green.

The keeper in `keeper/` has its own version, tests and image and is released by its own tag,
`keeper-v<version>`; an app release never touches it. `keeper/README.md` has its commands. The chart
(`keeper.image.tag`) and `compose.yaml` name the version they run, and the guard compares both with
`keeper/pyproject.toml`: release a changed keeper first, then the app that names it. Likewise
`compose.yaml` names the PostIMAP version whose contract this release speaks.

Every request needs a device session beside its sign-in ([unlock.md](unlock.md)). A test of the
shipped server lets a `Phone`, `Browser` or `Agent` of `tests/helpers/devices.py` set itself up
through the API, or takes `device_session()` of `tests/helpers/enrolment.py` for a person it
enrolled directly; a test that builds the application in its own process for something else
calls `from_a_set_up_device()` (`tests/helpers/auth.py`). `tests/pg/test_unlock_pg.py` and
`tests/pg/test_unlock_people_pg.py` each start a server and restart the keeper several times:
run them one at a time.

A release that carries a migration cannot be undone by deploying the previous image. The image
runs `alembic upgrade head` when it starts, the database already holds a revision that image does
not contain, and alembic stops with `Can't locate revision`, so the pod never becomes ready. To go
back, run `alembic downgrade <previous revision>` from the newer image first (a downgrade that
rewrites a column takes about as long as the upgrade did), then deploy the previous image.
