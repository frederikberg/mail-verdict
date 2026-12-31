<p align="center">
  <img src="docs/images/header.jpg" alt="Envelopes flying into a letter tray under a green check mark, a crumpled envelope dropping into a bin beside it" width="100%">
</p>

<table>
<tr>
<td width="100">
<img src="ui/public/icon.svg" alt="MailVerdict" width="84">
</td>
<td>
<h1>MailVerdict</h1>
A self-hosted mail client with an AI layer.
</td>
</tr>
</table>

[![CI](https://github.com/frederikberg/mail-verdict/actions/workflows/ci.yaml/badge.svg)](https://github.com/frederikberg/mail-verdict/actions/workflows/ci.yaml)
[![Release](https://img.shields.io/github/v/release/frederikberg/mail-verdict)](https://github.com/frederikberg/mail-verdict/releases)
[![License: MIT](https://img.shields.io/badge/License-MIT-yellow.svg)](https://opensource.org/licenses/MIT)

Mail, calendars and contacts from any IMAP, CalDAV and CardDAV server, in one web app you run
yourself. A language model decides what is spam and explains why, bundles the mail about each
order or booking into one entry, and writes rules from a sentence. Plain rules handle the rest.

<p align="center">
  <img src="docs/images/mail.png" alt="The mail view: folders on the left, the inbox in the middle, an open conversation on the right" width="100%">
</p>

## Why

A mail client is mostly the same everywhere. MailVerdict adds what the usual ones don't:

- **Spam verdicts with reasons.** Every new message gets a verdict from a language model, with the
  reasoning shown next to it. A review screen collects every open verdict across all accounts,
  and a wrong one is corrected right from the message.
- **Orders and tickets.** Confirmation, invoice, shipping notice, delivery, return: the mail about
  one purchase or booking becomes one entry with a status and a summary. Attached PDFs, Wallet
  passes and QR codes are read, so a train ticket's code opens full screen, ready to scan.
- **An assistant in the app.** A chat that searches, reads, files, drafts and sends mail, and
  edits calendars, contacts, tickets and rules -- the person's own, nothing else. Every change it
  makes is listed from the call itself; sending, inviting, deleting and rule changes always wait
  for a yes. It also sets up a new account: the address and the password, then it finds the
  servers and tests the sign-in, incoming and outgoing, before the account is added.
- **Rules from a sentence.** "These should go to Newsletter too" on an open mail proposes the rule
  change in a chat, shows what it would have caught in the last 100 mails, and waits for Accept.
  Rules can also post a message to a webhook.
- **Search by meaning.** Besides ordinary text search, every message has an embedding, so "the mail
  about the broken heater" finds it without the exact words.
- **Glacier storage.** Old mail can leave the mail server for good and live on in MailVerdict's own
  database, still searchable, readable and answerable, and movable back with its flags and date.
- **Mail that behaves.** Undo send held on the server, every action sent exactly once even across a
  flaky connection and a reload, Ctrl+Z for the last few actions, and keyboard shortcuts for the
  everyday ones.
- **Private from whoever runs the server.** What a person would recognise as theirs is encrypted with
  their own keys before it reaches the database, and a sign-in alone opens nothing. Whoever runs the
  server cannot casually read anybody's mail
  ([what that covers and what it does not](docs/operating.md#what-it-protects-and-what-it-does-not)).
- **Built to be driven by an agent.** A REST API with worked examples, and an MCP server that
  searches, reads, files and sends mail and edits calendars and contacts.

Every feature, area by area: [docs/features.md](docs/features.md).

<p align="center">
  <img src="docs/images/calendar.png" alt="The calendar's week view with the month and calendar list on the left" width="100%">
</p>

## How it fits together

```
browser, phone app, MCP client
              │
              ▼
         MailVerdict  →  PostgreSQL  ←  PostIMAP  →  IMAP, SMTP, CalDAV, CardDAV
              │                             │
              └──────────→ keeper ←─────────┘
                  people's keys, in memory
```

MailVerdict does not speak IMAP. [PostIMAP](https://github.com/frederikberg/postimap) mirrors your
mailboxes, calendars and address books into PostgreSQL in both directions, and MailVerdict is an
ordinary Postgres-backed web app on top of that mirror. Marking a message read is an `UPDATE`;
PostIMAP carries it to the mail server. Content is encrypted before either of them writes it. The
[keeper](keeper/README.md) holds the keys of the people the server is working for, so that updating
the others locks nobody. [docs/architecture.md](docs/architecture.md) explains the
split and everything built on it.

## What you need

- Docker with Compose, or a Kubernetes cluster.
- One or more mail accounts reachable over IMAP and SMTP. Calendars and contacts need a CalDAV or
  CardDAV server, for example Nextcloud.
- An API key for at least one model provider: OpenAI, Anthropic, or any OpenAI-compatible server.
  Without one, mail works and the AI features skip their work until a key is set.
- An OpenID Connect identity provider whose tokens MailVerdict accepts, and an authenticating
  proxy in front of the web UI that signs a browser in ([Access](#access)); with compose, the proxy
  can run beside the app.

## Run your own

With compose, on one machine:

```bash
cp .prod.env.example .prod.env             # fill in the secrets and your sign-in service
export COMPOSE_ENV_FILES=.prod.env
docker compose up -d
```

The app then listens on `https://localhost:8080`, for the proxy that signs a browser in and hands its
token on; with `COMPOSE_PROFILES=signin` compose runs that proxy and the sign-in too
([The sign-in in front](docs/operating.md#the-sign-in-in-front)). On Kubernetes, two Helm charts do the same, this one with the keeper and
[PostIMAP's](https://github.com/frederikberg/postimap/tree/main/charts/postimap): the
[chart README](charts/mail-verdict/README.md) has the steps, with files for CloudNativePG and
Traefik.

**[docs/operating.md](docs/operating.md) is the guide for running it**: what it protects and what it
does not, the proxy in front, inviting people, updating without locking anybody, backing up and
restoring. Read *Backing up* before anybody relies on your server: a backup alone opens nobody's
mail, each person needs a device or their Mail Key.

At the first sign-in the app shows your *Mail Key*, once. Save it: it sets up a new device when no
other is at hand. A person with no mail account is then asked for their email address on the mail
screen, and the assistant sets the account up from there (*Settings → Accounts* adds more); mail
appears as it arrives. An administrator sets a provider key and picks the models under *Admin →
Providers & keys* and *Admin → Models*.

### Gmail and iCloud

Both are ordinary IMAP and SMTP accounts that sign in with an app password, and *Add account* has a
preset for each: pick the provider, enter the address and the app password, and the servers are
filled in.

- **Gmail.** A personal Google Account needs 2-Step Verification on before it offers app passwords
  ([how Google's work](https://support.google.com/accounts/answer/185833)); the 16-digit password
  signs in to IMAP and SMTP. Google allows 500 sent messages a day per personal account across
  all its clients and caps how much IMAP may download per day (its Workspace documentation names
  2,500 MB), so a large mailbox can take several days to finish its first sync.
- **iCloud Mail.** The Apple Account needs two-factor authentication, then an app-specific password
  ([how Apple's work](https://support.apple.com/en-us/102654)). IMAP signs in with the part of the
  address before the @, SMTP with the full address. Changing the Apple Account password revokes
  every app-specific password, after which the account shows an error until a new one is entered.
- **Google Workspace (work and school accounts) is not supported.** Google allows only OAuth for
  them, and PostIMAP, which does the IMAP and SMTP, signs in with passwords only.

Gmail shows one message in every label that carries it, in Starred and in All Mail, each as a
folder. So that mail is not classified and embedded once per copy, a Gmail account's folders are set
up on first sync: label folders have the AI switched off, Starred and Important are hidden as well,
and All Mail keeps its own name and never runs the AI. The switch is the sparkle beside each folder
under *Settings → Accounts → Folder Order & Visibility*; turn it on for a label whose mail should
be classified. The inbox, Sent, Drafts, Trash and Spam work as on any other server. A message that
sits in the inbox and in All Mail is processed through its inbox copy.

All Mail is not the Archive: it holds the inbox and Sent as well, so keeping it read or moving it
to the glacier would reach new mail too. The Archive button files into the account's Archive
folder; an account without one (Gmail has none of its own) files into All Mail, which is what
archiving in Gmail's own apps does. The assistant's account setup creates an Archive label.

For development — hot reload, plus a throwaway mail server and SMTP sink — see
[docs/development.md](docs/development.md).

## Configuration

Every option, with its default and an explanation, lives in
[`config/config.yaml`](config/config.yaml). That file is the documentation; this README does not
repeat it. Configuration comes from that file, then a sparse override file, then environment
variables, and the app refuses to start on anything missing rather than quietly substituting a
fallback.

Anything that changes at runtime is a **setting**, stored in the database and edited in the web
UI or through the API. Each setting is the instance's or a user's own: the machinery (the AI
providers and models, provider API keys stored encrypted, queues) belongs to admins and sits under
*Admin*, which only administrators see; each user has their own mail, calendar, undo-send and orders
preferences under *Settings*, their rules' webhooks and passwords are theirs, and an admin's own
preferences are theirs alone.

- **One provider and model per AI task:** spam verdicts (`ai`), embeddings (`semantic`), the
  order-matching, order-text and image-reading calls (`orders`' `decide_*`, `write_*` and `read_*`
  keys) and the assistant (`assistant`; its web lookup needs Anthropic). A provider is OpenAI, Anthropic (not for
  embeddings, it has no embedding model), or any OpenAI-compatible server by its own address, key and model
  name; a custom server's address is set on the task that uses it (`ai.base_url`,
  `semantic.base_url`, `orders.decide_base_url`, ...).
- **Embedding fallback (optional):** `semantic.fallback_base_url` and `semantic.fallback_model` name a
  second OpenAI-compatible embeddings endpoint serving the same model as `semantic.model` under its
  own name for it, with its own key (`embedding_fallback_api_key`). A failing provider (rate limit,
  outage, rejected key, spent allowance) is answered by that endpoint instead, for stored messages
  and for search, and what it returns is stored as the primary model's. Nothing is tried while the
  address, the model name or the key is unset. It must serve the same weights at the same
  precision: vectors from a different model do not belong in one search space (change `model` for
  that, which re-embeds the mailbox).
- A key is stored once per provider and shared by every task that names it, so mail that must stay
  private can sit on one provider while order analysis uses another. The Models page states
  beside each task which mail it reads; [docs/features.md](docs/features.md#privacy) has the
  details.
- A provider that runs out of credit, or rejects its key, pauses its tasks until it answers again,
  and raises an alert if that lasts (`providers.suspended_alert_after_seconds`).
- **Token usage:** the tokens of every paid model response are recorded locally with their
  purpose, provider and model, and pushed to an Elasticsearch data stream once
  `usage_export.elasticsearch_url` is set and an API key for it is stored
  (`elastic_usage_api_key`, written like a provider key). *Admin → System* shows how the push is
  going.

A handful of values stay environment variables, because they gate config loading itself or are the
fallback for a deployment that would rather not put a key in the database:

| Variable | Purpose |
|----------|---------|
| `ANTHROPIC_API_KEY` / `OPENAI_API_KEY` / `CUSTOM_AI_API_KEY` / `EMBEDDING_FALLBACK_API_KEY` / `ELASTIC_USAGE_API_KEY` | Fallback provider, embedding fallback and usage export keys, used only when nothing is stored via the Settings API |
| `MAIL_VERDICT_DATABASE_URL` | PostgreSQL connection, shared with PostIMAP |
| `POSTGRES_PASSWORD` / `APP_DB_PASSWORD` | The database's two passwords, PostIMAP's and the app's, used by compose |
| `ENCRYPTION_KEY` | The instance key, 64 hex characters: encrypts what belongs to no person (provider keys, the key push messages are signed with, devices' push addresses) and the server's own way in to somebody in custody. It opens the mail of those people, also from a backup made during their custody, and nobody else's. [Keep a copy](docs/operating.md#backing-up) |

## Access

Every request to the API and the MCP server needs two things: an OpenID Connect token, which says who
is calling, and a device that person set up (or, for an agent, its key), without which a sign-in
opens nothing; somebody the operator set up before they came is the exception until they have two ways
in of their own ([docs/unlock.md](docs/unlock.md)). MailVerdict validates the token against your
identity provider's published keys: an ID token for a browser, forwarded by an authenticating proxy in front of the web UI (oauth2-proxy, for example, which also handles the
sign-in), or an access token a native app or an agent sends itself. MailVerdict has no sign-in page
and no passwords; beside the token, a request shows that it comes from a device or an agent the
person set up ([unlock.md](docs/unlock.md#what-every-request-carries)). Set the `auth:` section of
[`config/config.yaml`](config/config.yaml): the issuer, its key set, the audiences to accept, and
the owner's subjects. It refuses to start without them. A token issued for longer than
`auth.max_token_lifetime_seconds` (a day by default) is refused however valid its signature, so
long-lived tokens cannot outlast a revocation; phones renew their short access tokens on their own.
A token issued to a client listed in `auth.refused_client_ids` (its `azp`, `client_id` or one of
its audiences) is refused whatever else it carries: that is how an app that used to forward its users' tokens here is cut off, every token it
ever issued at once.

The identity provider decides who someone is; MailVerdict decides which of their sign-ins may
still be used. It lists every signed-in phone, every browser, and every machine client (an
agent or script with its own token), with the name a phone gives itself and when each was last
seen. Anyone can sign out one of their own phones or browsers in *Settings*; an admin can revoke any
sign-in, and sign a person out everywhere at once. A revoked phone stays signed out until it signs
in again, a revoked machine client's subject stays refused, and a person's browsers come back once
they sign in again at the identity provider. One phone is told from another by the sign-in session
its token names, as Zitadel, Keycloak and authentik do; for other providers see
[Phone apps](docs/operating.md#phone-apps).

A machine client does not have to be as powerful as the person it signs in as. An admin attaches
its subject to a user as an *access key* limited to scopes: `calendar:read`, `calendar:write`,
`contacts:read` and `contacts:write`, optionally with writes confined to chosen calendars or
address books. A scoped key never reaches mail, settings, accounts, secrets or any admin route, is
never admin whatever its user is, and cannot send invitations; a refused request is recorded and
alerts the key's user. Everything it may reach is listed in
[`docs/access-matrix.md`](docs/access-matrix.md), and a route nobody opened for scoped keys stays
closed to them. Attaching, narrowing, widening and removing a key takes effect within `auth.principal_cache_seconds`.
A key that an admin widens needs a new agent key, which only its person can make, on a device of theirs.

Several people can share one instance. Each person sees only the mail, calendars and contacts of
the accounts they added. The owner is the first admin; `auth.owner_subjects` signs them in on a new instance, and after that their subjects are
ordinary entries an admin adds and removes like anyone's. Admins manage users and their subjects
through `/api/admin`; no admin screen shows another person's mail. A new
person becomes a user the first time they sign in, unless `auth.auto_provision` is off, in which
case an admin adds them first. The chart README has a worked example.

Whoever runs the server cannot casually read anybody's mail, and an admin cannot move an account to
themselves. Somebody who controls the machine and sets out to can still get at mail while the server
works with it: [docs/operating.md](docs/operating.md#what-it-protects-and-what-it-does-not) says how
far the protection goes.

## On a phone

<p align="center">
  <img src="docs/images/phone.png" alt="The inbox and an open message at phone width" width="60%">
</p>

The web UI works at phone width and can be installed to the home screen, where it also gets push
notifications.

[mail-verdict-ios](https://github.com/frederikberg/mail-verdict-ios) and
[mail-verdict-android](https://github.com/frederikberg/mail-verdict-android) are native clients for
the same server. They talk to the same API as the browser, signing in with the same identity
provider and sending their access token as a bearer token. Each sign-in is listed under the name
the phone gives itself, and can be revoked on its own ([Access](#access)).

An iPhone, and an Android phone with Google Play services, receive notifications through a push
relay run by the apps' publisher, because only the publisher can sign pushes for the apps (Apple
Push Notification service on the iPhone, Firebase Cloud Messaging on Android). Each notification is
encrypted on this server with a key that only the phone and this server have, so the relay forwards
what it has no key for. The notice sent while the server waits for a device after a restart is not
encrypted and names no person and no server.

- **The relay sees** the phone's device token, this server's IP address, and the size and timing
  of each push.
- **The relay never sees** a subject, a sender, an account, a message or a badge count, and it
  stores nothing.

An Android phone without Google Play services uses a UnifiedPush helper app such as ntfy instead.
The app registers the helper's Web Push endpoint like a browser does, and this server sends
standard encrypted Web Push to it, that is to the helper's push server (ntfy.sh, or one the user
runs); the relay is not involved. Without a helper app the
phone gets no notifications and catches up whenever the app is open.

Native push needs `ENCRYPTION_KEY`. The relays a phone may use are listed in
`push.relay_urls` in [`config/config.yaml`](config/config.yaml), and every push names the app
it is for (`push.relay_app`), since one relay serves several apps. Set it to `[]` to turn native
push off; nothing is then sent to any relay. With the chart's network policy enabled, allow egress
to those relays.

## Docs

- [docs/features.md](docs/features.md): every feature, area by area, and what reaches the model
  provider
- [docs/operating.md](docs/operating.md): running it for other people, from installing to restoring a
  backup, and what it protects
- [docs/upgrading.md](docs/upgrading.md): coming from version 10
- [docs/unlock.md](docs/unlock.md): devices, Mail Key and unlocking, the contract clients build on
- [keeper/README.md](keeper/README.md): the service that holds the unlocked keys
- [docs/architecture.md](docs/architecture.md): how MailVerdict and PostIMAP divide the work, live
  updates, the message pipeline, orders, glacier storage, calendars
- [docs/api.md](docs/api.md): the REST API with worked examples, live updates, and the MCP server
  at `/mcp`; the generated OpenAPI document is served at `/api/openapi.json`
- [docs/development.md](docs/development.md): setup, the test layers, running a dev stack,
  releasing
- [charts/mail-verdict/README.md](charts/mail-verdict/README.md): the Helm chart
- [docs/IOS_PARITY.md](docs/IOS_PARITY.md): which web features the iPhone app has
- [docs/ANDROID_PARITY.md](docs/ANDROID_PARITY.md): the same for the Android app

Built with FastAPI, SQLAlchemy and Alembic on the server, React and Next.js on the client, and
FastMCP for the tool interface.

## Known limitations, deliberately

- **Folders can be created and deleted, never renamed or re-nested.** IMAP's rename operation
  renames every child folder along with it, so it can't be mirrored as a single-row update; faking
  it by creating a new folder, moving the mail and deleting the old one would lose flags and
  dates. Deleting a folder destroys every message in it on the server with no undo, so it always
  asks for confirmation naming the message count.
- **Accounts sign in with a password.** Providers that accept only OAuth, such as Google Workspace,
  cannot be connected.
- **Nobody can reset a lost key.** A person without any device and without their Mail Key starts over
  with what is still at their mail provider.
- No offline mode, no PGP.

## License

[MIT](LICENSE) — Frederik Berg
