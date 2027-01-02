# Changelog

All notable changes to this project will be documented in this file.

The format is based on [Keep a Changelog](https://keepachangelog.com/),
and this project adheres to [Semantic Versioning](https://semver.org/).

## [Unreleased]

## [11.0.2] - 2027-01-02

### Changed
- Next.js 16.5.3, Tiptap 3.35.4, Base UI 1.10, TanStack Query 5.108, Jotai 3.1, virtua 0.56, pdf.js 6.5, Tailwind CSS 4.3.5 and Lucide 1.94
- The compose file and the chart's example run PostIMAP 2.0.2
- `opentelemetry-api` is no longer held below 1.46: its later patches take FastAPI's calls again

### Fixed
- A mail whose text sits beside an HTML comment keeps that text (DOMPurify 3.5.3)
- In the composer, a code block inside a numbered list no longer gains a space each time the draft is opened, and a link or image whose title holds a quotation mark survives saving

## [11.0.1] - 2026-12-31

### Fixed
- A person who is left out of unlocking because the database holds an older version of their key than was seen before is named in the app's log, and [the operating guide](docs/operating.md#when-something-is-wrong) says how to let them back in
- Removing a person while one of their devices sends a request no longer ends in a database deadlock
- Stopping the app while a search file is being written waits no longer for the write than the process has

### Changed

- The upgrade guide says that the role in `UPGRADE_FROM_URL` must be able to read the tables of both services.

## [11.0.0] - 2026-12-31

### Changed
- **The schema is sealed.** Every column holding something a person would recognise as theirs is encrypted before it reaches the database: with the mail account's key where the sync service reads it too, with the person's own key everywhere else. Ids, folder membership, marks, dates, sizes and queue states stay readable, and each readable column carries the reason in words that person can be shown. `docs/classification.json` lists every column of every owned table; a test fails on a column that is neither sealed nor explained. A database of an earlier version cannot be upgraded in place
- The models follow PostIMAP's contract version 2: one sealed `envelope` per list row, `msg_key` as a keyed hash, sealed connection details and keys per account. `src/mail_verdict/postimap/classification.json` is PostIMAP's own list of its columns, and the mirrored models are tested against it
- One Alembic baseline replaces the earlier migrations. It installs after PostIMAP's schema and refers to none of its tables
- The database keeps refusing a second default identity or a repeated address on an account, a repeated image exception, and a queue, alert, circuit or archive state no code handles. Uniqueness of a sealed value goes over its hash
- Orders and tickets work on sealed data: the list filter matches the person's opened rows, the automatic close runs for unlocked people, and an account given to another user takes its mail out of the previous owner's orders instead of moving any order
- Every table holding a person's rows carries `user_id` and is cleared with that person
- New tables for a person's ways in: `person_keys`, `openers`, `device_sessions`, `device_approvals`, `unlock_history`; `provider_agreements` for the provider addresses a person agreed to; and `journal_cursors` for reading PostIMAP's journal
- Webhook secrets and webhook deliveries belong to a person; an alert for whoever runs the server carries a code instead of text
- `seal_vectors.json` holds values the Python and the Node implementation of sealing both reproduce
- Mail that arrived during a pause is classified, filed and sorted into orders afterwards, however long the pause was; old mail that appears again (a folder switched on later, renumbered, moved by another client, restored or imported) sets nothing off. The setting `pipeline.live_max_age_days` is gone
- A person's ruling on a mail is never overruled by a spam check that runs later, and follows the mail to its new row when the mail server renumbers it
- Rules, their history, pipeline runs, webhook deliveries and named secrets are sealed with their person's key. The admin overview says who has rules and since when, no longer how many
- A run's `skip_reason`, `msg_key` and a circuit breaker's `reason` are codes in the API
- A spam check the provider did not answer is tried again every hour for three days instead of failing for good

- Calendars and contacts work on sealed rows. Contacts are ordered the way a person reads names, with accents and case set aside, and one created here is in its place and found before it reached the server
- `state_problem` of a calendar server says the kind of failure PostIMAP names, and `state` can be `locked`; `color_override` of a calendar takes a hex colour only
- An invitation mail's item key ends in the mail's hashed key instead of its Message-ID
- Alerts are read from the journal: mail that arrived while the server was down or its person was locked is announced afterwards, what is older than half an hour as one line per account (`mail_summary`)
- An alert for whoever runs the server is stored as a kind and a code, its words are made when it is shown
- A phone or browser somebody else signs in on is registered anew: name, folders and switches of the person before are gone
- The assistant works on sealed chats. A run belongs to its person: it is worked on while they are unlocked, goes back to the queue as it stands when they are locked, and goes on once their keys arrive; a change it had begun is reported as of unknown outcome and never made twice
- Passwords typed into a chat and a person's own Anthropic key are sealed with that person's key instead of `ENCRYPTION_KEY`. `setup_unavailable`, `own_key_unreadable` and the `503 no_encryption_key` answers of the assistant are gone, and `client_id` takes letters, digits, `-` and `_` only
- An MCP client whose key cannot unlock connects while its person is locked and is told by each tool that it is paused and since when. While mail is being caught up with, every answer over MCP and every reading step of the assistant says since when
- Search answers from one encrypted file per person (`search.directory`): words, beginnings, typos and meaning over mail and archived mail, with the filters, order and paging as before, and an address found by any of its parts. From four letters on, what is typed is also found inside longer words (`Rechnung` in `Stromrechnung`), after all other matches. A separate low-priority process keeps the files up to date and makes lost ones again, newest mail first
- `catching_up` on `POST /api/search`, `POST /api/embeddings/search` and the MCP search tools says when mail can be missing because a file is not complete. The MCP tools `search_mail` and `semantic_search_mail` answer an object with `results` and `catching_up` instead of a list; `search_mail` takes "a phrase", -without and OR and orders by where a word matches, then by date
- `before` of `POST /api/search` takes only `next_cursor`, and stays valid when that message is deleted
- Each person's search moves to a newly configured embedding model when their own mail is ready
- The people written to, recent contacts, contact groups and the photo index come from the search file; `partial` on the last two says that it is not complete yet

- What is searched for on the web is no part of the page's address that a server sees (`/search#q=`)
- Why a mail was skipped and what a provider lacks are sentences on the web; the operator's list of people leaves out mailboxes set aside and shows them beside their person
- The browser tests run on the shared stack of the e2e tests

### Removed
- `search.exact_scan_max_rows`
- `correspondents` and `correspondent_cursors`: the list of people written to is derived from mail and belongs in the person's search file
- The `vector` and `pg_trgm` extensions, full-text columns and every search index
- The chart's `serviceAccount.automount`; `networkPolicy.enabled` now means who may reach the pods and is on, and outgoing traffic has its own switch, `networkPolicy.restrictEgress`

### Added

- The web app sets a person up with their Mail Key, unlocks the server by itself inside whatever request finds it locked and from its service worker, lets a new browser in by two digits or the Mail Key, keeps nothing of a visit on a borrowed computer, and starts over. *Settings → Security* has the ways back in, the one list of devices, agent keys beside the access keys, what the operator can see and the unlocks after outages; it replaces *Signed-in devices*
- `GET /api/unlock/state` answers `unfinished` when no device ever came back after the set-up, so that another one can offer to set the person up anew
- API answers that say nothing about caching are `no-store`, and signing out clears the browser's cache of this server
- After a total outage the server wakes people's devices so that they unlock it: a silent push, a quiet notification after 90 seconds, one ordinary one after 15 minutes (`docs/unlock.md`, *Wake pushes*)
- A device asking to be let in is pushed to the person's other devices (`device_approval`), and taken back once it was answered
- The keeper (`keeper/`): a small separate service that holds people's unlocked keys in memory,
  as one or three copies that hand their keys to each other, with its own image
  (`mail-verdict-keeper`), version and release tag.
- The server fetches people's keys from the keeper (`keeper` in config.yaml): a restarted server serves everybody again without a device. A locked person gets 423 `locked` from every route and the same from every MCP tool; `keys.changed` on the event stream says when that changes
- Background work runs per person, with their keys: queues, timers and readers of PostIMAP's journal leave out who is locked, charge them no attempt and start when their keys arrive
- The server runs as four processes: web, two for search and one that writes the search files (`search.directory`)
- A sign-in alone opens nothing: every request also presents a device session or an agent key (403 `device_required`). People set up, unlock, let devices in by typing two digits or with their Mail Key, remove devices, change all locks and start over under `/api/unlock` (`docs/unlock.md`); somebody set up by the operator stays in custody until they have two proven ways in of their own
- Adding a mail or calendar account makes its keys and stores its connection sealed
- The e2e tests and `scripts/devstack.py` run the server, PostIMAP and three copies of the keeper together; `scripts/update_postimap_contract.py` refreshes this repository's copies of PostIMAP's contract, and a test fails when they differ
- The log carries no content, whoever writes the line: text only where it is written in the code, exceptions as class, codes and frames, requests as routes without their parameters. An uploaded file stays in memory instead of a temporary file; a form larger than any route takes gets 413
- The server switches off memory dumps and debugging for all its processes, needs `PYTHON_DISABLE_REMOTE_DEBUG=1` to start, and logs a process in its container that it did not start
- `PUT /api/settings/{category}` and the settings import answer 400 for a key the category does not have, instead of storing it
- The leak gate (`tests/pg/test_leak_gate_pg.py`): content put into every column, route and tool, and every device secret, session, Mail Key and agent key, is searched for in the database, its files, the logs and every file the server writes
- Devices and sign-ins are one list: removing a device ends its sign-in, ending a sign-in removes its device, and each browser is an entry of its own
- `GET /api/unlock/operator-view`: what whoever runs the server can see, in plain words, made from the column classification
- Removing a person destroys their keys in the database and in the keeper, with the mailboxes they set aside (`?with_archive=true` also removes mail that exists only here); the admin's user list marks set-aside mailboxes
- A request an access key may not make is recorded and alerted without the person's keys at hand, at the latest when they unlock
- After an outage a person's devices know since when nothing was done with their mail (`locked_since`)
- An admin's lists of sign-ins and access keys answer without the names, which only their person can read
- Mail lists, conversations, filing, tags, folders, unified views, compose, undo send, archive, retention, identities and accounts work on sealed content. A list row opens one envelope and never a body, and a long page is read in portions
- An archived message leaves the mail server only after everything stored of it has been opened again, right before the removal, and only if the message there is the same byte for byte. A restore that waits for its account is never started twice
- A mail that some recipients will not get reads "Sent, but not to ...", and one whose sending cannot be confirmed "May have been sent", in the notifications, the outbox (`headline`, `error_class`) and the web
- `GET /api/admin/accounts` answers per person how their mail and calendar accounts are doing, never what they are called. Giving an account to another user is gone, on the server and in the web
- Removing a mail account removes every row this server kept about it
- A held mail goes out although the draft it was written from was deleted meanwhile, and one that cannot move holds up no other
- The chart installs the keeper, three copies with a version of their own that a release of the app does not restart, and publishes what each pod looks like for the keeper to check; PostIMAP's chart does the same for its own pod (`KEEPER_SHAPES` takes several ConfigMaps)
- `compose.yaml` runs two copies of the keeper, makes the secrets the services prove themselves to it with, gives the app a database role of its own, and says how to update without locking anybody
- The server's port speaks TLS (`server.tls`), with a certificate of the install, taken over when it is renewed, or one it makes at every start. The chart asks for TLS to the database as well (`databaseTls`)
- The chart's second Ingress serves the paths that must work without a sign-in, `/api/unlock` and `/api/unlock/transport` among them (`ingress.publicPaths`)
- `docs/operating.md`: running it for other people, from installing to restoring a backup, and what the encryption protects and what it does not
- Install tests: a fresh install from the compose file and from the charts, releases that lock nobody, and a backup restored into another fresh install and opened by a phone
- The production image has no health check: the command would run inside the container, where the server reports it as a stranger. Ask `GET /api/health` from outside
- What a person searches for, writes to or names stands in no web address any more: contact, calendar, order, chat and unified view lists and searches take it in the request's body, and a unified view's name in the browser's address stays in the browser
- The search page says when search is still catching up, and reads the results again until it has
- An archived mail counts as removed from the mail server when the server has done it, not after ten minutes without a complaint; it can be put back that much sooner
- An event moved to a calendar of another calendar account is refused with the reason, and the event editor offers only the calendars of the account an event is on
- After all locks were changed the old keys are deleted within minutes. With the database rights of a real installation they would have stayed for good
- The MCP tools for contacts and events say what an address, a phone number or a reminder consists of, and refuse another shape with the reason
- An event another program saved in an unreadable form answers 422 instead of failing
- `python -m upgrade.from_v10`: carries a version 10.9 database into this version's. Mail keeps its ids, so nothing is fetched or handled again; the owner gets a Mail Key and an agent key, everybody else is placed in custody; a separate check compares both databases item by item. `plan` tries every row against the rules of the new database beforehand and names those it would refuse; no key is made for a server that runs with another `ENCRYPTION_KEY`; everybody's yes to the AI providers in use is written down; mail halfway into the archive or out of it ends where it would have. `docs/upgrading.md` has the steps
- Mail goes to an AI provider only once its person agreed to the provider's address: `GET` and `PUT /api/me/ai-providers`, one question above the mail, one switch at set-up, and *Settings → Security → AI providers*. Until then the mail works without the AI features, and what came in meanwhile is made up for. `GET /api/admin/ai-providers` and its `/preview` tell how many people have not answered. The setting `assistant.provider_notice_acknowledged` is gone
- Webhooks and named secrets are each person's own and need no admin role. A person without it reaches public addresses only, checked against the address that is connected to (`internal_address` for a rule that visibly names another); an administrator's webhook may also go to internal ones. Their names travel in bodies: `PUT /api/secrets` and `POST /api/webhooks/deliveries`, `/retry-failed` and `/backfill` take `name`, a secret is removed by its id

### Fixed

- While the search processes are down, address suggestions still offer the address book, and recent contacts, contact groups and contact photos say that search is unavailable instead of failing
- The web app after a second look at every screen: the notice about unsent mail can be put away for good, Back closes an open mail, editors ask before typed text is dropped, a page that could not load says so and recovers by itself, and forms at the side use a phone's whole width. Search answers sooner after a start, and a second mail account can be added right after the first
- A mail put back from the archive is not given up because everything was down or the account was locked for a while: that takes a comparison of its folder half an hour after it was sent. One that turns up after it was given up leaves the archive all the same, instead of standing in the archive and in the folder for good
- The web app, as used by hand: a key acts on the mail last opened and every move says where it went with Undo; the reader's buttons fold into a menu instead of leaving the screen, and a long subject leaves the mail room; a phone's menu closes on a choice; the calendar follows the date past midnight, Today shows now, short events over midnight are no longer whole days; Sent and Drafts name the recipient, rows mark files and answers, a refused password is said in the account form, and an invitation is answered from its mail
- After all locks were changed, search goes on by itself: the new search file is made at once instead of with the next mail that changes
- Search in mail, contacts and events finds ä, ö, ü and ß typed as ae, oe, ue and ss, and the other way round. A contact is also found by their organization
- `GET /api/outbox/{id}` and its files hand out a message that could not be sent, or may have been, so that it can be opened again
- The assistant's button for a change nothing brings back says so ("Delete for good", "Accept, delete for good")
- "Mail since 03:02 is still arriving" says what is missing, and goes once every mailbox was compared with its mail server
- What is written in the web app is never lost: a mail that was begun is kept under a name of its own, files included, until it is sent, saved or deleted, and is offered above the list. Undo after Send, closing, Back, a reload and the next mail no longer cost it. Events, contacts, rules and settings keep what was typed as well
- Compose, a contact's address and Undo open the compose window on a phone. It starts in To, Enter takes the first suggestion, Ctrl+Enter sends
- A mail that could not be sent, or may have been, opens again from its notice and from the bell; the second kind asks before it goes out again
- A conversation unfolds its unread mails, which count as read once they were on the screen, and can be archived or deleted as a whole
- A Mail Key saved as a PDF or in a password manager stays the key when the page ends before Continue, and the PDF says when it was made
- A mail that could not be put back from the archive is named in the bell, with the word that its copy is safe
- The first message of a chat with the assistant can carry files
- The line about mail that arrived during a pause ("16 new messages") reaches the devices that chose folders for their notifications. It was never sent to anybody
- One alert that names no message cannot keep a mail that is stuck from being announced any more
- Why a mail did not go out is said in words on the web
- The mail left open comes back on opening the web app only as long as nobody has clicked or typed anything yet
- The switch on the search page is called "Search by meaning", like the sentences around it
- A conversation shows the same number in the list and in the reader: a threaded list row carries `conversation_count`, the messages of every folder
- Sent and Drafts name people: a list and search row carries `to_names`, the name the mail was written with, else what the person's contacts call the address
- Search finds a mail by the name of an attached file, and a mail sent from here by a recipient's name. Search files are made again once, from the rows
- A search excerpt shows what was written, or the file's name, not header addresses or the subject again
- A server whose temporary folder is too deep for the search processes' sockets says so and does not start
- A mail sent back from the archive that never arrived is named in the bell, with the word that its copy is safe
- Pressing Send again after an answer was lost keeps the mail when the server has given the first try up meanwhile, says why, and asks first where that one may have arrived. A given-up mail opens only with all the files the server still has.
- A change, a cancellation or a guest's answer finds its event also in the moment before the calendar server has it: mails that waited together end as they would one by one
- An event and the mail to its guests are stored together or not at all, an answer and its reply too
- A move into the archive that stopped half way and is asked for again leaves the mail in the archive, shown; a mail filed elsewhere in the meantime stays there; asking again for a move that is done is answered as done
- Conversations in a large archive are all looked at in turn, not the first 200 for ever
- Contact groups stay groups through the upgrade from version 10, Apple's among them, and its check compares them. A mail in the archive that no list of version 10 showed is shown
- A spam check or rule that comes late leaves a mail where it has been filed since it arrived: the verdict is recorded, nothing is moved, deleted or marked
- Admin > Users says for each person how many ways in they have, what to do where there is one, and for whom the server still holds a key. The alert about an account nobody owns names what removes it
- Phones sign in with Keycloak and authentik too: `auth.native_sign_in_handle` is `session` (Zitadel's token id, else the `sid` claim) or `subject`; with `subject`, a sign-in newer than the removal gets a removed phone back in. compose.yaml passes the phone client's id
- compose.yaml has an optional profile `signin` with Caddy and oauth2-proxy in front of the app
- Kubernetes: example manifests that back the database up into an object store and restore it
- The guides say what holds: every agent needs an agent key after the upgrade, the old database stays readable, how custody and phone apps are set up
- What the calendar server refuses, or does not answer to, is told in the bell by the entry's name, contacts included: `calendar_refused` and `calendar_waiting`. A refused event or contact stays where it was entered, and saving it again tries once more
- Whether mail is announced by itself, gets its spam check and belongs into a gap goes by when it arrived (`messages.arrived_at`), not by the date its sender wrote: a mail held back on its way was announced as "came in while MailVerdict was catching up", and spam with an old date was never checked
- The answer to a repeated send says in `repeated` whether the server holds the same mail or an earlier version of it, and in `cancelled_at` that it was taken back. The composer keeps changes made after a lost answer instead of taking them for sent
- Sends taken back with Undo are deleted after `outbox.keep_taken_back_days`; an outbox row PostIMAP has emptied is neither listed nor opened, and still answers a repeated request
- People take turns in every queue, so one person's backlog of mail, orders, vectors or webhooks holds nobody else up; the pass that settles alerts of read mail reads one person's alerts
- The bell says when its notifications could not be loaded, with a button to try again, instead of "Nothing yet"
- A setting saved while the person's keys are fetched again keeps its new value on the server
- Somebody whose key the server holds can repeat a set-up whose answer was lost, on a phone or a browser, any number of times: a device counts as a way in of their own once it came back, and only then can the server's go
- A person with an account, or whose only device was removed, is never offered to be set up anew: `unfinished` is false, and the Mail Key lets a device in
- An account, a way in or a session stored while the person's locks change goes with the key that counts afterwards. An account whose stored key does not open leaves the person's other mail readable and a lost device removable
- A key service that knows a newer key than the database answers 503 `unreachable` instead of `refused`, so browsers and phones keep their secret. It keeps nobody else from unlocking or setting up
- A request at the very moment a device is removed or the locks change never makes either of them fail
- The Mail Key before stays good until its replacement is finished
- An edit made while the locks change is never replaced by what was there before
- A copy of the key service goes on filling itself from the others after an unexpected error
- An access key that an administrator widens, or attaches anew, needs a new agent key, which its person makes on a device of theirs. An agent key made for a limited access key never serves full access
- A mailbox set aside by starting over is at rest: its accounts are switched off, the server drops its keys and no device takes notifications for it. Brought back, the accounts that were in use go on, and paused ones stay paused
- A removed phone takes no more notifications where all phones of a person share one sign-in (`auth.native_sign_in_handle: subject`), and the others go on taking them
- An agent key whose access key was removed or signed out is listed under *Settings → Security → Access keys* for removal, unlocks nothing, and is no way in that is left when the last device is removed
- What an access key may do can be changed while its person is locked, also when it has a name
- The upgrade from version 10 gives a rule's password to the people whose rules name exactly it, as `{{secret:NAME}}` or `{{oauth:NAME}}`. Its check opens each row with the keys of the person it is of and nobody else's, and names one that does not open or is somebody else's. Devices of version 10 get no notifications until they are set up again
- The Security page, *Change all locks* and *Admin > Processing* say what the server does: an agent key and, during custody, the server itself open mail too; backups made during custody stay open to whoever runs the server; the entrance of the server is named among what remains possible

## [10.9.2] - 2026-12-27

### Security

- Updated `dompurify`, the browser's second pass over a mail's HTML, to 3.5.2. The template and
  in-place sanitizing bypasses it fixes are in options MailVerdict does not use; mails are shown as
  before.

## [10.9.1] - 2026-12-26

### Fixed

- The "1 waiting" beside Assistant goes away on the web once the chat is answered. It stayed when
  the chat was opened from a mail, and came back with every start of the app: the count is now read
  from the server on every change of a chat, and no longer kept in the browser.

## [10.9.0] - 2026-12-25

### Changed

- An order's subject keeps a brand that is part of what was bought ("Spotify Premium subscription",
  not "Premium subscription"), and still never adds the shop that sold it, which is shown beside the
  subject on every screen. It keeps a size or model that is part of the product ("Basmati rice
  5 kg") and never says how many were ordered. The orders write prompt and its evaluation cases
  agree on these rules, and the measured orders model is Opus 5.6.

## [10.8.8] - 2026-12-24

### Fixed

- An invitation whose organizer cancelled or changed it by mail is listed and counted once, as
  that change, on the web and on both phones: it no longer also waits for an answer at its old
  time, so the invitations count no longer counts it twice. Until the change is applied, an answer
  to the old state is refused with a sentence saying what to do first, and the web's answer
  buttons say so instead of offering Accept on an event that was cancelled.

## [10.8.7] - 2026-12-24

### Fixed

- Contacts come back on the phones once a calendar server that stopped listing its address books
  lists them again (as after a refused password): the contacts changes feed answers a phone that
  synced in between with `410`, and the phone reads the list again. A phone holding a sync token
  from an earlier version reads the list again once.

## [10.8.6] - 2026-12-24

### Added

- The web answers one occurrence of a repeating invitation: the reply confirmation asks whether
  the answer is for that occurrence or the whole series.
- An event whose organizer changed or cancelled it by mail says so in its details on the web, as
  the phones do, and leads to Invitations.
- A contact's page on the web lists their next events.
- The calendar server card on the web has Change password: offered beside a refused sign-in or a
  missing account, and in the card's menu at any time.

### Changed

- The calendar server card on the web shows what is wrong and its action (Change password or Sync
  now) without unfolding it; a server that never connected also says a wrong address means adding
  it again, and a paused server says Paused.

### Fixed

- A month the month view could not load says so, with Retry, instead of placeholders that look
  like loading forever.
- An event opened from search, the invitations list or a link in the day or week view is scrolled
  into view.

## [10.8.5] - 2026-12-24

### Added

- A DAV account carries `state_problem` beside `state_error`: what the error says went wrong
  (`sign_in_refused`, `account_not_found`, `unreachable` or `unknown`; `null` when the state is no
  error), read once on the server from PostIMAP's free text instead of in every client. The web's
  server card says a sentence per kind, and shows the server's own text for an unknown one.

### Changed

- Counting the invitations that wait no longer costs more with every invitation mail ever
  received: a mail whose own event has ended is not read again (`calendar_intake.ends_at`,
  migration `0070`, written at intake and import, and once by the list for older rows), and the
  open mails' messages and attachments are read in one query each instead of one per mail. An
  invitation in no calendar for a series, or for an event still ahead however long ago it came,
  still waits.

### Fixed

- An invitation already filed in a calendar no longer shows as in no calendar, ready to be filed
  a second time, when its UID is long enough for the calendar text to fold it and the server has
  not read the new event yet.
- A contact of a deleted address book, and an event of a deleted calendar, are no longer found by
  id: reading, changing, deleting or answering one answers 404 until the server purges them, and
  nothing is created in a deleted address book or calendar.

## [10.8.4] - 2026-12-24

### Added

- `scripts/devstack.py` lets a debug build of a phone app sign in to it through the app's own
  sign-in: its token issuer serves a discovery document, an authorize page offering the owner and
  the second user, and token (code with PKCE, rotating refresh) and revocation endpoints, with
  access tokens a phone's sign-in is listed and revoked by. `--port` and `--issuer-port` fix the
  two ports a phone reaches through `adb reverse`; `--without-features` lists no `features` in
  `GET /api/me`, as a server older than the phone apps' calendar and contacts areas does.
- The development seed (`scripts/seed_dev.py`, and with it `scripts/devstack.py`) holds a Work
  calendar beside Personal, an event a few minutes after seeding with a reminder, an all-day event,
  a weekly series, an unanswered invitation, an invitation mail, and contacts with phone numbers
  and companies. `--skip-mail` and `--skip-invitation` seed again without the corpus or the
  invitation mail; the devstack prints the ports to seed it again with.

### Changed

- `scripts/devstack.py` links the Personal calendar to the mailbox's identity, and names no push
  relay unless `MAIL_VERDICT_PUSH_RELAY_URLS` is set, so a phone signed in to it never registers
  with the relays `config.yaml` lists.

### Fixed

- An invitation waiting for an answer is listed when the calendar server stored the line naming
  the person's address folded in the middle of it, as servers fold every line past 75 octets.
  Such an invitation was missing from the invitations list and its count, while the event itself
  showed the open answer.

## [10.8.3] - 2026-12-23

### Fixed

- A meeting its organizer cancelled by a mail still waiting to be confirmed no longer reminds,
  set aside or not: its reminder is withdrawn, and comes back only once that mail is deleted or
  marked as spam. One its organizer changed by such a mail still reminds at the time in the
  calendar, and the reminder's words end "the organizer changed this, not applied yet". The events
  API names such a waiting change on each occurrence (`held_change`), and a reminder's push carries
  `held_change` for a waiting change.

## [10.8.2] - 2026-12-23

### Fixed

- A push names a reminder or an invitation for withdrawal only to a device whose own switch for
  that kind is on. A phone on an app build from before reminders, beside one that has them on,
  showed a generic banner instead of the mail's sender and subject while a dismissed reminder was
  listed; reminder and invitation ids also no longer crowd mail out of what a device withdraws.
- A contact edited down to a company, a mail address or a phone number is shown by it, as a new
  one with those fields is, instead of keeping its old name or none; an edit that leaves nothing
  to show is refused like such a new contact.

## [10.8.1] - 2026-12-22

### Fixed

- A contact that is only a phone number can be saved, through the API and in the web's contact form; it is shown by its number, which is
  what other contacts apps show for such a card, until it is given a name.

## [10.8.0] - 2026-12-22

### Added

- Web: accepting an invitation, or answering it tentatively, says which reminder you will get and
  stores it with the answer: the event's own reminders, else the calendar's usual one for a timed
  event, else none; the reply confirmation lets you pick another or none.
- Web: a calendar's reminder settings have the switch "Reminders from this calendar" (off: its
  events never remind you, on any device), apart from the default reminder for new events; the
  bell in Manage calendars is struck through while it is off.
- Web: guests can be added to and removed from an existing event you organize. Every save,
  move or delete that would mail guests asks once -- which events of a series, and whether the
  guests are told -- and can be done without mail ("Save without sending" for a new event's
  invitations); the toast afterwards names whom the server mailed.
- Web: a chat opened from a mail offers Add to Calendar and Add to Contacts, which start it with
  that intent; Add to Contacts adds the sender with what the signature says.
- Web: Settings → Notifications has two switches per browser, "Event reminders" and
  "Invitations", both off until turned on. A reminder shows the event's time and place and opens
  the event at its occurrence (Join for a video meeting); an invitation says who, what, when and
  what it overlaps, and opens where it is answered. A notification whose alert is gone (read,
  answered, over) closes while a MailVerdict page is open, or with the browser's next
  notification; the browser reports its time zone when it changes.
- Web: the calendar's Invitations button lists everything that waits for an answer -- invitations
  to answer, changes and cancellations by the organizer, invitations in no calendar -- with
  "Not now" per item, "Set all aside", and the count beside Calendar in the sidebar; each opens
  where it is answered.
- Web: the calendar has a search field: events from every calendar and year, Upcoming then Past,
  each with where it matched (notes, a guest), hidden calendars marked, a line when results may be
  missing; a result opens the event at that occurrence.
- `DELETE /calendar/events/{id}` answers `200` with `mailed`, the guests its cancellation went
  to, for one occurrence, a single event and a series alike (it answered `204` with no body); the
  MCP `delete_event` tool returns the same `mailed`.

### Changed

- Web: an all-day event offers reminders on the day at 09:00, the day before at 18:00, two days
  before at 09:00, a week before at 09:00 and a custom day and time, instead of minutes before
  its start; a new all-day event starts without the calendar's default reminder. A guest's
  tentative answer reads "Tentative" rather than "Maybe".
- Web: Undo of a moved occurrence puts it back on its series when it followed the series before
  the move, and otherwise restores its earlier times without mail; a move that mailed guests
  offers no Undo.
- Web: the contact form has first and last name and a postal address in five fields (street,
  postal code, city, region, country), written as the card's own parts; a contact whose name is
  stored as one string opens split at its last space and is written in parts when saved. A
  contact needs a name, a company or an email address, no longer a name and an email.

### Fixed

- Web: a reminder after an event's start reads as "after the start" in the event form instead of
  a negative number of minutes before, and Custom in a reminder's menu opens its own fields.
- Web: editing a contact a second time opens on what the last save stored, not on what the form
  held when it was first opened.
- Web: the toast after deleting an event names whom the server sent a cancellation, where the
  server says so; an older server's empty answer still gives the toast it gave.
- Web: a birthday stored with the year 1604 (how Apple's contacts write one without a year) reads
  as having no year instead of being born in 1604, and saving the contact unchanged leaves it as
  stored; the birthday fields also reopen on what the last save stored.
- The contacts of an address book deleted on the server, or deleted here before the server had
  confirmed it, stayed in the contact list, its total, the recent contacts, search, sender names
  and avatars until the mirror purged them, and the changes feed never reported them; they
  leave at once and the feed lists them as removed.
- A custom label on a contact's phone number, mail address or address ("Ski hut") written here
  read as "other" in Apple's Contacts and on Android, and one written there did not read here;
  both sides now use the grouped label form those apps and Nextcloud's Contacts share. A mail
  address Apple typed as Internet and Work reads as Work.
- A birthday without a year read as the year 1604, or the year its card names as omitted, when
  an Apple, Android or Nextcloud card stored it that way; it reads as `--MM-DD`. One set here on a
  vCard 3.0 card, which has no date without a year, is written the way those apps write it there.
- A guest's emailed answer was written onto the organizer's event even where it held in a
  read-only calendar, where the calendar server refused it, or in a deleted one; it is left
  alone there, and a deleted calendar's events never count as the event an emailed invitation
  is about.
- The mail carrying a tentative answer to an invitation read "has tentative the invitation"; it
  reads "has tentatively accepted the invitation".

## [10.7.0] - 2026-12-22

### Added

- `GET /calendar/events/search` searches events in every calendar and every year by title,
  place, notes, guests and organizer, folded and escaped notes included, and `attendee` lists
  the events a person takes part in as guest or organizer: one hit per event (a series at its
  next occurrence, or its last), each saying where it matched, upcoming first. The MCP server
  offers it as `search_events`.
- `GET /calendar/events/changes?since=` answers which events changed and which were removed since
  a sync token, with the days each change touches and the calendars the list covers; every event
  list carries a `sync_token`.
- `GET /calendar/invitations` lists everything that waits for the person: events to answer (once
  per event, a series at its next unanswered occurrence, within the next twelve months), changes
  and cancellations by mail not applied yet, and invitations that reached no calendar, with a
  `count` that leaves out what is set aside or came in as spam. `GET /calendar/invitations/count`
  gives the count alone, `POST /calendar/invitations/set-aside` sets items aside ("Not now") or
  brings them back for the person on every device, and `calendar.invitations` tells open clients
  the new count.
- What an invitation overlaps (`overlaps`: busy, timed events of shown calendars the person has
  not declined, the first three) on the invitations list, on every event instance the person has
  not answered or answered tentatively, and on the per-mail invitation.
- Invitation mails notify as `invitation` alerts on a device that turned `invitations_enabled`
  on, in place of their new-mail alert there: a new invitation, a change or a cancellation, with
  who it is from, the event's title and dated time, what it overlaps and, for one that reached no
  calendar, that it is in none. Every other device gets the new-mail alert as before. The alert is
  withdrawn once the invitation is answered, applied or set aside, once its mail is read, or when a
  newer change to the same event arrives.
- `features` on `GET /api/me` lists the areas beyond mail the server carries in full
  (`calendar_contacts`), which the phone apps read before showing their calendar and contacts
  screens.

### Changed

- `contacts.changes_max_age_days` is `dav.changes_max_age_days` and bounds both changes feeds; a
  configuration still setting the old key gets the default (14 days).

### Fixed

- An event edited in MailVerdict read back as it was before the edit, in the month view and the
  reminders, until the calendar server had taken the change -- for as long as it was unreachable.

## [10.6.1] - 2026-12-22

### Added

- A device reports its time zone (`time_zone` on push registration and on `PATCH
  /alerts/subscriptions/{id}`), and an all-day event's reminders fire in the zone the person's
  devices reported, before the request's `tz`. The web app sends the browser's zone when it turns
  notifications on.
- `invitations_enabled` on a push subscription, the switch for the coming `invitation` alerts.
- `notify` on creating, editing and deleting an event: `false` saves it without mailing the
  guests. The answer of a create or an edit names who was mailed what (`mailed`).
- The organizer can change the guest list of an existing event (`attendees` on `PATCH`): the added
  get an invitation, the removed a cancellation, the rest an update.
- `POST /calendar/events/{id}/occurrences/{recurrence_id}/revert` puts one changed occurrence back
  to following its series.
- An answer to an invitation can carry the person's own reminders (`reminders` on `respond`),
  stored on their copy and never sent to the organizer.
- Calendar reminders are pushed as `reminder` alerts at their time to a device that turned
  reminders on. The alerts follow the calendar: an event that moves reminds again at its new time
  and its old banner is withdrawn; a declined or cancelled one, or one from a calendar with its
  reminders off, is not sent; a reminder added more than a minute late is not sent; the banner is
  withdrawn when the event ends. A reminder push carries the event's keys (object, occurrence,
  uid, reminder id, firing time, start, end, all day, place, meeting link) and lives until five
  minutes after the event's start, within five minutes and an hour; its title and body carry the
  date. A push's `resolved` lists the reminder ids of withdrawn reminders after the alert ids, and
  a Web Push message carries the alert's `kind`.

### Changed

- Every device is switched out of reminder alerts, and a newly registered device starts with
  reminders and invitations off until its app turns them on. Reminder and invitation alerts stay
  out of the bell's list, badge and counts, and out of "dismiss all"; the alert lookup still
  answers for them.
- A change of only an event's reminders, Busy/Free or calendar no longer mails its guests an
  update, and no longer advances the event's version.

### Fixed

- A checklist with nested items is sent as a nested list with a ballot box on every item at every
  depth; the outbound sanitiser used to leave a stray `</p>` and keep the child's wrapper elements.
- Outgoing mail: styling the quote bar and code blocks, writing checklist boxes, dropping images
  with no source and resolving inline images work on each start tag's own attributes rather than
  on the whole string, so text inside a quoted message's attribute value stays in that value
  however the HTML library escapes it. An image whose source was removed is dropped even when its
  alt text reads like a source.
- Editing, cancelling or answering one occurrence of a series for the first time no longer moves
  it to the day the series starts when the request names no new time.

## [10.6.0] - 2026-12-22

### Added

- Model prices for `claude-opus-5-6`, and it is the assistant's default model.
- `GET /calendar/events` lists a range of days (`start`, `end`) as well as a month, with the same
  response.
- Every event instance names each reminder's firing, `fires_at` and an `id` that changes when the
  event moves, and says whether the occurrence reminds the person at all (`reminds`): not when it
  is cancelled or declined, not for an unanswered invitation whose mail is in Junk or marked as
  spam, and not from a calendar whose reminders are off.
- A calendar's `notify_reminders` ("Reminders from this calendar"), settable on `PATCH
  /calendars/{id}`: off by default for a read-only calendar, on for every other.
- An event's own link, `url`, read and written on the events API (web addresses only).
- A create may name the mail the event is made from (`source_message_id`), which the event then
  reads back.

### Fixed

- A structured model call that ends with the `schema_enforcement_failed` stop reason is retried
  like any other output that does not match the schema.
- A contact save that removes one email, phone, address or website and corrects another keeps
  the corrected one's own type and label instead of handing it the removed one's; a removed
  entry's custom label goes with it, and a type changed on a custom-labelled entry replaces that
  label, which phones show in place of the type.
- A contact holding several notes shows all of them in its notes, and editing them no longer
  leaves the ones after the first unseen on the card.

## [10.5.0] - 2026-12-22

### Added

- Contacts carry a structured name (`name`: given, family, additional, prefix, suffix) and
  addresses in parts (`street`, `postal_code`, `city`, `region`, `country`) on read and write,
  beside the `summary` and address `text` that stay as they were. A contact can be created from
  a name, a company or an address alone.
- `GET /api/contacts/changes?since=` answers what changed and what was removed since a sync
  token, which the contact list's first page now carries together with `total`.
- `GET /api/contacts/recent` lists the contacts last mailed with.
- A contact photo carries a `version`, which its photo endpoint sends as an `ETag` and answers
  `If-None-Match` with `304`.
- The assistant's mail intent `add_to_contacts` adds a mail's sender to the person's contacts.
- Mail in the dark theme is drawn dark from its own design: every colour the sender declared is
  paired with a dark counterpart that keeps its contrast, dark and vivid areas keep their colours,
  and a sender's own dark-mode rules are no longer used. `GET /api/messages/{id}` and `.../thread`
  take `appearance=adaptive` and answer `body_appearance`; the default stays the body as written.
  `docs/api-contract/appearance-fixtures.json` holds invented mails in their adaptive form.
- A mail whose body or stored source is longer than `appearance.max_body_chars` (512 KiB of
  characters by default) is shown in its original colours in the dark theme, so a huge newsletter
  opens quickly.
- Settings > Appearance: *Dark theme also darkens mail* (on by default); off, every mail keeps its
  original colours on white.

### Changed

- The per-message switch is a half-filled circle reading *Show original colours* or *Show in
  dark*, the same icon in both states, with a finger-sized target on touch screens; it works in
  both themes and is shown only for mail the server could adapt. Choices made with the earlier
  switch are not carried over. A mail too costly to adapt says *Can't be shown in dark* where the
  switch would be, and so does one too large to adapt.
- Images in a darkened mail get a faint light halo, so a logo or headline drawn in dark ink on a
  transparent background stays visible; the rule is part of the adaptive body's own stylesheet.
- A mail in the light theme now shows its own page background and text colour.
- Printing prints the open mail alone (subject and messages, across as many pages as it needs) in
  the light theme's colours, and the mail in its original colours. A screen with no mail open
  prints as it is.
- The find bar in the reader takes its own row above the conversation instead of covering the
  message header.

### Fixed

- Text inside one attribute of a message that reads like another attribute stays part of that
  attribute's value, with images blocked and with images loaded: blocking, restoring and the style
  filter work on each start tag's own attributes.
- A message's style rule naming the reader's own container inside `:is()`, `:where()` or another
  pseudo-class's argument is dropped, as one naming it directly already was.
- A reply typed straight after pressing Reply, without clicking into the editor first, replaced
  the quoted original and was sent without it. The reply box now takes focus above the quote.
- With a reply open, keys pressed while focus was on one of its buttons (Show quoted text, Cc/Bcc,
  an attachment's remove), or while the reply box was still opening, ran mail shortcuts: typed
  letters starred or archived the mail or opened a new message. Show quoted text hands focus back to
  the editor, and no mail shortcut runs from inside a composer or while one is opening.
- Editing a contact rewrites only the vCard lines whose value changed. Before, every edit
  re-serialized the whole card, reordering its properties and rewriting the parameters and
  property names other contact apps wrote. A photo is written in the form of the card's own
  vCard version.
- A contact whose street holds two values (vCard 4.0) could not be read.
- The contact list pages by its last row rather than by a row count, so a contact deleted while
  the list is paged through no longer makes the next page skip one.
- Enter on a focused button inside the open conversation (the colour switch, a message header's
  controls) presses it, as Space does, instead of being taken by the mail list. Elsewhere, a sidebar
  folder or toolbar button that kept focus after a click included, Enter still opens the focused
  row.
- A message's CSS value calling `if()` is dropped.
- CSS nested more than a few dozen levels deep in a message is dropped instead of making the
  message fail to open.
- With the System theme, the app follows the device's light or dark switch also after the theme was
  changed in Settings during the same visit, and a change of theme or of the mail colours setting
  reaches the browser's other open tabs without a reload.
- Creating, moving into, deleting or answering an event in a read-only calendar, and creating,
  editing or deleting a contact in a read-only address book, is refused with `400` and writes
  nothing, the way editing an event in one already was. Before, the change was taken and then
  refused by the server, ending as a sync error. The web answer buttons say so for such an event.
- An event imported from an invitation mail carries `source_message_id`, so the event's
  "Open invitation email" link shows; only a mail in the caller's own accounts is named.
- The web calendar asks for each month in the browser's time zone, so an event shortly after
  midnight on the 1st appears in that month, and a live change to it refreshes the month that
  shows it.

## [10.4.1] - 2026-12-22

### Fixed

- A CSS declaration in a message whose property name is escaped or not a plain identifier is
  dropped by the sanitiser.

## [10.4.0] - 2026-12-15

### Fixed

- Not spam on a message in Junk files it back to the inbox even when no verdict was ever
  recorded for it, which is the case for everything the provider's own filter put in Junk. A
  message outside Junk is left where it is and the answer says `applied: false` instead of
  claiming a move.
- On wide screens a waiting-card notification is no longer raised for the chat that is open in the
  assistant panel.
- The assistant's provider notice shows again when the instance switches to another provider
  (`AssistantState.provider_notice_pending`; the acknowledged provider is the user setting
  `assistant.provider_notice_acknowledged_provider`).
- A personal assistant key containing whitespace or a control character is refused like any other
  refused key instead of being saved unchecked, and checking keys with the provider is limited per
  person (`assistant.own_key_checks_per_minute`, answered `429`).
- Assistant chips of a calendar event or contact that came back from a tombstone are no longer
  marked missing.
- A new-mail alert of mail moved in another client stays until the move's second half has synced
  (`alerts.no_live_copy_grace_seconds`), and an alert whose message row was purged resolves
  instead of counting in the badge for good.
- The euro figure of an OpenAI or compatible provider no longer reads unknown because the
  response names a dated snapshot of the model; prices for `gpt-6.2-sol`, `gpt-6.1-terra` and
  `gpt-6-luna` are in `model_prices`.
- Embeddings skipped for failing get a fresh set of retries after a week
  (`semantic.failed_retry_skipped_revive_seconds`).
- The setting comment for the assistant provider says `openai` uses the Responses API.

## [10.3.0] - 2026-12-14

### Added

- On wide screens the assistant opens as a panel docked on the right beside the mail (or any
  page), with the open mail as context when it is started from the mail. The panel remembers
  whether it was open; the Assistant page and the phone layout are unchanged.
- A notification when an assistant chat waits for an answer (a card, or going on after the step
  limit), on the System channel, opening the chat; it clears once the chat no longer waits, and a
  device already showing the chat leaves it out. Alert kind `assistant_waiting`.
- A person can store their own Anthropic key for the assistant (`PUT`/`DELETE
  /api/me/assistant-key`, Settings, Assistant): checked with Anthropic first, stored encrypted,
  never returned. Their chats are billed to it and no allowance applies; a refusal of it is told
  to them in the chat.
- What the assistant cost this month in euros, beside the allowance in Settings and in the
  admin's per-person view, priced from the new `model_prices` config section.
- The assistant runs on OpenAI (Responses API) or any OpenAI-compatible server (Chat Completions
  at `assistant.base_url`) beside Anthropic, chosen by `assistant.provider`; chats, setup chats,
  tool calls and summaries work on each, and an existing chat carries on when the provider
  changes. Web lookup stays Anthropic's. On these providers a person's own Anthropic key is kept
  but not used (`AssistantKeyStatus.applies` false, `PUT /api/me/assistant-key` answers `409
  own_key_not_used`) and the allowance applies.

### Changed

- A failed embedding is put back in the queue by itself, after a wait that doubles from 15 minutes
  up to a day, and is skipped once it keeps failing, with its last error as the reason. Admin >
  Processing counts skipped apart from failed, so a mail that cannot be embedded stops showing as
  a failure. Fill missing now also revives failed and skipped embeddings.
- A provider outage longer than a few minutes no longer leaves embeddings failed for good: the
  quick retries ran out within about three minutes, and nothing tried those messages again.

### Fixed

- Assistant chips of an event or contact deleted in another app turn missing, as when it is deleted
  here.
- A new-mail alert whose mail was deleted or moved away unread, with no copy left, resolves
  instead of counting in the badge for good.
- Every account that has addresses of its own but not the one it signs in with gets that address
  as a sending address (from the outgoing sign-in name where that is an address), so the From menu
  of the web and the apps offers it; the default address is unchanged.
- Acknowledging a failed write sends the owner's phones the silent badge update, so their badge
  drops without opening the app.

## [10.2.0] - 2026-12-12

### Added

- The assistant sets a new mail account up in the same turn as its sign-in, without asking: an
  icon, the name mail goes out under, a folder for each of the Archive, Junk and Trash buttons
  (an Archive label on Gmail) and the account's folders in the person's unified views (Inbox, Sent
  and Archive views for a first account, and All Mail on Gmail). It asks only when the views do
  not map or two folders could be the same thing.
- Assistant tools to change an account's name, icon and switches, its sending addresses and the
  name on them, and a folder's role, visibility, name, AI switch and real-time updates; a folder
  can be created as the Archive, and a unified view created with its folders or given several at
  once. Each change has Undo. Making a folder the Trash or Junk always waits for a yes, and once
  the assistant has read something someone else wrote, so does any of these changes.

### Changed

- The mail screen of a person with no mail account asks for their email address and starts the
  assistant's setup chat from it, in place of a button to Settings. Where the assistant cannot set
  up accounts, the same screen shows the by-hand form.
- All Mail is no longer an account's Archive. A folder the server flags as holding every mail
  (Gmail's All Mail) keeps that role and its own name, never runs the AI, and is neither kept read
  nor swept to the glacier; the upgrade takes the Archive role off every such folder. The Archive
  button files into the account's Archive folder, and into All Mail only while there is none.
  Before this, new Gmail mail could be marked read the moment its All Mail copy synced.
- A folder role belongs to one folder per account: giving it to a folder (`special_use_override`
  on `PATCH /folders/{id}/prefs`) takes it from the folder that had it, `none` takes a role away
  even where the server flags it, and an unknown role is a `422` rather than a server error. Every
  button, rule, sweep and the pipeline resolve a role to the same folder, explicit before
  server-flagged before a well-known name, the oldest on a tie.
- A new Gmail account hides Starred, Important and the `[Gmail]` folder, and shows them under
  their own names when made visible again.
- Every mail account is created with a sending address: its sign-in address, under the name the
  owner's other addresses use (else the owner's name, where it is a person's). Mail goes out with
  the address's name on the From line, for every account.
- A mail setup chat opens with the steps on the provider's side as a short numbered list (for
  Gmail: open the link, switch on 2-Step Verification if Google asks, name and create the app
  password, copy it, paste it here and Save) and what happens after, before the key field.
- The assistant's folder list names the role the app shows (Gmail's All Mail was listed as having
  no Archive while every client showed it as one), which folder each button files into, and
  whether a folder is hidden or out of the AI; its account list carries each account's icon,
  address and switches, its view list each folder's name, account and role. Receipts of view
  changes name the folder and view.
- The assistant never writes down what its tools cannot do as a note about the person, and does
  not guess where in the app something might be done.

### Fixed

- A folder is found by a well-known name (Archive, Junk, Trash) only at the top level or directly
  under INBOX, so a label such as "Projects/Archive" never becomes the Archive whose mail is kept
  read. A folder losing a role never falls back onto one another folder holds, so an account
  never has two Trash or Junk folders for retention to empty.
- `POST /identities` for an address the account already has answers with that identity instead
  of a conflict.
- Undo send reopens the composer on the address the mail was going out from.
- An account the assistant adds is within its reach for the rest of the chat's turn: setting it
  up right after the sign-in, and pointing at it, no longer fails.
- A secret's value loses a line break or space at either end before it is stored (`PUT
  .../secrets/{name}`, `secrets` of `POST /assistant/chats`); a value of only whitespace is
  refused. A Google app password pasted with Google's spaces goes to Google's servers without
  them.

## [10.1.0] - 2026-12-11

### Added

- The assistant keeps notes of its own, beside the person's: when asked to remember something, or
  when something went well or badly that will help next time. They are a second part of the notes
  page (`assistant_body` on `GET`/`PUT /api/assistant/notes`), each line a receipt row with Undo,
  written at once with "Ask before changes" off and after a yes with it on. Once the assistant has
  read a mail, a web page, an event, a contact or an order since the person's last message, a
  note waits for a yes whatever the switch says. The model reads them quoted under their own
  heading, never as the person's instructions. A `PUT` keeps either part it leaves out, so saving
  one never overwrites the other.
- A setup chat opened without a message starts at once: "Add account" is one request with the
  address alone (`setup_mail`), or the person's own words for calendars and contacts
  (`setup_dav` without `url`). The assistant says what the provider needs and asks for the
  password in a key field; server names and sign-in names are settled in the chat.
- A password typed into the message field while a key field is open is kept as that secret, never
  sent to the model, with a `secret_in_message` notice whose `not_password` action takes it back.
  Server addresses with a port or a path and lowercase sign-in names are left messages, as is
  anything typed after the assistant asked a question below the key field. A password a server refused at sign-in is
  dropped and shown as `refused`.
- Receipt rows carry the `call_id` of the call that made them, and a failed activity step says
  why in `error`.
- An admin alert `encryption_key_missing` when the server starts without an encryption key, once
  each time the key goes missing.
- Undo for a contact the assistant changed.
- A reopened draft can keep its inline images: `GET /messages/{id}/quote?keep_inline_images=true`
  keeps the cid: images that name the message's own attachments, also when the mirrored draft
  holds them as embedded `data:` images, and an attachment in the message detail carries its
  `content_id`.
- "Select all" in a list grouped by conversation can leave out a whole conversation:
  `exclude_thread_ids` in a bulk action's `scope`.
- The web app shows what the server added to the assistant: the notes page has the assistant's own
  notes in a field of their own beside the person's, a failed step says why, a password the server
  refused shows as such with a field for a new value, and a reopened draft comes back with its
  inline images. Unticking a row of a conversation-grouped list after "Select all" leaves the
  whole conversation out, and the row itself by id should the conversation merge meanwhile.

### Changed

- Adding an account in the web app starts from the mail address alone, or from a few words about a
  calendar and contacts server, and opens the chat in which the assistant asks for the password;
  the form no longer has password fields.
- A receipt folds the rows of one call into one line, and two calls that say the same thing stay
  two lines.
- A link in the assistant's text or a link chip shows the host and as much of the path and query as
  tells two links to one site apart.

- Deleting a unified view and having an order's title and summary written anew always wait for
  a yes.
- An event or contact deleted for good turns its chips in the person's chats `missing`.
- The rule warning that a proposal misses the mail a chat was opened on also applies to chats
  opened on a mail with another wish than a rule.
- Calendar activity lines name a month in words, and a chat's summary speaks to the person as
  "you".
- A non-admin's write of their own orders settings is no longer refused over the instance's model
  settings.
- Removing a mail from an order always answers `200` with `{"order": ...}`, the order being `null`
  when that was its last mail and the order is gone, instead of an empty `204` in that case.

### Fixed

- A refused key in an assistant chat no longer reads "entered just now", and the Save button of an
  open key field stays inside the secrets popover.

## [10.0.0] - 2026-12-11

### Added

- An assistant inside MailVerdict: chats kept on the server in which a model searches, reads,
  files, drafts and sends mail and changes calendars, contacts, tickets and rules -- the person's
  own, through the same access checks as everything else. The work runs on the server, so a chat
  goes on with no app open and continues on any device. What it looked at is one line; each change
  is a receipt row written from the call itself, with Undo for moves, flags, tags, what it created
  and rule changes. Sending, inviting, answering an invitation, deleting an event, a contact or an
  order, giving a contact an email address, changing the rules, adding to the assistant's notes
  and the calls of one answer changing more than 20 things of a kind together always wait for a
  yes, each on a card of its own; with "Ask before changes" on, every change does. A send preview
  warns about a recipient the person never wrote to and has in no contact; a contact the assistant
  added or changed never counts, and the assistant does not move mail into Sent or Drafts. A new event's card shows its location, description and repeat. A yes is carried
  out at once, while other cards of the same step may still wait. Stop, also pressed while an
  approved change is being made, ends the run after that change; its cards still open close and
  take no later answer, as do those of a run that failed. A waiting card can be answered
  from any device, the first answer wins, and it expires after a day. A run pauses after 25 model
  calls and asks whether to go on. Long chats are summarised for the model past 100,000 tokens or
  on request, with a divider in the transcript. It runs on Anthropic's API (`assistant.provider`),
  and can search the web when an administrator allows it.
- The API behind it under `/api/assistant`: chats, the items of a chat's transcript, answering
  and undoing them, per-chat secrets and attachments, a user's notes, and per-user allowances for
  admins. Five `assistant.*` events on the event stream, with their payload schemas in
  `docs/api-contract/sse-payloads.json`.
- The Assistant page: chats listed in the sidebar beside Mail, the open chat with activity lines,
  receipts with Undo, confirmations, send previews, rule proposals and connection tests, and a
  preview column for what a chat points at. `Ctrl+Alt+A` opens it, `n` starts a new chat.
- Adding an account in two steps: the address and password, then a chat that finds the servers
  and tests the sign-in to incoming and outgoing mail (or the calendar server) through PostIMAP's
  sign-in probe before anything is created; the card shows each half with the server's own words,
  and a failed test leaves nothing behind. "Set up by hand" keeps the form. An account in error
  offers "Fix with the assistant", which gives it a new password only once that signed in.
  Passwords typed for it are stored encrypted, used once and forgotten after a day, and never
  reach the model; one goes to a server that is not the address's provider's own, or under its
  domain, or to such a server on an unusual port or without encryption, only after the person
  says yes to that server, and only setup and repair chats can ask for one. A server address that
  is not a plain name is refused, and a repair chat gives a new password only to its own account. Needs PostIMAP 1.13.0; against an older one the assistant says a sign-in cannot be
  tested and adds nothing.
  It needs the server's encryption key: without one the assistant's state says so
  (`setup_unavailable`, naming the setting to an admin) and adding an account opens on the form.
- Settings → Assistant: this month's allowance, Ask before changes, technical details, and the
  notes the assistant keeps about you. Admin → Users: per person the assistant on or off, a
  monthly allowance and this month's use; the web lookup switch.
- The assistant proposes rule changes as a card with each rule as a sentence, a test against the
  last 100 mails and warnings (permanent deletion, webhook, notification, too broad); the rule
  sentence is also produced by the server.
- A webhook rule's sentence on the Rules page, and the warning on a proposal, name the host the
  webhook posts to.
- When the provider refuses the assistant's key or model, an admin's chat shows the provider's
  reason with anything key-shaped taken out; other users see that the assistant cannot answer
  right now.
- Token usage of the assistant is recorded per user (`llm_usage.user_id`, purposes
  `assistant.chat` and `assistant.setup`); a setup chat does not count against the allowance
  until its account is added, for at most `assistant.setup_exempt_runs_per_day` runs per user a
  day.
- `assistant` settings: `ask_before_changes`, `show_technical_details` and
  `provider_notice_acknowledged` per user, and for admins the step limit, the summarising
  threshold, the bulk threshold, how long a confirmation and a secret are kept, the default
  monthly allowance, the free setup runs a day and the web lookup switch. An `assistant` config section for how many runs a
  server works on, their lease, and the size and types of a chat attachment.

### Changed

- "Add rule" in the reader and "Describe a rule" on the Rules page open a chat; "Describe a rule"
  no longer asks for an example mail. The reader gains "Ask the assistant about this mail".
- The `assistant` settings default to Anthropic's `claude-opus-5-5` at effort `medium`, and accept
  only `anthropic` or `fake` as provider.
- `GET /api/settings/assistant` answers a user who is not an admin with their own three keys
  instead of `403`.
- The compose files and the test image run PostIMAP 1.13.0, which can test a sign-in without an
  account.
- The Postgres healthcheck in `compose.yaml` and `compose.dev.yaml` runs every 30s once the
  container is up, and every 2s during its 30s start period (`start_interval`), so the services
  waiting on it still start as soon as it accepts connections.

### Removed

- The rule assistant dialog, and with it `POST /api/pipeline/assistant`; a rule is proposed in an
  assistant chat.

## [9.9.0] - 2026-12-05

### Added

- Recipient suggestions include people you have exchanged mail with who are not in the address
  book, after the contacts and marked as such. Mailing lists, newsletters and no-reply senders are
  left out. The list is built in the background from the mirrored mail, Sent folders first, so a
  large mailbox fills it over a few minutes after the upgrade.
- Recipient chips in the composer can be dragged between To, Cc and Bcc, and copied, cut,
  edited, moved or removed from a right-click menu; Ctrl+C and Ctrl+X work on a clicked chip.
- An event's details open without the editor: description and location with clickable links, a
  join button for video meetings, how the event repeats, the organizer and each guest's answer.
  The invitation card in a mail links its location and offers the same join button.
- Answering an invitation shows the reply that goes to the organizer, with the note, before it is
  sent, and can record the answer without sending anything. The note now also appears in the
  reply's text.
- Repeating events: presets named for the event's day and a custom rule (interval, weekdays,
  monthly by day or nth weekday, ending on a day or after a number of times).

### Changed

- Saving a new event with guests asks first and names who gets the invitation; the notices for
  updating an event name its guests rather than counting them.

### Fixed

- Closing a new event nobody typed into no longer asks whether to discard it; the calendar's
  default reminder no longer counted as an edit.
- A notification for mail read elsewhere is withdrawn on an Android phone using a UnifiedPush helper
  app too, not only on native ones. The server sends it a `read-sync` message naming the alerts to
  withdraw, under the same throttle as the native one. Only a device that registers with
  `read_sync: true` gets it, never a browser.
- Pause all and Resume on the Rules page no longer empty the rule list. `PUT /api/pipeline` keeps
  the current rules when the request carries no `stages`; `"stages": []` still empties them.

## [9.8.1] - 2026-11-30

### Fixed

- Buttons and bands that a mail paints with a table's `bgcolor` attribute show their colour
  again. The attribute was dropped, so a button's white label sat invisible on a white background.

## [9.8.0] - 2026-11-29

### Added

- An account's IMAP user can be changed in the account settings, for a mailbox whose login changed
  while its server stayed the same; sync restarts with the new login. It needs PostIMAP 1.12.0,
  and an older one refuses the change with a message naming the version. The tests run against
  PostIMAP 1.12.0, and the compose files pin it.

## [9.7.1] - 2026-11-27

### Fixed

- A restart no longer produces a burst of database pool timeouts. Every periodic job starts at
  once with the server, and each held a pooled connection for its advisory lock while its own
  work needed another, so a handful of jobs left the pool with nothing for the rest of them, the
  queue workers or the requests until the pool's timeout. The locks now live on connections
  outside the pool.

## [9.7.0] - 2026-11-27

### Changed

- The verdict thumbs are replaced by Not spam (a face with a halo) and Spam (a face with horns):
  the buttons say what the message is instead of asking whether the model was right, which the
  thumbs meant differently in the reader and on the review screen. In the reader they take the
  Junk button's place on a classified message. The review screen's Accept all / Reject all become
  All good / All spam.

## [9.6.0] - 2026-11-27

### Added

- `auth.refused_client_ids`: tokens issued to the listed OIDC clients (`azp`, `client_id` or one
  of their audiences) are refused with `401`, before their subject is looked up. It cuts off
  an app that used to forward its users' tokens, every token it issued at once.

### Fixed

- Requests arriving while the issuer's key set is being fetched (the first concurrent requests after
  a start, or after the issuer rotated its key) wait for that fetch instead of being refused with
  `401`.

## [9.5.0] - 2026-11-26

### Added

- Scoped access keys: a token subject can be attached to a user as a key limited to
  `calendar:read`, `calendar:write`, `contacts:read` and `contacts:write`, optionally with writes confined to chosen calendars
  or address books. A key reaches only the routes and MCP tools its scopes open
  (`docs/access-matrix.md`, generated from the running app and checked by a test), is never admin,
  has no access to mail, and cannot cause scheduling mail: creating an event with attendees, or
  editing or deleting one that has attendees, is refused. A request outside its
  scopes is `403` `scope_required`. Admins list, attach, change and remove keys through
  `GET /api/admin/access-keys`, `POST` and `PATCH /api/admin/users/{id}/subjects`; attaching, changing and
  removing a key is recorded in an audit trail, and `GET /api/me` and `GET /api/me/access-keys` show what a sign-in
  may do. Existing subjects keep full access.
- Access keys in the web app: Administration > Access keys lists every key with what it may do in
  plain words, marks full access in red, and lets an admin attach a machine user as a limited or
  full key, change what it may do (calendars and contacts, each none, read, or read and change,
  with changes optionally confined to chosen calendars or address books), rename it and revoke
  it. Full access is chosen on purpose: a new key starts limited with nothing allowed. Signed-in
  devices shows a person's own keys, read-only apart from signing one out. The lists update when a
  key is attached, changed or removed elsewhere.
- A refused access key request is written to the key's audit trail and raises an
  `access_key_refused` alert for the key's user, at most once per key and day; signing a key out is
  recorded too.
- A scoped access key's refusal record and alert name the request by the route table entry it
  matched or a tool by its name, never by text the caller chose, and are cut at 200 characters.
  Giving a key a write scope it did not hold needs its write limit named in the same request
  (`calendar_limit_required`, `addressbook_limit_required`; `null` means every collection), a key
  is refused any event that has attendees on any occurrence, and the downgrade of revision 0058
  refuses while scoped keys exist instead of leaving them behind as full credentials. A key cannot
  create an event with the `uid` of one it can see in another calendar (`409` `uid_in_use`).
- A change to an access key takes effect at once even for a request already reading the old grant;
  FastMCP is pinned below the next major release, since the key's tool gate depends on its hooks.
- Creating an event with a client-supplied `uid` is idempotent per calendar: the same `uid` again
  returns the event already there (`200` instead of `201`) instead of creating a second one. The
  `create_event` MCP tool takes the same `uid`.

## [9.4.1] - 2026-11-24

### Fixed

- Undoing the archive, trash or move of the last message in a list shows it again at once,
  instead of only after a reload: a list refresh that reaches the end of the folder keeps every
  row it read.
- A mail list too short to scroll loads its next page by itself, instead of stopping at the rows
  it had until the reader reloads.

## [9.4.0] - 2026-11-23

### Added

- An optional fallback embeddings endpoint: `semantic.fallback_base_url` and `semantic.fallback_model`
  name a second OpenAI-compatible server serving the same model, with its own write-only key
  (`embedding_fallback_api_key`, or `EMBEDDING_FALLBACK_API_KEY`). It answers when the configured
  provider fails, for stored messages and for search, and is off while any of the three is unset.

## [9.3.2] - 2026-11-22

### Fixed

- Pressing Enter in the header's search field while already on the search page replaces the
  page's query, instead of leaving the search below it unchanged.

## [9.3.1] - 2026-11-20

### Fixed

- Reply and reply-all on a message you sent yourself go to the people you sent it to, not back to
  your own address. Mail from anyone else is answered as before.

## [9.3.0] - 2026-11-16

### Added

- *Show total message counts* (Settings → Mail, `mail.show_folder_totals`, off by default): folders
  and unified views show their total number of messages, dimmed, beside the unread count.

### Fixed

- An event bound to another time zone shows that zone's own time under its start and end
  ("12:00 in Los Angeles") rather than a bare zone name that read as the zone of the time above it.
- Calendar dates, invitation cards and contact birthdays read day-first like every other date.

## [9.2.0] - 2026-11-15

### Added

- A webhook header can reference a stored OAuth2 client as `{{oauth:NAME}}`: the secret holds the
  client's credentials as JSON, and the delivery fetches an access token with the client-credentials
  grant, so a receiver that only takes short-lived tokens keeps working with no one re-entering a
  value. `webhooks.token_refresh_margin_seconds` sets how long before expiry a token is fetched
  again.

## [9.1.0] - 2026-11-14

### Added

- `POST /api/me/sign-ins/current/revoke` signs out the phone or browser making the request, for a
  phone app to call at sign-out while it still holds its token.
- `push.webpush_timeout_seconds` bounds a Web Push send, and `extraction.child_start_timeout_seconds`
  the start of a new attachment-reading child.

### Fixed

- Revoking a sign-in (one device, signing a person out everywhere, removing a subject) deletes the
  push subscriptions registered under it, so a phone signed out remotely stops receiving
  notifications. A subscription records the sign-in that registered or last refreshed it; a
  phone's daily refresh records it for devices registered before.
- A Web Push send gives up after `push.webpush_timeout_seconds`; it had no timeout at all.
- The first attachment read by a new extraction child no longer fails as a timeout when the child
  takes longer to start than the document's budget: the child starts under a budget of its own.
- The browser test seeds give every account they write an owner.

### Fixed

- The README, features and architecture notes describe the Android app and both of its
  notification paths: Firebase Cloud Messaging through the push relay on phones with Google Play
  services, and Web Push to a UnifiedPush helper app on phones without.

## [9.0.1] - 2026-11-14

### Fixed

- A Web Push endpoint on a loopback, private, link-local or other non-public address is refused
  at registration (`400`), and a send never connects to such an address, whatever the endpoint's
  name resolves to by then.
- A push that cannot connect at all (an unreachable or refused endpoint) is a failed send: the
  test route answers the documented `502` instead of `500`, and the device is marked failed.

## [9.0.0] - 2026-11-14

### Added

- Every signed-in phone, a person's browsers and every machine client (an agent's or script's own
  token) are listed, with the name a phone sends in `X-Device-Name` and when each was first and
  last seen. Anyone revokes their own (`GET /api/me/sign-ins`, `POST /api/me/sign-ins/{id}/revoke`);
  an admin revokes any one (`GET /api/admin/sign-ins`, `POST /api/admin/sign-ins/{id}/revoke`) and
  signs a person out everywhere (`POST /api/admin/users/{id}/sign-out`). A revoked sign-in gets
  `401` `device_revoked` and its open event stream ends. A phone is told apart by the Zitadel
  session in its access token's `jti` (`auth.native_sign_in_handle`); a native token without one
  is refused with `401` `device_unrecognised`.
- An admin adds and removes a user's token subjects (`POST /api/admin/users/{id}/subjects`,
  `DELETE /api/admin/users/{id}/subjects/{subject}`), the owner's included.
- *Settings → Signed-in devices* lists one's own phones, browsers and access keys, each with a
  sign-out. *Admin → Users* shows a person's sign-ins and sign-in subjects, adds and removes
  subjects and signs a person out everywhere; *Admin → Access keys* lists every machine client.
  A browser that was signed out says so instead of reporting the server unreachable.
- `auth.app_client_ids` names other apps whose users' tokens reach this server through them (a
  companion app forwarding its own user's token): their tokens are listed and revoked as phone
  sign-ins, by their Zitadel session.
- An admin removes a user completely (`DELETE /api/admin/users/{id}`, *Admin → Users → Remove
  user…*): their mail and DAV accounts are deleted from MailVerdict as deleting each one does, then
  their orders, files, rules, views, settings, alerts, push devices, sign-ins and subjects, and the
  user. Nothing changes on any mail or DAV server.
- A mail or DAV account without an owner raises an `account_unowned` alert for the admins, once,
  dismissed when the account gets an owner; such an account's mail is otherwise skipped silently.

### Changed

- **Breaking:** a token issued for longer than `auth.max_token_lifetime_seconds` (default one day)
  is refused, and every token must carry `iat`. A deployment still using longer-lived tokens sets
  the ceiling to their lifetime until they are replaced.
- **Breaking:** a phone's push subscription has `transport` `native` instead of `apns` (existing
  rows are converted), since iPhone and Android register the same way; `push.apns_relay_urls` is
  now `push.relay_urls`.
- **Breaking:** `auth.owner_subjects` is linked to the owner only while the owner has no subject
  at all, on a new instance. After that the owner's subjects are ordinary entries an admin removes
  like anyone's, and a removed one is no longer let in from configuration.

### Fixed

- The chart README names the oauth2-proxy flag that works behind ForwardAuth
  (`--set-authorization-header`), and the chart's ingress comments and install notes describe the
  token every request needs instead of an application with no authentication.
- The README and *Admin → Users* say plainly that no admin screen shows anyone's mail, that an
  admin can give any account to themselves, and that whoever runs the server can technically
  reach the mail it stores: MailVerdict is not end-to-end encrypted. Admin → Users no longer
  claims admins cannot read anyone's mail.

## [8.0.0] - 2026-11-14

### Added

- Gmail and iCloud presets in the add-account form: servers filled in, a link to each provider's
  app-password instructions, the address and app password as the only fields. Google Workspace
  accounts are stated as unsupported (OAuth only). Setup in the README.
- A folder can be switched out of classification and the semantic index
  (`folder_prefs.pipeline_enabled`, `PATCH /folders/{id}/prefs`, a sparkle beside each folder in
  Folder Order & Visibility). A Gmail account's label folders, Starred and Important start
  switched off, and a folder the server marks as holding all mail (Gmail's All Mail) becomes the
  Archive; accounts already mirrored are set up by the migration. Mail present in several folders is
  classified through the copy in a folder that runs the AI, even when its embedding was written for
  another copy.
- Orders and tickets belong to one user. Mail only joins an order of the account's owner, so two
  people's mail about the same purchase makes two entries; entries, files, the catch-up and the
  automatic close are each user's own, with the user's own filter patterns, language and closing
  days. Giving an account to another user moves the entries made of only its mail to them.
- Users. MailVerdict validates an OpenID Connect token on every request to `/api` and `/mcp`
  against the issuer configured under `auth:`, and refuses to start without one. A new subject
  becomes an ordinary user on first sign-in (`auth.auto_provision`); `auth.owner_subjects` name
  the owner, who is always admin and owns every account that existed before there were users.
- `GET /api/me` (who the token signs in as) and `GET /api/auth/config` (how a native app starts a
  sign-in, answered without a token).
- `/api/admin` for admins: list, add, rename, promote and disable users, and give a mail or DAV
  account to another user. Nothing there returns mail, events or contacts.
- Every mail and DAV account belongs to the user who added it. Two users may give an account the
  same name.
- DAV accounts, calendars, events, invitations, address books and contacts are per user: every
  list shows only the caller's own, a calendar, event or contact of someone else answers `403`, and
  a calendar can only be linked to the caller's own identities. An invitation is imported on behalf
  of the owner of the mailbox it arrived in and never lands in another user's calendar.
- `scripts/devstack.py --as owner|second` runs its own token issuer and acts as the chosen user.
- The web UI asks `/api/me` who is signed in before it renders: the Admin entry (models,
  providers and keys, processing, secrets, system) is for admins, and `AdminOnly` explains an
  admin page to anyone else.
  A 401, or a 403 that is not JSON (the auth proxy refusing the token), reloads the page into the
  sign-in.
- Everything the web UI keeps in the browser -- query cache, queued mail actions, compose
  recovery, search and view preferences, shortcut bindings, the push subscription id -- is
  stored per user, so two people on one browser never see or replay each other's state. Entries
  from before this are discarded on first load, and another user's cached data is removed.
- Settings are either the instance's or each user's own. The `mail` and `calendar` categories,
  `outbox.undo_send_seconds`, `orders.language`, `orders.filter` and `orders.auto_close_*` are
  per user, and the account order is a per-user setting (`mail.account_order`) that only names the
  user's own accounts; the models, providers, queues and retry mechanics stay the instance's.
  `GET /api/settings/schema` lists every key with its scope and type.
- Mail is per user. Accounts, folders, messages, threads, attachments, drafts and sends, verdicts,
  the spam review, pipeline runs, identities, image exceptions and sync notifications show only
  the caller's own: a list names nothing else, and a path naming an account, message or folder of
  someone else's answers `403`. A conversation delivered to two users' accounts is two threads,
  and the stats cover the caller's accounts alone.
- Every user has their own rules (spam classification, filing rules, order bundling), edited
  through `/api/pipeline` and run only on mail of their own accounts. A user without any starts
  from a template: classify, move spam to Junk and mark it read, bundle orders. A rule may name
  only the author's own accounts, and only an admin may write a webhook. `GET
  /api/admin/pipeline/overview` shows an admin each user's rules as counts.

- Search, semantic search, unified views and the assistant (MCP) tools are per user. Text and
  meaning search read only the caller's accounts (a named account, folder or cursor of someone
  else's finds nothing); every MCP tool acts for the caller of its request and answers a mail,
  folder or account of someone else's with `forbidden`; a unified view belongs to the user who
  made it, two users may each have one of the same name, and a folder only joins views of the
  user who owns its account. Giving an account to another user takes its folders out of the
  previous owner's views.

- Rules page (`/rules`, `Ctrl+Alt+0`) for every user: their rules grouped by purpose with a
  sentence each, per-account spam and orders switches, a filter, reordering by drag or menu,
  test with a recent mail, history, pause all, and a form editor for conditions and actions with
  "Edit as JSON" as the advanced view. "Describe a rule" opens the rule assistant from the page,
  and its proposals show each rule as a sentence above the diff.
- Admin → Users: people with role, accounts by name and last seen; make or remove admin, disable
  or enable sign-in, rename, pre-create a user, and reassign a mail or calendar account.

### Changed

- Alerts, the badge, push devices and the live event stream are per user. Each person lists,
  counts, looks up and dismisses only the alerts of their own accounts; an alert follows its
  account when an admin gives it to someone else, and an AI provider outage is an alert for
  admins only. A push device belongs to whoever registered it last, is pushed only that user's
  alerts, and carries that user's badge; a device of someone else's is `403`. `GET /api/events`
  carries only the caller's own events, live and when replaying from `Last-Event-ID`; an open
  stream picks up an account added, deleted or given away without reconnecting, and
  `?account_id=` naming someone else's account narrows to none. How long a new-mail alert waits
  for the rules (`mail.notify_wait_seconds`) is the account owner's own setting.
- Native pushes name the app they are for (`push.relay_app`, `mailverdict`), as the shared push
  relay at `https://push.frederikberg.net` requires; `push.apns_relay_urls` lists it beside the
  previous address, which reaches the same relay.
- Admin → Processing shows the queues as compact tiles (pause, worker count and circuit reset in a
  menu), the admin's own failed runs, each user's rule set as counts (failures included), and the
  admin's own live tail; the shared stage list is gone, since every user edits their own rules on
  the Rules page. Failures and the tail wrap on a phone instead of cutting off stage names.
- An `idempotency_key` on a mail action or a send belongs to the user who sent it: two users
  sending the same key act separately, and neither is answered with the other's response. Whether
  mail is marked read when it is filed into Archive or Junk follows the owner of the account,
  also for the background pass that keeps those folders read.
- Settings routes: an admin reads and writes every key (their own values for the user keys), anyone
  else only the user keys, and writing an admin key is `403`. Secrets, webhooks, queues, provider
  status, embedding coverage and backfill and settings import are admin-only.
- Settings is a two-pane layout with one category open at a time (`/settings/appearance`,
  `/mail`, `/views`, `/notifications`, `/calendar`, `/accounts`, `/shortcuts`) instead of one long
  page, and a list of categories as its own screen on a phone. `/accounts` and `/shortcuts` open
  the matching category; `/pipeline` opens Admin → Processing.
- Unified views and the notification folders are chosen with one folder picker (filter, hide system
  folders, collapsible tri-state account groups) instead of a per-folder dropdown for every folder
  and a checkbox for every folder. A view opens in place to pick its folders.
- Mail and calendar settings render as switches and selects with a single save bar per category;
  the notification bell options moved to Settings → Notifications and undo send to Settings → Mail.
- Admin (`/admin/models`, `/providers`, `/processing`, `/secrets`, `/system`) replaces the AI and
  automation section: one Models table with a row per AI task (a model name suggestion list, the
  reasoning efforts the chosen provider accepts, the server address only for a custom provider),
  provider keys with a status dot and a confirmed Clear, the usage export, semantic index coverage
  and the queue tuning under System.
- Requests without a valid bearer token get `401`, a disabled user `403` `user_disabled`. The
  authenticating proxy in front of the web UI must forward the browser's ID token as
  `Authorization: Bearer ...`.
- Migration `0050` creates the users tables and gives every existing account and row to the
  owner. Calendar links are versioned per user, and a unified view's name is unique per user.
- The rule assistant, the pipeline dry runs and the webhook retry and backfill routes work on the
  caller's own rules and accounts; a message on someone else's account is refused with `403`.
- The root application no longer serves its own `/docs` and `/openapi.json`; the API's are at
  `/api/docs` and `/api/openapi.json`, behind the token check.
- An open `GET /api/events` stream ends once its user is disabled, and stops carrying the admin
  key once they are no longer admin: at once when an admin makes the change, and within
  `auth.principal_cache_seconds` otherwise.
- Webhook deliveries are listed and retried per admin: `GET /api/webhooks/deliveries` lists the
  caller's own, retrying another admin's delivery is `403`, and `retry-failed` re-queues only the
  caller's, so one admin's retry never sends another admin's mail to their own URL.
- Migration `0053` makes `user_id` required on push devices, unified views, orders, order files,
  pipeline documents and the idempotency records; a row written without one is first given to
  the owner of its mail's account, or to the instance owner.

## [7.5.1] - 2026-11-11

### Changed

- The image, the chart and the PostIMAP test image default to `ghcr.io/frederikberg/...`, and the
  README, chart metadata and docs link to the `frederikberg` GitHub account. The chart is published
  to `oci://ghcr.io/frederikberg/charts`; earlier chart versions need `image.repository` set to
  keep pulling.

## [7.5.0] - 2026-11-11

### Added

- A keyboard shortcuts page (Settings → Keyboard shortcuts) to rebind, switch off or reset every
  shortcut, kept per browser. Letters follow what is printed on the key on any layout, so `z` is
  the key labelled Z on a German keyboard, and `#`, `!`, `?` and `/` match the character typed.
- `Ctrl+Alt+4` to `Ctrl+Alt+9` jump to orders & tickets, spam review, the search page, accounts,
  the pipeline and settings.
- `Shift+R` replies to the open message, and `j`/`k` step through orders & tickets.
- The `?` cheat sheet shows the shortcuts as bound in this browser, with a link to change them.

### Fixed

- `Ctrl+B` in the composer makes text bold without also hiding the sidebar.
- The calendar's letter shortcuts no longer fire with Ctrl or Cmd held (`Ctrl+D` switched to the
  day view, `Ctrl+A` to the agenda) or from inside a dialog.

## [7.4.5] - 2026-11-10

### Changed

- The section shortcuts are `Ctrl+Alt+1`, `Ctrl+Alt+2` and `Ctrl+Alt+3` (mail, calendar,
  contacts) instead of `Ctrl+Shift+<n>`.

## [7.4.4] - 2026-11-09

### Fixed

- On an iPhone, the app is sized to the visible area above the keyboard and Safari's scroll of
  the page when a field gains focus is undone, so the reply box sits right above the keyboard and
  the header stays in view.

### Changed

- The compose files run PostIMAP 1.11.16, which decodes a message in a charset its MIME library
  cannot handle by detecting the charset instead of reading it as UTF-8, and updates its HTTP
  client (undici) with security fixes.

## [7.4.3] - 2026-11-07

### Security

- Updated the UI's Next.js to 16.4.5, which fixes seven moderate advisories, among them
  GHSA-mfr8-8qww-v76h and GHSA-rhh4-g77r-r9qj (cache disclosure through `use cache`) and
  GHSA-7qx7-33qx-rqx2 (an SVG bypass in image optimization). The UI is a static export without
  `use cache`, image optimization or Edge routes, so the shipped image was not exposed; the fixes
  reach the build toolchain.

### Changed

- UI dependency updates: Tiptap 3.32.3, lucide-react 1.61.0.
- The dev compose file runs Mailpit 1.32.0.

## [7.4.2] - 2026-11-06

### Fixed

- Nudging the month view a week or two up and down no longer stutters on a busy machine: such a
  nudge mounts no rows, and the URL catching up after each pause no longer re-renders the
  sidebar, the header and the rest of the app around the calendar.

## [7.4.1] - 2026-11-06

### Fixed

- A screen no longer crashes after an update on a response saved by the previous version: the
  query cache kept in the browser is discarded when the build changes, and an entry whose data is
  older than a day is no longer carried from one load to the next.

### Changed

- The README is a short overview with screenshots of the app; the full feature list is
  `docs/features.md`.

## [7.4.0] - 2026-11-04

### Changed

- When an image is read by the vision model is a live setting,
  `orders.read_below_confidence`, instead of `extraction.vision_below_confidence` in
  `config/config.yaml`: 100 sends every image large enough to be OCR'd to the model.
- The query instruction an embedding model gets in front of a search is the setting
  `semantic.query_instructions` (model name to text), so a new embedding model needs no code
  change. The Qwen3 embedding model keeps its instruction as the default.
- `usage_export.elasticsearch_url` is empty by default: token usage is pushed only once a
  deployment sets its own Elasticsearch address and stores the key.

## [7.3.0] - 2026-11-04

### Added

- A photo or scan that OCR cannot read (a photographed concert ticket, light print on a dark
  background) is transcribed by a vision model before the order register files it, so it opens
  the right entry instead of being matched on a stray barcode. It is a fourth orders model task,
  `orders.read_*` (provider, model, effort, budget), optional: without a model set, OCR text is
  used as before. When it kicks in is `extraction.vision_below_confidence` in
  `config/config.yaml`.

### Changed

- The log names every file added to the register by hand: what was read from it, which entry it
  joined and why, and warns when an image's OCR read poorly.

## [7.2.0] - 2026-11-03

### Added

- The token usage of every paid model call is recorded: spam verdicts, order matching and
  writing, the rule assistant, embeddings and search queries, each retry included, with provider,
  model and cache reads and writes. Once an Elasticsearch API key is stored
  (`elastic_usage_api_key`, set like a provider key, or on the Settings page), the records are
  pushed to the data stream `logs-llm.usage-default`; `usage_export` in `config/config.yaml` sets
  the destination and how long records are kept. The Settings page and
  `GET /api/settings/providers` show how the push is going.

## [7.1.1] - 2026-11-03

### Fixed

- The iPhone app no longer shows "Connecting…" and "Server unreachable" for minutes after coming
  back to the foreground while mail is loading fine. Every live-update stream now opens with
  enough bytes for iOS to hand it to the app at once.

## [7.1.0] - 2026-10-31

### Added

- A Today button on the ticket timeline.

### Fixed

- On a phone, going back from an order or a contact keeps your place in the list. The ticket
  timeline no longer jumps to today on the way back.

### Changed

- The compose files run PostIMAP 1.11.15, which moves to Node.js 26 and updates its IMAP client
  (imapflow).

## [7.0.0] - 2026-10-31

The order detail's `identifiers` becomes `facts` and `documents` changes shape, so clients of the
orders API update with this release. Migrations 0047 and 0048 run at startup.

### Added

- Orders and tickets carry a kind (`ticket`, `order` or `other`) that the model sets and a person
  can override, an event date range for tickets, and activity timestamps that also cover files.
  `GET /api/orders` takes `kind` and `sort=event` (ordering by the entry's timeline date, paged by
  `before`), and `PATCH /api/orders/{id}` takes `kind`.
- An order's numbers become typed key facts (`facts` in the detail, replacing `identifiers`):
  dates, amounts, places, seats, links and barcodes alongside the order, booking, ticket, invoice
  and tracking numbers. A tracking number with a known carrier carries a server-built tracking link.
- Every AI task uses its own provider and model, so several providers can run side by side:
  spam verdicts (`ai`), embeddings (`semantic`), the new `assistant` category for the rule
  assistant, and the order-matching and order-text calls (`orders.decide_*` and `orders.write_*`).
  Anthropic Claude is selectable for each of them except embeddings; the Settings page gets a
  Providers card with the keys and the health of each task's provider, and a note per task on
  which mail it reads. `GET /api/settings/providers` reports the same.
- A provider that is out of credit (Anthropic) or allowance (Infomaniak) suspends its tasks until
  it answers again instead of failing every job after its retries; a suspended provider is tried
  again every five minutes, one call at a time, and a provider suspended for 30 minutes raises a
  `provider_unavailable` alert (`providers.suspended_alert_after_seconds`). A model's refusal
  fails the job at once.
- The detail's `documents` list what has been read out of each attachment (extraction method, page
  and barcode counts) and links straight to the bytes; schema for files added to an order by hand.
- The orders pipeline reads what a mail attaches: PDFs (scans by OCR), Wallet passes, calendar
  files, e-invoices, HTML and images, and every QR, Aztec or bar code, which becomes a `code` fact
  with an image at `GET /api/orders/{id}/codes/{fact_id}.png`. The text reaches the matching call
  and the number search (a carrier's number that only a PDF names now finds its order) and the
  write call, which also sets the entry's kind, a ticket's event dates and up to twelve typed key
  facts. Rewriting an order written earlier reads its documents first. Documents are read in a
  child process with a time limit, so a document that hangs or crashes the reader cannot affect
  the API. The container image installs Tesseract with German, English and Dutch; its limits are
  the `extraction` section of `config/config.yaml`.
- Files can be added to the orders register by hand: `POST /api/orders/files` takes a file of any
  type, optionally for a chosen entry, and the orders queue reads it and places it in the entry the
  model picks or a new one (never skipped as "not an order"). PDFs, images, Wallet passes, calendar
  files, text, HTML and XML are read; any other file (a Word document, an archive, a HEIC photo)
  is stored and listed with extraction method `none`, and downloads as it came. An entry can consist
  of files alone; `DELETE /api/orders/{id}/files/{file_id}` removes one. A file that could not be
  placed stays listed in the entry it was added to until it is pruned. Limits are the
  `order_files` section of `config/config.yaml`.
- The web Orders & tickets screen shows All, Orders or Tickets with one click, plus Open and
  Favorites toggles that combine with it; the choice is remembered across reloads. Tickets are a
  timeline around a today line (later events above, earlier below) that opens centred on today and
  stays put while entries arrive. The order page lists Key facts instead of Numbers: tracking numbers
  and links open in a new tab, anything else copies on a tap, and a ticket's barcodes show as
  tiles that open a fullscreen white page for scanning. Documents include files added by hand
  (previewed, deleted), "Add file" uploads to the open entry or, from the list header, to whichever
  entry fits; a HEIC photo is converted to JPEG where the browser can decode it and refused with an
  explanation otherwise. An entry's kind can be changed from its menu.
- An evaluation harness for the orders prompts (`scripts/eval_orders.py`, `tests/eval/orders`):
  synthetic known-answer cases for the decide and write calls, a scorer that CI runs offline against
  recorded answers, and the measured comparison of Infomaniak and Claude per task.

### Fixed

- The rule assistant works on Claude: structured requests to Anthropic no longer send JSON-schema
  keywords the Messages API refuses (`maxItems`, string and number limits); the limit moves into
  the field's description.
- An entry whose text cannot be written is listed with a placeholder text instead of staying out of
  every list, and an entry whose rewrite fails stops showing "Updating the summary...".
- A rewrite reads mail that has moved into the glacier (body and attachments), reads a mail's
  non-inline attachments before the twelve-attachment cap applies, reads again a document whose
  read failed (a timeout, say; one over the size limit stays unread), and no attachment is read
  while the task's provider is suspended.
- A Wallet pass carrying a lone UTF-16 surrogate no longer fails its job at the database insert.
- Order mail bodies that are HTML only, or whose plain part is a one-line stub ("your email program
  does not support HTML") or HTML source, are read from the HTML part, with entities decoded, table
  rows as `label | value` and link targets kept.

### Changed

- The prepared order mail body is capped at 12,000 characters: a longer one keeps its first 8,000
  and last 4,000 with an omission marker.
- A subscription is one entry that its renewals join, instead of being left out; transfers between
  people, rent, bank statements and authority notices stay out. The entry's summary may be up to
  2,000 characters.
- `orders.model`, `orders.reasoning_effort` and `orders.max_tokens` are replaced by the
  `decide_*` and `write_*` key groups, and the rule assistant reads its own `assistant` category
  instead of `ai`; the upgrade copies what was stored, so every task keeps the provider, model and
  budget it had. Anthropic reasoning effort is `low` to `max` (the API has no `none`); an order
  call's timeout is 120 seconds and the worker lease 900.
- The orders write prompt never copies a password, PIN or other access credential from a mail into
  the entry, names what each icon is for, accepts a tracking number only when a mail states one, and
  counts e-books, audiobooks, apps and games bought for good as orders. The decide prompt asks for
  the numbers of a new entry as well as of an attached one.
- The write prompt no longer lists a mail's attachments that read as empty text (logos, spacer
  images); a file added by hand is always listed.
- UI dependency updates: Tiptap 3.32.0, lucide-react 1.58.0, shadcn 4.22.0.
- The UI builds on Node.js 26.

## [6.18.2] - 2026-10-24

### Changed

- The server and image run on Python 3.15 (`requires-python` is now `>=3.15`).
- The compose files run PostIMAP 1.11.13, which updates its HTTP client (undici) with security
  fixes and imapflow to 2.4.0.

## [6.18.1] - 2026-10-24

### Changed

- UI dependency updates: Next.js 16.4.3, Base UI 1.9.0, lucide-react 1.54.0.
- The compose files run PostIMAP 1.11.10.

### Security

- Updated the build-time `source-map-js` to 1.2.2, which fixes an event-loop denial of service
  through indexed source-map section offsets. It runs only inside PostCSS during the build and is
  not part of the shipped static UI.

## [6.18.0] - 2026-10-23

### Changed

- The default AI model for a new account is `gpt-6-luna`; OpenAI retires `gpt-5.4-nano` on
  2027-04-01. An account with its own model setting keeps it. `max` is accepted as an OpenAI
  reasoning effort.

## [6.17.3] - 2026-10-22

### Security

- Updated the UI's Next.js to 16.4.2, which fixes GHSA-p3m5-59mp-jv5r (CVE-2026-94482, a denial of
  service through Server Actions) and two remote code execution advisories. The UI is a static
  export without Server Actions, image optimization or `use cache`, so the shipped image was not
  exposed; the fixes reach the build toolchain.

### Changed

- Updated the UI's lucide-react to 1.53.0, virtua to 0.53.6, react-resizable-panels to 4.14.8 and
  TanStack Query to 5.104.5.
- The compose files run PostIMAP 1.11.9.

## [6.17.2] - 2026-10-17

### Changed

- Updated the UI's `pdfjs-dist` to 6.4.299 for attachment previews (fixes a CPU exhaustion when
  auto-sizing PDF text fields) and TanStack Query to 5.104.4.
- The compose files run PostIMAP 1.11.8.

## [6.17.1] - 2026-10-17

### Changed

- Updated the UI's React to 19.3.1, `dompurify` to 3.4.17 (sanitizer hardening), TanStack Query to
  5.104.3 and react-resizable-panels to 4.14.2.
- The development stack runs Mailpit 1.31.6.

## [6.17.0] - 2026-10-13

### Added

- The event stream sends a `ping` event every 15 seconds while idle, in place of the comment
  line. The browser reconnects when the stream has pinged and then goes silent, when the network
  comes back, and when the page returns to view after the stream died or was waiting out a
  retry delay.

### Changed

- A mail action is re-read once instead of twice in the browser: the event announcing its own
  change is recognised and skipped, since re-reading after the server answered already covers it.
  This also removes a flicker when an archive is undone at once.

## [6.16.0] - 2026-10-13

### Added

- Add rule keeps the instruction on screen after an answer, editable, with Run again: a new,
  independent request with whatever the instruction says now, after a proposal, an answer without
  one, an error, or a rule change that came in meanwhile.

### Changed

- The mail view runs about half as much script while it is being used. Every mail action
  passes through several states, and each of them re-rendered the sidebar with every folder row and
  its menu, every visible mail row, the notification bell and the compose dialog. The folder counts
  and the folder delete guard now follow only the part of the action ledger they show, mail and
  folder rows re-render only when their own row changes, and the hooks that put projected data over
  a query result no longer subscribe their components to its fetch state, which re-rendered them
  twice per refetch. The ledger's delayed redraw for the pending marker is skipped once the action
  has been answered.

### Fixed

- `scripts/devstack.py --large` seeds again: the large mail seeder logs in to the test mail server
  over STARTTLS, which it requires.

## [6.15.2] - 2026-10-12

### Changed

- `search.prune_superseded_models` is on by default: once a cutover has completed, the embedding
  reconcile pass deletes the vectors of every model that is neither the active nor the target one,
  2,000 rows per statement. Switching back to a deleted model means embedding every message again.
- The architecture notes say how a provider outage plays out: the queues suspend and resume when
  the provider answers again, and the provider and model change only when the operator decides.

## [6.15.1] - 2026-10-12

### Fixed

- A failed semantic search no longer blanks the web search results: for any error, not only
  `503`, the text matches stay on screen and the error is shown beside them.
- Embedding rows that lack `received_at` although their message has a date (written by a build
  that did not set it, between the 6.15.0 migration and the new build starting) are filled in on
  the embedding queue's next sweep; without it they would never match a time window.
- The slider axis writes month and year at its first tick and at each January ("Jan 2026"), like
  the other clients.

### Changed

- The exact ranking path is ordered by the similarity expression instead of the distance itself
  and no longer switches off index scans, so a narrow time window can nest its loop through the
  join-hint btree.
- The unused `(account_id, received_at)` btree on `message_embeddings` is dropped (migration
  `0046`); the others added in 6.15.0 are used.
- The releasing notes say that a migration makes rolling back to the previous image one-way.

## [6.15.0] - 2026-10-12

### Changed

- Semantic search answers in a fraction of a second once the query is embedded. Vectors are stored
  as `halfvec(1536)`, half the size, and each embedding row carries its message's `received_at`.
  The search counts the messages in its scope first: a scope of up to `search.exact_scan_max_rows`
  messages is ranked exactly over just those messages' vectors; a wider one asks the HNSW index,
  with the time window and account applied inside the index scan, and checks the facts that can
  change on the candidates. The index is now actually used: the planner settings that make it
  choose the HNSW index are applied to the query and a test asserts the plan. `search.use_hnsw_index`
  and `search.exact_scan_row_ceiling` are replaced by `search.exact_scan_max_rows`.
- The upgrade rewrites `message_embeddings` (a migration that takes the table exclusively for a few
  seconds, then builds the new index without blocking writes) and adds `received_at`. Run it while
  nothing is being embedded; downgrading restores `vector(1536)`.
- Search result rows, semantic and full-text, are loaded through a narrow projection without bodies
  or raw source, and full-text candidates no longer carry them through the union.
- Queries to models that have one are embedded with the model's query instruction (the Qwen3
  embedding model, with a one-line task description in front of the query), which separates
  topics better; stored messages are embedded as before.
- A search no longer waits out a rate-limited embedding call: it retries once after a second, and
  a second rate limit, a provider error or a timeout answers `503` with the detail
  `semantic_unavailable`. `search.query_timeout_seconds` and `search.query_rate_limit_retry_seconds`
  set the two waits.
- The MCP tool `semantic_search_mail` takes `received_after` and `received_before` and goes through
  the same function as the endpoint.
- In semantic mode the web search shows the text matches at once, muted, under "Searching by
  meaning…", and replaces them with the tiered list when it arrives; on `503` it keeps the text
  matches and says semantic search is unavailable right now. Typing waits 300 ms before searching.

### Added

- `search.prune_superseded_models` (off): deletes the embeddings of models that are neither the
  active nor the target one once a cutover has completed. They are never read by search or
  neighbour hints, and make up about half of the table and its index.

## [6.14.2] - 2026-10-12

### Changed

- Semantic search is faster. It ranks messages by id and score alone and loads full rows only for
  the ones that end up in a tier, where it used to carry every message body through the ranking.
  It also asks the table's HNSW index for the nearest vectors and checks just those against the
  scope, instead of reading every vector of the model; a scope narrow enough to leave too few of
  them (a short time window, one folder) is answered by the exact scan. `search.use_hnsw_index`
  in `config.yaml` turns the index path off.

## [6.14.1] - 2026-10-12

### Changed

- Semantic search keeps the embedding vector of recent queries in memory (`search.query_cache_size`
  in `config.yaml`, least recently used out first), so changing the time window, toggling
  semantic search or coming back to the page no longer waits on the embedding provider again.
  Queries differing only in case or spacing share one entry. The MCP tool `semantic_search_mail`
  uses the same cache.
- The time slider's axis marks every month and labels as many as fit the width: January shows the
  year, and a phone shows fewer month names instead of running them together.

## [6.14.0] - 2026-10-12

### Changed

- Semantic search has no strictness control or sort toggle any more: results come in two groups,
  the likely hits first and then a "Less likely" group, each newest first, and a query always
  shows its best hits. The API reports `tier` (1 or 2) on each semantic result in place of
  `similarity`, drops `strictness`, `sort` and `min_similarity_applied`, and looks at the 400
  nearest messages instead of 200. The `semantic.default_strictness` setting is removed. The MCP
  tool `semantic_search_mail` returns `tier` instead of `similarity`.
- Full-text search always ranks by field tier, then newest first; the `sort` parameter and the
  "Newest first" toggle are removed.
- The search page's date-range slider is replaced by a clock button with presets (today, since
  yesterday, last 7 days, last 30 days), a slider over the last 52 weeks and a custom range of
  days.

### Removed

- `GET /api/search/date-bounds`, which only fed the old date-range slider.

## [6.13.0] - 2026-10-11

### Changed

- Add Rule shows a proposed rule change as a diff: removed lines red, added lines green, the
  changed characters inside a line marked, and long unchanged stretches folded away. The API
  carries it as `diff` on each rule change.
- An opened message shows its envelope sender only when it differs from the From address.

### Added

- Clicking a row in Spam review opens the message.

## [6.12.0] - 2026-10-11

### Added

- Spam review shows the sender's address next to the display name, and the envelope sender
  (Return-Path) when it differs from the From address. An opened message's verdict line shows
  its envelope sender. Both are in the API as `envelope_sender`.

### Changed

- The compose files run PostIMAP 1.11.7.

## [6.11.2] - 2026-10-10

### Changed

- Updated SQLAlchemy to 2.1 and jotai to v3.
- The compose files run PostIMAP 1.11.6 and Radicale 3.8.3.0.

## [6.11.1] - 2026-10-08

### Security

- Updated `next` to 16.3.8, a security release.

## [6.11.0] - 2026-10-08

### Added

- The reading pane has a "Copy link to this message" control; the link opens that message wherever it has been filed since.

### Changed

- The reading pane's tool icons read Find, Star, Add rule, Copy link, Download.

### Fixed

- Creating an event by dragging in the week or day view opens on the calendar the last new event went to, the same as New event, instead of always the first calendar.

## [6.10.0] - 2026-10-06

### Security

- Updated `next` to 16.3.6 and `dompurify` to 3.4.16, both security releases.

### Changed

- The server and image run on Python 3.14 (`requires-python` is now `>=3.14`); the UI builds with Node 24.
- Updated the UI's React to 19.3, TypeScript to 7, lucide-react to 1, tiptap to 3.31.4 and virtua to 0.52, along with smaller patch and minor updates.
- The development stack runs PostIMAP 1.11.4, which stores `List-*` and `Content-Type` headers correctly.

## [6.9.2] - 2026-10-06

### Fixed

- Coming back to the month view from a day or week opened from it lands exactly where it was left,
  to the pixel, whether by Back or by the Month tab. It previously snapped the anchor week to its
  row top, up to a row away.
- Scrolling the month view no longer requests each month it passes: the toolbar read the month
  under the scroll position with a fetching query of its own, which fired one request per month
  scrolled through, mid-scroll, and re-rendered the rows when each landed.

### Changed

- Scrolling the month view at reading pace loads each month as its rows come into range, rather
  than only once scrolling pauses, so steady scrolling no longer meets empty placeholder cells. A
  fast flick still defers loading until it stops.

## [6.9.1] - 2026-10-05

### Fixed

- Archiving, deleting, moving to Junk or marking Not Junk from a conversation row's own buttons or
  keyboard shortcut in a grouped list acts on every message of that conversation in the folder,
  not only the newest one, so the row no longer comes straight back.

## [6.9.0] - 2026-10-05

### Changed

- The "Add rule" assistant can propose bigger changes: one proposal may add, change, reorder or
  remove several rules at once, for example replacing one rule with two. The model edits the rule
  list as JSON text with find-and-replace blocks, and the result passes the same validation as
  before plus a check that the pipeline's other stages come back unchanged. The dialog shows every
  affected rule as it is and as it would be, and Accept saves the whole list with one `PUT
  /api/pipeline`. **API change:** `change` now carries `enabled`, `stages` and `rules` in place of
  `kind`, `is_new`, `stage`, `before_text`, `after_text` and `effects_text`. The exchange may take
  up to 150 seconds.

## [6.8.1] - 2026-10-03

### Fixed

- The emoji picker on an account card opens above the page instead of being cut off by the
  card's edge.

## [6.8.0] - 2026-10-03

### Rules

- Added a `webhook` rule action that sends the matching mail's raw source to a URL, with header
  values that can reference a stored secret as `{{secret:NAME}}`. Deliveries are queued and made
  one after another by a worker: a 2xx is final and never repeated, a 5xx or network error is
  retried with backoff, any other response ends the delivery, and a delivery that gives up raises a
  `webhook_failed` alert. `webhooks.request_timeout_seconds` bounds each phase of a request and the
  whole of it. A retry sends to the rule's current URL, method and headers rather than the ones
  queued with it, and `POST /api/webhooks/{name}/retry-failed` re-queues every failed delivery of
  one webhook. A mail a rule expunges in the same pass that queued its webhook is still delivered,
  a mail gone from the mirror and the glacier fails its delivery with an alert, and a delivery
  whose worker died on its last attempt is failed with an alert instead of waiting forever. The
  rule editor gains an "Add webhook action" button.
- `POST /api/webhooks/{name}/backfill` sends mail that predates the rule, oldest first and only
  once each (every folder except Drafts, Trash and Junk). A backfill that stops at its `limit`
  continues: the response carries `next_cursor`, the request takes it back as `cursor`, and
  `truncated` is true only while mail remains. `GET /api/webhooks/deliveries` shows what was
  queued.
- Added a secret store: named values encrypted at rest with the same key as provider keys, set,
  replaced and deleted from a Secrets card in Settings (deleting asks for confirmation) or through
  `/api/secrets`, and never returned by any endpoint.
- Added an "Add rule" assistant: an icon in the reading pane takes one sentence about the open
  mail and proposes exactly one change to the rules -- a condition added to an existing rule, a new
  rule at the end, or one rule replaced -- with the explanation, the change itself, the existing
  rule's effects (`effects_text`, with a warning when it carries an `expunge`, `webhook` or
  pipeline effect) and how many of the account's last 100 mails it would have caught, for Accept or
  Decline. Nothing is stored, closing cancels, and it never proposes an `expunge` or `webhook`
  effect. It uses the `ai` model settings and `POST /api/pipeline/assistant`; accepting is an
  ordinary pipeline write. The open mail's excerpt, the rule set and a few other senders and
  subjects go to the model provider when it is used.
- Fixed a rule condition object that combined `all`, `any` or `not` with another key being
  accepted and silently evaluated as the composite alone, so `{"sender_match": ..., "not":
  {...}}` ignored the sender. Such a condition is now rejected on write and raises when evaluated;
  a stored rule written that way fails validation until it is split with `all`.

### Orders

- The orders screen gained favorites (a star on the row and in the detail, and a Favorites view
  beside All and Open), a filter field matching every word in any order and tolerating typos, and
  Close/Reopen and Seal/Unseal for an order. One action list serves the detail's top-right menu
  and a menu on each row, opened by right-click or a touch long press. On a touch screen a row
  swipes: right to left toggles favorite, left to right toggles closed and open.
- `PATCH /api/orders/{id}` sets a favorite, closes or reopens an order and seals it; the list takes
  `favorites=true` and a typo-tolerant `q` text filter (the mail search fallback's own matcher, now
  shared). A sealed order is never offered to the order agent and takes no further mail, and its
  numbers can be claimed by a new order. A person's open/closed decision stays until the next mail
  arrives, which hands it back to the model.
- Orders are closed automatically once nothing is expected of them. The write call now estimates
  when an order is naturally over (`expected_until`); such an order closes
  `orders.auto_close_grace_days` (7) after the later of that date and its last mail, and one with no
  estimate closes `orders.auto_close_days` (30) after its last mail. `auto_close_days` 0 turns it
  off. Existing open orders get one rewrite to fill the date in.
- A shipment number that exists only in a tracking link's target (a carrier template whose link
  text is an unfilled placeholder) now reaches the text the order agent reads and is stored as a
  tracking number, so such notices stop collapsing into one entry. The decide prompt states that a
  carrier notice with a different tracking number is a different shipment.
- Deleting an order, merging it away or emptying it removes its write jobs and clears the order
  pointer on the mail jobs, leaving nothing that names it; the mail jobs themselves stay so its
  mails are not bundled again.

### Interface

- Keyboard shortcuts (`e`, `Delete`, `r`, Enter and the rest) no longer act while focus is inside
  a dialog.
- Fixed the unified view icon picker in Settings rendering its emoji stacked on top of each other
  in a one-column strip; it is a seven-column grid again, which also applies to the account icon
  picker that shares it.
- The folder-to-view list in Settings is capped to a readable width with fixed-width view
  selectors, alternating row shading and a row highlight on hover, so each folder name sits next
  to its own selector.
- The rule assistant's condition vocabulary no longer offers `List-Id` as a header example, and the
  docs say which headers cannot be matched. A client disconnecting during an assistant exchange no
  longer logs a server error.

## [6.7.4] - 2026-09-30

- Fixed the automatic glacier sweep silently and permanently dropping a message whose Message-ID
  header is already claimed by a different message already in the glacier -- a real case (a
  course-notification system reusing headers across genuinely different mail) that produced no log
  line, no notification and no counter, so the message was reselected as a candidate and refused
  again on every tick forever with nothing anywhere to say so. Such a message now raises a durable,
  dismissable alert once, the same way a stalled outbox send already does, rather than disappearing
  without a trace. Deciding whether two messages may share an identity in the glacier at all is a
  separate, deliberately unaddressed question.

## [6.7.3] - 2026-09-30

- Fixed the embedding backfill's periodic sweep getting permanently stuck on a mailbox with more
  duplicate-header messages -- the same mail stored in two folders, of which only one can ever
  hold a vector -- than its selection window holds: since those messages never get an embedding
  row of their own, they kept reappearing as candidates on every sweep, and once there were enough
  of them the newest-first window filled entirely with rows that could never be inserted, leaving
  everything older than them never offered a single time. Such messages are now excluded from the
  selection itself rather than merely skipped after being selected, so the sweep always reaches
  every other message regardless of how many duplicates accumulate.

## [6.7.2] - 2026-09-30

- Fixed a provider API key sent to a settings category other than AI -- the semantic search
  category's own shared custom-server key, among others -- being merged into that category's
  stored settings and returned by every later read, instead of masked the way an AI provider key
  always was. Masking now applies to every settings category by the shape of the field rather than
  by an enumerated list of which categories carry one, so this closes for whichever category might
  need a key next as well. A key already stored this way is removed on upgrade.

## [6.7.1] - 2026-09-30

- Fixed the orders migration writing the pipeline's current revision as JSON text instead of a
  JSON object, which made the pipeline page, its health check and spam classification of new mail
  fail after upgrading. A database that already ran the broken migration is repaired automatically
  on upgrade, with its pipeline stages left exactly as they were.

## [6.7.0] - 2026-09-30

- Glacier storage: a per-account place a message can be moved to where it leaves the mail
  server for good and lives on only in this database. It behaves like a folder -- listed,
  searchable, selectable in unified views -- can be left again (back onto a server folder), and
  can fill itself from an account's archive automatically after a configured number of days.
  Moving a message in and out uses the ordinary move action; nothing else changes. Moving a
  message in is refused, naming the deployment's PostIMAP version, whenever that PostIMAP cannot
  carry it back out again -- restore must work before removal is ever offered at all.
- A new "Orders & tickets" screen bundles every mail about one purchase, ticket or booking --
  confirmation, invoice, shipping, carrier notices, delivery, return, refund, customer-service
  conversation -- into one entry with an AI-written title, status and summary, across every
  enabled account. Switched on per account, next to spam detection. A mail can be moved between
  orders or removed, two orders merged, a summary rewritten by hand, and recent mail looked
  through after switching the feature on. Opening one of an order's mails shows it in the normal
  mail view, and going back returns to the order -- and to the list behind it -- at the same
  place.
- The AI provider for spam verdicts and for embeddings is now a setting: OpenAI as before, or any
  OpenAI-compatible server by address, key and model name. Switching the embedding model re-embeds
  the whole store in the background while search keeps answering from the old vectors, cutting
  over automatically once every message has been tried under the new model and it reaches at
  least as much of the mailbox as the old one did -- a message that will never embed successfully
  no longer holds the switch back forever. `GET /api/embeddings/status` reports whether a
  migration is ready to cut over, and why not when it isn't. A rate limit from the provider backs
  every queued item off together rather than failing any of them.
- A queue card on the Pipeline page whose circuit is open or suspended now offers "Retry now",
  closing it immediately instead of waiting out its own timer -- useful the moment a wrong
  provider key or model is fixed.
- A long message's links now always reach the spam classifier, including ones an HTML anchor's
  visible text gives no hint of and ones that would otherwise have sat past the body excerpt's cut.
- The calendar's month view now selects a week a little above the middle of the visible rows,
  not the topmost one -- the header and the currently-selected date always agree on that same
  row, and jumping to a date (Today, the mini-month, a link) lands its week there too.

## [6.6.1] - 2026-09-28

- A new mail shows one desktop notification again on a browser that also has push switched
  on, instead of two a few seconds apart -- the page and the push now raise the same
  notification, so the later one replaces the earlier rather than stacking beside it.

## [6.6.0] - 2026-09-18

- Scrolling search results or the spam review no longer re-reads the account list once per row
  that comes into view.

## [6.5.1] - 2026-09-18

- A keyboard shortcut used over a selection no longer runs a second time on its own the next time
  messages are ticked, which could archive, trash or junk them with nothing pressed.
- Restoring the last mailbox no longer makes the first load rebuild the page, which could leave
  the sidebar's controls doing nothing until the next navigation.
- Opening a message that lives in a hidden folder -- from a search result, a link or a
  notification -- no longer pulls the list back to the inbox underneath it.

## [6.5.0] - 2026-09-18

- The keyboard shortcuts for archive, trash, spam, read/unread, star and move now act on a
  multi-selection when several messages are ticked, through the same request the bulk toolbar's
  own buttons send -- confirming first for a "select all" scope, exactly as clicking would.
- The mailbox on screen -- account, unified view, or folder -- survives a reload instead of always
  resetting to the first account's inbox; a link naming its own account or folder still wins.

## [6.4.1] - 2026-09-17

- A unified view has a select-all checkbox again; it ticks every loaded message in the view.

## [6.4.0] - 2026-09-16

- Archiving, trashing, moving, spam, read state and stars show at once everywhere the message
  appears -- including unified views, which used to keep an archived row until the next refresh
  -- and a refresh arriving meanwhile can no longer put it back. Folder and view counts follow.
- Mail actions survive a bad connection: they are kept in the browser until the server confirms
  them, retried with backoff (and at once when the connection returns), sent exactly once even
  across a reload, marked on the row while unconfirmed and in the header while waiting for the
  network. An action the server refuses stays on its row with Retry and Discard.
- An action sent late -- after a reconnect or a reload -- and an undo leave a message alone if it
  was filed somewhere else meanwhile, and say so. An action still unsent after an hour waits for
  Send or Discard instead of being replayed. A server that keeps failing ends in a visible failure
  with Retry, and Retry now actually sends again.
- Undo taken in one tab reaches the server even when another tab is the one sending, and each
  tab tells its own reader what came of their actions.
- The spam verdict thumbs and the spam review screen show their ruling at once and survive a bad
  connection like every other action. Deleting or emptying a folder waits for actions on it that
  are still being sent.
- Ctrl+Z (Cmd+Z) undoes the last mail action taken in that tab -- archive, trash, move, spam,
  read/unread, star, or one over a selection -- one step per press, never while typing, with a
  composer open or in a dialog. The Undo in the toast
  is the same undo. Undoing an archive also restores unread.
- An action sent without ever getting an answer is shown as possibly sent, and discarding or
  undoing it checks with the server and takes back whatever was applied.
- Confirming a verdict that moves nothing keeps the message open and in its list, and offers no
  undo that would do nothing.
- Mail action requests give up after a timeout instead of hanging on a stalled connection.
- A mail event re-reads only the lists showing the folders it touched; a reconnect re-reads what
  is on screen a few queries at a time.
- `POST /api/messages/{id}/action` and `POST /api/accounts/{id}/messages/bulk-action` accept an
  optional `idempotency_key`. A client retrying an action after a lost response is answered with
  the first response instead of acting twice; see `docs/api.md`.
- The same endpoints take optional guards for an action sent long after it was decided on:
  `expected_folder_id` (single, answered `applied: false`), `expected_folder_ids` and
  `expand_threads_through` (bulk, with `skipped_ids` in the response). A message filed elsewhere
  meanwhile is left alone instead of being pulled back. The single action answers 404 for an
  expunged message. Responses name the folder the messages ended up in (`folder_id`,
  `target_folder_id`). List pages carry `as_of`, the bound a conversation-wide action sends, so
  archiving a conversation takes all of its messages, including older ones mirrored later.
- Marking read on landing in Archive or Trash no longer reaches a message that has already left
  that folder again.

## [6.3.1] - 2026-09-16

- Fixed the week and day calendar views showing the wrong events, or none, after Next/Previous --
  sometimes recovering after 10-30s, sometimes not until leaving and returning to the view.
  Stepping through them now always shows the range actually on screen.
- Week, day and agenda views now show a loading state, a retryable error, and the same "some
  events may be missing" warning the month view already had, instead of going silently blank.
- A month whose recurrence expansion runs out of time now returns whatever finished rather than
  nothing, still marked as incomplete.
- Calendar navigation (Next/Previous, switching views, the month scroller) no longer triggers a
  full page fetch per click, the same fix already applied to the mail view.

## [6.3.0] - 2026-09-15

- Opening a message no longer fetches anything but the conversation itself: the mail view writes
  its URL through the History API instead of a router navigation, which re-read the page payload on
  every click -- and right after a deploy, reloaded the whole page on the next message opened.
- An open conversation updates live: a reply arriving, or the sent copy of your own reply reaching
  Sent, appears in it without leaving and reopening it, and the message you have open stays open.
  A change to any message of the conversation (read state, flags, a verdict) shows the same way,
  whichever of its messages it was opened from. Once a message is sent (or a draft saved), the
  account is synced at once rather than on its next periodic cycle, so the Sent or Drafts copy --
  and with it the conversation -- shows up in seconds.
- A conversation starts loading when a row is pressed rather than when the click completes, the
  next one in the direction you are reading is fetched in the background, and one opened moments
  ago is no longer fetched again on every reopen.
- Pressing `a` or `f` no longer leaves a request behind that opened reply-all or forward on its own
  on every message opened afterwards.
- Opening a message of the thread (or a search hit) while a reply is being written no longer
  switches the folder under it before the save/discard prompt is answered.
- A forward whose original attachment cannot be downloaded says so instead of attaching the error
  response as the file.
- Collapsed messages of a conversation are no longer parsed for their light/dark choice until
  expanded.
- New MCP tool `reply_mail`: reply, reply-all or forward a message by naming it, instead of
  hand-assembling threading headers, recipients, subject and the quoted original. Defaults to
  saving a draft, so the recommended flow is composing here and reviewing/sending from the web
  UI's Drafts, where it reopens as an ordinary threaded reply with the original quoted. Replying
  to a message this account sent itself goes back to its original recipients rather than to
  itself, and its `to`/`cc` are additions to what a reply derives, deduped against each other on
  the bare address regardless of display name. Refuses a truncated source message (its body and
  attachments were never fetched, so nothing to quote or forward). Also adds attachment support
  (base64, since the MCP server has no access to the caller's filesystem) to
  `send_mail`/`draft_mail`/`reply_mail` alike, tolerant of the line-wrapped base64 a shell's own
  `base64` command produces; `reply_mail` carries a forwarded message's own attachments along
  automatically. A bad recipient, identity or attachment on any of the three now comes back as
  `{"success": false, "error": ...}` rather than a raised error, and a successful `reply_mail`
  call reports the `to`/`cc`/`subject` it actually used.

## [6.2.3] - 2026-09-15

- Any message in an open conversation can be made the open one from an icon in its header: the
  toolbar, the reply/reply-all/forward box and the selected folder then follow that message, the
  way a search hit lands, while the newer messages stay collapsed above it. Reply used to answer
  the newest message in the conversation whichever one was open; it now answers the open one --
  including a message opened from a folder or a search hit that is not the newest in its thread.
- A message's light/dark switch is an icon beside its date rather than a labelled button above
  the body.

## [6.2.2] - 2026-09-13

- `GET /messages/{id}/thread` and `GET /messages/{id}` now batch their tags, attachments, latest
  verdict and image-allowlist lookups into a handful of queries for the whole request instead of
  several per message in the conversation -- a long thread used to pay for its length on every
  open.
- The threaded account/unified list (`threaded=true`) picks each thread's latest message and its
  counts from a narrow, id-only query first, then fetches the resulting page's message rows in one
  targeted follow-up -- instead of carrying every candidate message's full body through the sort
  twice over, once per thread pick and once per count.
- Responses compress with gzip when the client accepts it -- a thread's or a folder's JSON used to
  go out uncompressed. The SSE stream (`GET /api/events`) is untouched, since a buffered or
  compressed live stream would sit on events instead of delivering them as they happen.

## [6.2.1] - 2026-09-12

- An accepted, tentative or declined invitation now shows "Reply sent" once the RSVP reply
  actually finishes sending, instead of staying on the spinner forever: the `outbox.updated`
  event now marks a reply row with `itip: "reply"` so the invitation card and calendar event
  refresh themselves.
- Reply now honours a message's Reply-To address (or addresses) instead of always replying to
  From; Reply All adds the original To and Cc on top of that, minus every address the account
  sends as -- not only its login address.
- "Load for this message" on the remote-images banner now actually loads the images, for a
  sender that isn't allowlisted too -- it used to only hide the banner.

## [6.2.0] - 2026-09-12

### Notifications

- Notifications on the iPhone app. A phone registers as a push device like a browser does and gets
  every alert a browser gets, sealed so the push relay in between only forwards ciphertext. A banner
  for mail read elsewhere is withdrawn, and the app badge matches the bell. Native push needs
  `ENCRYPTION_KEY`; `push.apns_relay_urls` lists the relays a phone may use, and an empty list turns
  it off.
- The bell's badge is counted by the server, the same number a phone shows.
- Settings lists a registered phone as a phone, with its own switches for new mail and system
  notifications.

### API

- `GET /api/alerts/native-push`, `POST /api/alerts/subscriptions/native` and
  `POST /api/alerts/subscriptions/{id}/test` for native devices; subscriptions carry `transport`
  and `muted_channels`, and `PATCH` takes `muted_channels`.
- `GET /api/alerts/badge` returns the notification badge for a device or a folder scope, and
  `POST /api/alerts/lookup` says which of a set of alerts still exist.
- `GET /api/notifications` lists every account's write failures in one request.
- List and search rows carry `has_attachments` and `verdict_is_spam` (the latest verdict, `null`
  if the message was never classified).

### Calendar

- Retry on an invitation that failed to import can be pressed again; it was disabled for good.

- `GET /api/health` names the server's `version`, whether or not it is ready.
- `docs/api-contract/` holds the OpenAPI document and every SSE event name as a committed
  snapshot, regenerated by `scripts/export_api_contract.py`; CI fails when the code and the
  snapshot disagree, so every API change arrives as a reviewable diff of it.
- An SSE event name missing from the registry (`SSE_EVENT_TYPES`) is refused where it is emitted,
  and a unit test checks every name the source emits against it.

## [6.1.0] - 2026-09-12

### Mail

- A message dated after today shows its date in the list rather than a weekday. The date is the
  sender's own, and spam often dates itself days ahead to stay at the top of a folder; a bare
  "Mon" read as last Monday and hid that.
- On a phone, going back from an open message returns to the list exactly where it was left --
  scroll position, filter and unread-only toggle included -- rather than starting again at the
  top.
- Ticking a row in a list grouped by conversation selects the whole conversation: archiving,
  moving, trashing or marking it acts on every message of it in that folder, not just the newest
  one the row shows, and Undo brings all of them back. Permanent deletion still acts on the rows
  as ticked, since its confirmation names that count.

### API

- `POST .../messages/bulk-action` takes `expand_threads`, acting on every message of each named
  id's conversation within its folder, and answers with `sources` -- each message acted on and
  the folder it was in -- so a caller can undo a move it never listed itself.

## [6.0.0] - 2026-09-12

### Mail transport

- Runs against PostIMAP 1.10.0, which no longer ends the whole transport service on a single
  dropped database connection, a socket error on an account's IMAP connection, or a batch that
  stalls in the outbox or the outbound processor -- each now recovers on its own and every other
  account keeps working. A send to a server that also files its own Sent copy (Zoho among them)
  no longer arrives there twice.

### Notifications

- A new setting, "Bell badge counts new mail", leaves new-mail alerts out of the bell's badge, so
  it counts only system notifications -- a write or a send that never reached the server. The
  bell still lists every alert either way.
- A new-mail alert now resolves itself once its mail is read, however that happens: opened here,
  marked read here or in another mail client, or archived. Mail that is already read by the time
  its alert would go out -- read on another device while the alert was still waiting on the
  pipeline, or arriving straight into Archive or Trash -- no longer raises a system notification.
- An alert that is not about new mail -- a message stuck on its way out -- is a system
  notification: it always counts on the bell, whatever "Bell badge counts new mail" says, and it
  is listed under System rather than Mail. Each tab's "Dismiss all" now dismisses only what that
  tab lists.
- A stuck-message alert clears itself once the message is sent or its send is undone. One whose
  message went dead stays, since that message never went out.

### Mail

- A unified view now has the same toolbar as a folder: the quick filter, and grouping by
  conversation -- a conversation spanning two of the view's folders (the inbox and Sent, say) is
  one row. Next to the filter, a new toggle shows only unread mail, in folder views and unified
  views alike.
- A folder can belong to several unified views, and a view can carry an emoji shown in the
  sidebar. Views are created, renamed, given an icon, ordered and deleted in Settings, in the
  same card that assigns each folder to its views with a multi-select. Existing
  unified names become views on upgrade, keeping their order.
- Unread mail is unmistakable in both themes: a bold sender, a full-contrast subject, a blue dot
  in a column of its own and a tinted row, where a read row is quieter throughout. Every row shows
  its subject bold, slightly smaller than the sender. The read/unread envelope is revealed on hover
  with the other row controls instead of sitting beside every date, and a unified view no longer
  repeats the account's emoji before the sender -- the avatar already carries it.
- Clicking a mail alert, in the bell or as a system notification, opens the message where it is
  now -- after a move too, including one made in another mail client -- and opens it inside a
  recently used unified view containing its folder when a unified view is where you last were.
  A notification click reuses the open window instead of reloading the whole application.
- Sending a reopened draft sends it once. The draft editor raised its "Save this message?"
  prompt the moment a send succeeded, and dismissing the prompt left a composer whose Send still
  worked -- pressing it again sent the same message a second time. Sending now closes the editor,
  with no prompt, and leaves no draft behind.
- Pressing Send takes the message out of the composer at once, into a visible sending state, so
  there is nothing left to press twice. A failure brings the composer back exactly as it was,
  with the reason shown inside it.
- The server refuses to send one message twice whatever the browser does: a repeated request is
  answered with the first one's result, and a second send of a draft that is already on its way
  out is refused.
- A message that waits on its way out far longer than it should -- not yet picked up by PostIMAP,
  or held after its undo window -- now raises an alert in the bell, once, rather than sitting
  there silently. The threshold is `outbox.stalled_alert_after_seconds` in `config/config.yaml`.
  When the account is why it waits, the alert says so: paused, disabled, disconnected and being
  retried, or never connected at all.
- New mail always reaches the open list, and every unread count agrees with it. A list scrolled
  more than a few pages deep used to skip its refresh on arriving mail while the folder count
  still went up, so the count showed mail the list did not; every open list now re-reads all the
  rows it has loaded in a single request, together with the counts, whatever its depth.
- Grouped by conversation, a row is shown unread while any message in its thread is unread, not
  only its newest one -- the folder count already counted them all, so an older unread reply
  used to raise the count with no unread row anywhere in the list. Opening such a conversation,
  or marking its row read, marks every message in it read.
- A list resting at the very top shows newly arrived mail at the top instead of slipping it in
  above what the reader can see. A reader scrolled down still keeps their place.
- Mail that arrives while the live connection is down now appears once it reconnects, even when
  nothing had arrived since the page loaded, and a page left open across a server restart is
  told to refresh rather than silently receiving no further updates.
- A conversation in the reading pane now reads newest first. Opening an older message expands
  just that one and scrolls to it.
- In an open message's header, clicking the sender or a recipient copies that address, and a
  control beside each recipient line copies the whole line comma-separated, ready to paste into
  a recipient field. Only the header's blank area folds the message now; the addresses, the
  avatar and the date no longer do.
- Hovering or focusing a link in a message shows where it leads, in a status line at the bottom
  of the window.
- A message's own dark-mode styles now follow the canvas it is drawn on rather than the
  operating system's preference. In the dark theme a message that declares dark-mode support
  opens dark with the sender's own dark styles applied, even when the system is set to light;
  in the light theme every message opens light, and its dark styles stay off even when the
  system prefers dark.
- Mail in Archive or Trash is now always read, including mail another client (a phone, webmail)
  moves there. The move is reacted to as it happens, and a periodic pass catches anything missed
  while reading only a bounded slice of each folder, however large the archive. Archive follows
  the existing "mark read on file to archive or junk" setting; Trash is always read.
- The composer has one From control spanning every account, showing exactly which address a
  message will send from (`Name <address>`) -- replacing the separate account picker and the
  composer's own, second identity picker, which together could name an account without saying
  which of its addresses would actually send. The mailbox behind the composer is no longer
  blurred, so it stays readable while writing.
- Pressing Undo on a send reopens the composer with everything that was written -- recipients,
  subject, body, attachments and pasted images intact, for a fresh message, a reply, a forward or
  a draft resend -- instead of only cancelling the send and losing the text. An attachment that
  cannot be brought back is named in the reopened composer rather than silently missing.
- A single message can be moved to any folder from the reading pane, or with the `v` shortcut, via
  a type-to-filter picker listing recently used folders first.
- A global search field now sits in the top header on every page; `/` focuses it and Enter opens
  the full search page with the query already applied. The header's connection indicator is shown
  only while reconnecting or disconnected, not for an ordinary healthy connection.
- New shortcuts: `c` composes, `a` replies all, `f` forwards and `v` moves the open message; `?`
  shows an overlay listing every shortcut, mail, calendar and the section jumps included.
- The phone mail list has a floating compose button and a top bar naming the open account and
  folder, tapping which opens the same sidebar sheet the hamburger button does. The phone reading
  view gives the subject its own full-width line instead of squeezing it beside the action icons;
  the desktop toolbar groups its icons (tools, state, triage) with dividers.
- An opened row no longer looks stuck mid-selection after a mouse click -- the checkbox-for-avatar
  and pinned-open-actions reveal is now keyboard-focus only. The row's hover actions (archive,
  junk, trash) moved into the header line itself, so they can never sit on top of the subject or
  snippet text below.
- One shared, locale-independent formatter (day-first, 24-hour) is now used for every timestamp in
  the app: the list column reads a bare time for today, "Yesterday", a weekday name within the
  last week, and a day-first date beyond that.
- List and search-result snippets skip separator lines, a forwarded or quoted message's own header
  block, "view in browser" lines and bare URLs, so a reply's boilerplate no longer crowds out the
  one line worth reading.
- A special-use folder (Inbox, Drafts, Sent, Archive, Junk, Trash) displays by that role rather
  than its raw server name, with the server's own name in a tooltip. Initials avatars get a
  stable colour derived from the sender, and a search result's recipient line shows full
  addresses rather than display names, which could be ambiguous across several of the reader's
  own identities.
- In unread-only mode, a message read while it is on screen stays listed until you navigate away
  or turn the toggle off and back on -- matching how an unread filter is expected to behave rather
  than yanking the row out from under you.
- A system notification already shown on a device closes itself once its alert resolves -- read
  elsewhere, archived, or dismissed -- rather than sitting there until dismissed by hand.

### Settings

- The page has a section-jump nav at the top (Appearance, Mail, Calendar, AI & automation), each
  link named "Jump to … settings" for a screen reader rather than sharing a name with the sidebar's
  own link to the same section, and every field in the generic settings form now has a human label
  with its unit ("Wait before notifying (seconds)") instead of the raw key mechanically
  capitalised. The "AI & automation" intro no longer reads like a changelog note.
- Calendar invitations' raw-JSON toggle is now a labelled "Edit as JSON" item in an overflow menu
  instead of a bare icon button, and its two per-identity controls are labelled "Linked calendars"
  and "New invitations go to".
- "Notify for these folders" now reuses the same folder-visibility preference the sidebar does, so
  a folder hidden there (an Exchange account's non-mail folders among them) is no longer offered,
  and the list no longer scrolls inside its own box nested in the already-scrolling page.
- A special-use folder displays by its role (Inbox, Drafts, Sent, Archive, Junk, Trash) rather
  than its raw server name in every remaining place that still showed the raw one: unified views'
  folder list, an account's folder order in Settings, the manage-folders dialog and search's
  folder picker -- matching the sidebar and mail list already.
- The image-loading exceptions list now dates each entry with the app's one date/time convention
  instead of the browser's own locale format.

### Privacy

- Opening a message from a sender that is not allowlisted no longer lets it fetch anything
  through CSS `image-set()`. A plain string there, or a custom property or attribute
  substituted into it, is now blocked the same way a `url()` is. Before this, a stylesheet or
  inline style using it could load a tracking pixel from any sender.
- An allowlisted sender's table and cell background images now load. The client-side sanitizer
  dropped the attribute even after the server had restored it.
- Responses carry `X-DNS-Prefetch-Control: off`, so a browser does not resolve the hosts of a
  message's links ahead of any click.

### Accounts

- Account cards collapse to a one-line summary (name, address, state, last synced) and expand for
  detail; Sync, Edit and Delete moved into an overflow menu so the frequent actions aren't next to
  a destructive one. The IMAP/SMTP user and server are now shown on separate lines instead of
  joined into one, and the sync method (QRESYNC/CONDSTORE/full-scan) is explained in a tooltip
  instead of shown as bare protocol jargon. Calendar and contact servers get the same treatment.

### Contacts

- The address-book and group filters are now two compact dropdowns instead of two rows of pills,
  and a read-only address book or contact shows a lock icon with a tooltip instead of an "RO"
  badge. Phone numbers are now `tel:` links, and the address book line on a contact's detail is
  labelled.

### Calendar

- Agenda rows are denser: time, a colour dot, the title, and the location/calendar muted on one
  line, instead of a full-width tinted pill per event. A week or day view event whose start has
  scrolled above the visible area keeps its title stuck to the top of what's still visible,
  instead of showing an unlabelled colour block.

### Pipeline

- A stage row now leads with its account scope and shows the stage id in a tooltip instead of as
  plain text, and the "halt" badge and a run's "halted @ ..." tail entry explain what halting
  means on hover. A queue's concurrency reading no longer wraps onto two lines, and a stage's
  delete icon is only red on hover rather than permanently.

### API

- Unified views are their own resource: `POST /api/unified/views`, `PATCH` and `DELETE
  /api/unified/views/{id}`, and `GET /api/unified/folders` lists every view with its `id` and
  `emoji`. A folder's `unified_name` is replaced by `unified_view_ids`, read on every folder and
  written through `PATCH /api/folders/{id}/prefs` as the folder's complete set of views.
- `GET /api/unified/mails` answers in the same shape as an account's message list (no
  `account_emoji` on its rows) and accepts `threaded`, `is_seen`, `after` and `around` the same
  way; a view name that does not exist is a 404.
- `GET /api/messages/{id}/location` returns where a message is now, following a move made in
  another mail client to the row that replaced it. `GET /api/search` accepts `is_seen`.
- `POST /outbox` takes an optional `idempotency_key`. A repeat carrying the same key returns the
  row the first request created instead of creating a second; reusing a key for a different kind
  is refused with 409. A send naming a draft that another send is already carrying is refused
  with 409. The MCP `send_mail` tool takes the same optional `idempotency_key`, so an agent
  retrying after a timeout cannot send twice.
- A pending send lists its attachments (`attachments`, without content), and `GET
  /outbox/pending/{id}/attachments/{attachment_id}` serves one's content, a cancelled send's
  included.

## [5.6.1] - 2026-09-10

### Rules

- A stage's "halt after this stage matches" setting no longer stops the pipeline for a message
  the stage didn't actually match -- it ended every run behind it regardless, so a halting stage
  that only occasionally matches silently stopped ordinary mail from ever reaching the stages
  after it.

### Mail

- Deleting a folder is now also refused while it has not finished its first sync. A freshly
  added account's folder can report a mirror count of zero for a long while before the server has
  actually been fully checked -- confirming that count would have destroyed whatever mail the
  server was still holding. Wait for the folder to finish syncing and try again.
- The pending-writes guard on folder deletion now names the affected message ids in its error,
  rather than only a count.
- A Trash or Junk retention period must now be at least one day. Zero or a negative value
  previously reached the sweep unchecked and could clear the folder on the very next pass.
- The retention sweep no longer risks permanently removing a message on the same pass it was
  rescued out of Trash or Junk, under load.

### Notifications

- A new-mail notification for a message the pipeline will never run against -- a folder with no
  watermark yet, or mail older than the configured age limit, as well as one of the already-
  excluded folders -- now delivers immediately instead of waiting out the full configurable wait
  every time.
- The bell badge and its Mail/System lists now always agree: both read the same unseen/
  unacknowledged rows the server itself counts, rather than a badge computed from a separately
  capped list. An account with enough history could previously show a badge of zero, an empty
  "Dismiss all", and a folder-delete guard still refusing to act over notifications the bell
  never showed -- with no way to resolve it from the interface. Notifications for a disabled
  account are also no longer skipped, since the folder-delete guard they block isn't scoped to
  active accounts either.

### Fixed

- From Settings, the sidebar's other links (Mail, Calendar, Contacts, Search, Accounts, Pipeline)
  no longer do nothing. The account list was rebuilt from scratch on every render, which kept the
  Account Order card re-rendering itself without pause, and that endless stream of updates left no
  room for a click elsewhere to take effect -- reloading the page was the only way out.

## [5.6.0] - 2026-09-09

### Rules

- A sender condition (matching an exact address or a domain) now matches real mail: it compared
  the raw From header, display name included, against a bare address, so it could never match
  anything. A header condition's field name is now matched case-insensitively too -- naming a
  header the conventional way ("From") previously matched nothing, since the underlying header
  dictionary always holds lower-case names.
- A stage's "halt after this" setting now actually stops the pipeline there. It was stored,
  validated and shown in the editor, but nothing ever read it back, so a message matching two
  rules had both applied, with the later one's effects winning.

### Mail

- Archiving a message, or moving it into the spam folder, marks it read as it moves -- the toolbar
  action and a drag-and-drop move alike. A setting turns this off.
- An account can be given a Trash retention: mail that has sat in Trash longer than that many
  days is permanently removed by a periodic sweep, batched and logged. The clock runs from when
  a message entered Trash, not from its own date, so mail already years old when it is trashed
  still gets the full window -- and a message that leaves Trash and comes back starts again. Off
  by default, per account.
- Ruling a message spam -- the thumbs-down button, the review screen, or a bulk action over
  several -- marks it read too, the same as moving one there by hand. Nothing lands in the spam
  folder unread, whichever way it got there. Rescuing one back out never marks it read.
- The account switcher's order is no longer fixed: drag accounts into the order you want in
  Settings, and every place that lists accounts follows it.
- Deleting a folder is now refused while the account has a write the mail server has not yet
  confirmed -- a bulk move whose real IMAP move is still queued had already reassigned the
  mirror's folder_id before the folder holding those messages on the server could be deleted out
  from under them. Wait for the pending write to finish, or acknowledge an existing
  write-failure notification, and try again.
- An account can now be given a Junk retention too, independently of Trash retention -- mail
  sitting in Junk longer than its own configured period is permanently removed the same way
  Trash already works, including the part that matters most: the clock runs from when a message
  entered the folder, not from its own date, and leaving and returning starts it again.

### Notifications

- The header carries one bell instead of two: new mail and write failures that never reached the
  mail server now share a single Notifications popover, switching between a Mail tab and a System
  tab, with one badge summing both. The write-failure kind is now visible from the unified view,
  where it previously never rendered at all. Opening a message clears its own new-mail entry
  immediately, whether opened by clicking its row or by a clicked system notification.
- A new-mail notification now waits for that message's pipeline run to finish filing it, and
  names the folder the message actually ends up in -- a message a rule moves out of the inbox no
  longer announces itself as though it had stayed there. Mail arriving directly into Sent, Drafts,
  Trash, Junk or Archive, which the pipeline never runs against, still notifies immediately. A
  configurable wait notifies anyway if filing stalls.

## [5.5.1] - 2026-09-09

### Calendar

- Scrolling the month view in touchpad swipes no longer jumps back a month or two when the months
  ahead are still loading: the address bar's own catch-up write was being read back as a
  navigation and dragged the view to wherever it had last paused. The browser's back and forward
  buttons still move the calendar as before.
- A row-sized backward jitter under a busy CPU is gone with it: a render of an already-passed
  week could land after the scroll had moved on and step the view back a row.

## [5.5.0] - 2026-09-09

### Calendar

- The month view scrolls smoothly on a mailbox with thousands of events: scrolling no longer
  re-renders the whole grid on every pixel, a fast flick no longer fires one request per month
  passed (or refetches a month already in memory), and localStorage no longer fills up with
  cached calendar events. A month whose data hasn't arrived yet shows a brief loading placeholder
  instead of appearing empty. The month view's own scrollbar is hidden (a thumb this fine-grained
  was never usable for dragging), and the range it covers widens from 1990-2060 to 1900-2200.
- A live update to a calendar event now only refreshes the months it can actually affect, rather
  than every month currently open.
- A fast fling through the month view mounts the passing weeks with their dates only and fills in
  the events the moment scrolling stops; a week that is already showing its events never loses
  them, so reading at any speed is unaffected.
- The calendar list is no longer refetched every time a component that reads it mounts -- in the
  month view that was once per week row scrolled into view -- and the week rows no longer
  subscribe to it individually.
- A day cell in the month view is no longer a button wrapping the event chips' own buttons, which
  assistive technology cannot represent; the date number is the control that opens the day.
- A month's event listing no longer scans every recurring series in a calendar regardless of the
  window -- a series whose own start date is after the window ends can never contribute to it and
  is excluded from the query.
- The `calendar.object` live-update event now names what changed (insert, update or delete) and
  the object's own start/end and whether it recurs, so a client can invalidate only the months a
  change actually touches instead of every month it has open.
- Listing a month's events no longer runs two extra database queries per invited instance to
  resolve its own RSVP status -- the whole month resolves it in two queries total.
- The event list's month window can now be given a timezone (`tz`, an IANA zone name) so it lines
  up with a browser's local-month grouping rather than UTC -- an event stored close to midnight on
  the edge of a month could otherwise vanish from the month view entirely.
- A non-recurring event's own occurrence no longer carries a synthetic recurrence id in the month
  listing. Responding to, editing or deleting a plain invitation from that view now stores and
  resolves its RSVP the same way the single-event view does, instead of under an id the single-event
  view never asks for.

## [5.4.0] - 2026-09-09

### Mail

- Every message has a shareable URL: opening one updates the address bar, pasting the link into a
  fresh browser opens that message in its folder however far back it sits, and the Back button
  steps back through opened messages correctly.
- A search result, the spam review screen, the outbox status banners and the alert bell now name
  which account a row belongs to whenever more than one account is configured -- several of these
  previously left it to guesswork. The unified view's merged folder row names every contributing
  account inline rather than only on hover.
- "Remove from Junk" has its own icon in the reading pane and a row's hover controls, rather than
  reusing the same thumbs-up glyph a spam confirmation uses two positions along.
- A chosen account, folder or calendar shows its name once selected, instead of its raw internal
  id, in the account/folder pickers that had this gap.

### Compose

- Typing an address into a recipient field no longer loses what was typed, including at the exact
  moment the autocomplete list opens or comes back empty.
- A composer never silently loses unsaved text: it recovers into a toast offering it back after a
  reload, and leaving one with unsaved text asks whether to save the draft, discard it, or stay --
  including when a bulk action would otherwise archive or trash the very message it's replying to.
  A reopened draft now gets the same protection a reply already had.
- A reply's subject can be edited, and the sent message still threads correctly under the edited
  subject.
- A correction from a grammar-checker browser extension no longer breaks the paragraph it corrects.
- A reply reliably sends from the address the original arrived at, and a fresh message from the
  account's starred default -- both locked down with a test.
- Saving a draft copy of a reply no longer shows a "Message sent" toast; only an actual send does.

### Spam verdicts

- Every way of ruling on a message -- the reading pane, a row's own control, the review screen, and
  a rule's own move to Junk -- now goes through one function and produces the same result: a spam
  ruling always moves the message to Junk, a correction moves it back only when it reverses an
  earlier spam verdict, and confirming an already-clean message moves nothing.
- Both thumbs appear on every message carrying a verdict, labelled for what they do ("Confirm this
  verdict" / "Correct this verdict") rather than for an outcome.
- Confirming a verdict on the review screen moves the message into Junk; correcting one moves it
  back to the folder it came from.
- The user's own past rulings are always in front of the model when it classifies a message that
  resembles one they already ruled on, with no setting anywhere that can turn this off.
- A ruling that fails to move its message (an account with no Junk or Inbox folder) now reports the
  failure rather than claiming success while quietly doing nothing.

### Calendar

- Toggling a calendar's visibility is instant, even against a few thousand events -- it no longer
  waits on a network round trip or refetches anything.
- Dates and times are entered and shown day-first in a 24-hour clock, in an app-owned text field
  with a popover picker, instead of the browser's own date/time input.
- An event can carry any number of reminders and say whether it shows the owner as free or busy; a
  calendar's own default reminder can override or switch off the global one. An absolute (rather
  than relative) reminder written by another calendar client now shows read-only instead of being
  silently rewritten as a relative one the moment the event is opened.
- A new event opens on the calendar the last one was created in, and defaults to the next full hour
  from now rather than always 01:00; pressing "Add reminder" a second time no longer duplicates the
  reminder the form already pre-filled.
- A month too large to expand in time now says so, both in a warning beside the month title and in
  the response, instead of coming back looking like an empty month.
- Scrolling the month view no longer starves the rest of the application: a chunk whose row has
  since scrolled out of view is cancelled instead of running to completion and holding a connection
  nothing will read.
- The phone calendar toolbar's title, selected tab and prev/next step now agree with the view
  actually on screen, rather than the stored preference that view collapses from.
- The sidebar's folder menu no longer jumps to the corner once the pointer reaches it.
- Two concurrent requests expanding the same recurring series can no longer produce an
  intermittently wrong or missing occurrence.

### Search

- A search can be narrowed to a stretch of time by dragging a range over a timeline, and flipped
  between best-match and newest-first ordering -- both remembered across a reload. Dragging the
  range only re-runs the search once the drag ends, not on every step in between.
- A search result shows who the mail was addressed to and, with more than one account configured,
  which account it belongs to; a search can be scoped to every account at once from the search page
  itself, without switching to the unified view first.

### Alerts

- New mail raises a bell with a durable, dismissable list, and -- once notifications are turned on
  for a device -- a system notification that reaches it even with no MailVerdict page open, using
  the browser's own Web Push. Which folders alert is a per-device setting; every registered device
  can be reviewed and removed from Settings.
- An alert defaults to the folders mail actually arrives in, not every folder -- a fresh install no
  longer notifies about a reader's own Sent, Drafts, Trash and Junk mail, whether or not that
  device has push turned on.
- Unified View's empty state explains that it's configurable and links to where a folder gets its
  unified name, instead of saying only "No unified folders configured".
- A calendar-reminder push toggle that controlled a feature not yet built has been removed until
  reminders are actually delivered as alerts.

### Attachments

- An image or PDF attachment opens full screen for a look at it, rendered rather than downloaded;
  the download control stays for that and for anything else the preview doesn't recognise. A PDF
  renders as a continuous, lazily-loaded scroll rather than loading every page up front.

### Fixed

- pdf.js's worker script is served with the content type a browser requires to run it as a module
  worker, regardless of what the host's own guess would have been.
- A Web Push signing key this server can no longer decrypt (following an `ENCRYPTION_KEY`
  rotation) is regenerated in place rather than leaving push silently and permanently broken.
- The account switcher no longer intermittently loses a click right after switching accounts.
- A middle-truncated label -- a long attachment name, a contact suggestion's address -- no longer
  gains a stray space in the middle when read by a screen reader; the truncation is now purely
  visual.

## [5.3.4] - 2026-09-08

### Fixed

- The manifest is requested with credentials. A browser fetches it anonymously by default, so a
  deployment behind an authenticating proxy answered with a login redirect and the site installed
  as though it declared no manifest at all — named after the page title, with a generated icon.

## [5.3.3] - 2026-09-08

### Fixed

- The application icons are written at 8 bits per channel, the depth every other installed
  application icon uses.

## [5.3.2] - 2026-09-08

### Fixed

- The installed application takes the icon the manifest declares. Desktop browsers will not
  render an SVG as an application icon, and one in the list makes them discard the rest and fall
  back to the page favicon, so the manifest now declares raster icons only.
- The browser tab shows the application's own icon rather than the framework's default.

## [5.3.1] - 2026-09-08

### Fixed

- A `mailto:` link carrying a stray percent sign no longer takes the whole application down on
  open; the composer opens with whatever of the link could be read.

## [5.3.0] - 2026-09-08

### Added

- MailVerdict is installable as an application. A browser that supports it offers to install the
  site, which then runs in its own window with its own icon rather than as a tab.
- The installed application registers as a `mailto:` handler, so it can be the system mail client:
  a `mailto:` link anywhere on the machine opens the composer with the recipients, subject, cc,
  bcc and body the link carried.
- `Ctrl+Shift+1`, `Ctrl+Shift+2` and `Ctrl+Shift+3` jump to mail, calendar and contacts. They are
  keyed on the physical digit key, so they work the same on any keyboard layout.

## [5.2.0] - 2026-09-06

### Added

- Keyboard triage of a folder: with a message open, `e` archives it, `Delete` moves it to trash,
  `r` toggles read and unread, `s` stars it, and the arrow keys walk the reading pane up and down
  the list. Every one of them acts on the message on screen, so they follow a click on a row
  rather than needing a separate keyboard focus first.

### Changed

- Removing the open message -- from a keyboard shortcut or from its own archive, trash or spam
  control -- opens the next message instead of closing the reading pane, continuing the way the
  reader was already moving through the list and turning back at either end.

## [5.1.0] - 2026-09-06

### Fixed

- A to-do-only calendar (a task list) now stays out of the sidebar and the month view even when
  it already carried saved preferences of its own -- hiding one in an earlier version left it
  switched on and there was no way to tell that apart from someone having chosen it. Whether such
  a calendar is offered is now answered in one place, and a task list somebody deliberately
  switches on stays on.
- The manage-calendars dialog lists the calendars that hold events first and keeps to-do lists
  behind a "Show to-do lists" disclosure, so a server that keeps dozens of task lists beside a
  handful of calendars no longer buries them.
- Searching a short word now puts the messages containing that word above the ones that merely
  contain a longer word beginning with it -- searching for a word that starts several others no
  longer buries what you asked for under whatever arrived most recently. Partial words still find
  their matches; they just rank below the whole ones.

## [5.0.0] - 2026-09-06

### Reading a message

- A message that declares its own dark-mode support now opens on a dark canvas, and one that
  carries only inline styling is judged by the colours that survive: dark only when its own
  root-level styling sets background and text colour together, so it reads safely on either
  canvas, light in every other case. The per-message toggle still overrides either default.
- A message's own `<style>` block is sanitised and kept rather than discarded: dangerous
  declarations (positioning, stacking, transforms) are dropped with the same filter an inline
  style attribute already gets, `@import` is refused outright, and a remote reference anywhere in
  the stylesheet -- a background, a web font, a list marker -- is neutralised unless the sender is
  already allowlisted for remote images, exactly like a remote `<img>`. Media queries, including
  dark-mode ones, and `@font-face`/`@keyframes` survive; an oversized or malformed stylesheet is
  dropped rather than parsed.
- A sender's own `@media (prefers-color-scheme: dark)` rule now actually applies in a genuinely
  dark browser rather than being silently dropped. A `<style>` tag that is the very first thing in
  a message -- an ordinary shape for a template that opens with its dark-mode rules before any
  visible markup -- was being parsed into the document's `<head>` rather than its `<body>`, and
  only the body was ever kept.
- A reply's own quoted original collapses behind a "Show quoted text" control by default, the
  same treatment the composer already gives an outgoing quote -- detected from a `type="cite"`
  blockquote or an ordinary mail client's own quote class, so an unrelated blockquote a sender
  wrote on purpose is left alone.
- Find text inside the open message: ctrl+F, or a control beside the message's other icons, opens
  a small search field over the message, highlights every match in the rendered content, and steps
  between them with Enter/Shift+Enter or the arrow keys. The browser's own find cannot reach inside
  the message, so this is the only way to search one.

### The message list

- A touch drag no longer fights scrolling: a vertical swipe scrolls the list exactly like any
  other page, with no drag ghost and nothing picked up, while desktop drag-and-drop is unchanged.
  A genuine long press on a touch device instead selects that message and enters multi-select.
- Selecting messages on a phone is no longer a dead end. There is no reading pane to put bulk
  actions in on a phone and no hover controls on a row either, so a selection made there had
  nothing that could act on it; the bulk actions now appear as a bar under the list.
- Select-all is now offered in a threaded folder, not only the flat view -- it selects every
  message in every matching conversation server-side, without loading them, and a single
  always-visible checkbox above the list both starts and clears a whole-folder selection.
- A quick filter (subject, sender, recipient) scoped to the open folder sits beside "Group by
  conversation". It is the same search mechanism the search page uses, so a filtered row carries
  every ordinary action -- star, archive, spam, trash, mark read/unread -- rather than being a
  read-only preview. Clearing it restores the folder exactly as it was.
- A new spam review screen lists every message the classifier currently calls spam with no ruling
  yet, across every account and folder including Junk. A thumb up confirms it; a thumb down
  corrects it and, for a message the pipeline already moved to Junk, moves it back to the inbox.
  Accept-all and reject-all apply the same to everything currently listed.
- Opening a search result lands the list on that message in its own upper third, wherever it sits
  in the folder. Previously it selected the message but only ever loaded the newest page, so a hit
  from months back was never reached. A window opened this way grows in either direction as you
  scroll, and a live arrival while it is open surfaces as a "N new -- jump to latest" banner rather
  than silently reshaping the window under you.
- Marking a message unread now sticks, from the reading pane's header and from the row in the list
  alike. Opening a message marked read while it was on screen, so the header and the row disagreed
  for a full round trip; the row's own control was additionally undone by the read-on-open
  behaviour the header's button was already protected from. Reopening a message left unread marks
  it read again on that fresh look, rather than being remembered as already-read for the session.

### Compose

- Reopening a saved reply draft keeps its quoted original instead of losing it. The editor
  recognised its quote wrapper only by a marker of its own, which does not survive the round trip
  out to the mail server and back, so a reopened draft inlined the quote as ordinary content and
  the collapsible original was gone.
- A send can be taken back for a few seconds after pressing Send: an undo banner appears
  immediately, and the message only actually reaches the mail server once that window passes
  uncancelled -- closing the browser during it does not stop the send, since the composed message
  is held durably on the server the whole time, not in the browser. The window defaults to five
  seconds and is configurable (Settings -> Outbox), zero meaning send immediately as before. It
  applies to sends made through the interface; an agent's send through the MCP tool and the
  calendar's own invitation and RSVP messages go at once, since nobody is watching a grace period
  on their behalf.
- The compose panel can be resized by dragging its top edge, and expanded to fill the window with
  a button next to it -- both the new-message dialog and the inline reply box, which previously
  showed only a few lines with a long quote scrolled out of view below.
- An image can be pasted into a message: it appears inline, can be resized by dragging its corner,
  and reaches the recipient as a real inline attachment referenced from the HTML body, rather than
  a bare download or a giant embedded data URL several mail clients refuse to render. Deleting a
  pasted image removes the attachment along with it, so a sent message never carries an image
  nothing in the body still points at.
- Tables and checklists survive a paste from a web page or a notes app, as a real table and a real
  checklist rather than flattened text -- and a checklist now arrives at the recipient as one. A
  checkbox is a form control, which no mail client renders and which the outbound filter drops, so
  a ticked item and an unticked one used to arrive byte for byte identical; each item now carries
  a ballot box, ticked or empty, matching the markers the plain-text alternative already wrote.
  The toolbar gained a checklist button.
- Ctrl/Cmd+X with nothing selected cuts the whole current line, matching the convention most
  editors already use. Hovering a link shows its target, and Ctrl/Cmd-clicking one opens it in a
  new tab instead of only ever placing the cursor.
- A send with no recipient at all is refused when it is offered, with a message saying why,
  instead of being accepted and then failing on its own a few seconds later. A draft may still
  have none.

### Search

- Text search now ranks by where a match lands (subject, then subject-or-sender, then also
  recipient, then body) rather than by date alone, and its recall stage is a prefix match over the
  same index PostIMAP already maintains instead of a trigram scan over every message body -- a
  search that used to take twenty seconds now answers in single-digit milliseconds. A trigram,
  typo-tolerant fallback still exists, but only fires when that primary stage finds nothing on the
  very first page, and only ever looks at subject and sender, never body.
- Semantic search takes a Loose/Balanced/Strict control, persisted like the other search
  preferences, instead of an absolute similarity cutoff that moved with query length and language.
  Its retrieval also scans exactly rather than through an approximate index, which was
  occasionally returning an unrelated cluster of near-duplicate mail at a fraction of the right
  similarity.
- A new query visibly clears the previous one's results and shows a spinner every time, not only
  for the very first search of a session; the "load more" indicator sits inside the scrollable list
  rather than being clipped below it. Returning from an opened result lands back on the same row,
  at the offset it was left at.
- The folder scope picker can be cleared to nothing -- a real, distinct state that disables search
  with a prompt to choose at least one folder, rather than collapsing to an empty state that was
  sent to the server as "no restriction" and quietly unscoped the search.
- A message stored in two folders under the same header no longer permanently loses its place in
  semantic search results, and the coverage figure reports what search can actually reach rather
  than what merely has an embedding row.

### Calendar

- A dialog now renders at the width it asks for. The shared dialog component's own default was
  silently winning over every caller's override regardless of source order, because Tailwind emits
  responsive rules after plain ones; a `size` prop replaces the raw override at every call site.
- The manage-calendars dialog is redesigned around that fix: a calendar can be renamed in place,
  the row no longer duplicates the identity and invitation editing the Settings page already
  validates (it links there instead), and the dialog works at a phone width as well as a desktop
  one.
- A to-do-only calendar collection -- a Nextcloud task list, most commonly -- is hidden from the
  sidebar by default and never expanded for a month view, since there is nothing an event-shaped
  expansion could ever find in one. On an account whose collections are mostly task lists this is
  the difference between a month that answers in about two seconds and one that exhausts its
  expansion budget and returns no events at all. It can still be shown deliberately from the
  manage-calendars dialog.
- A month view that does exceed its expansion budget now says so, both in the response and as a
  warning next to the month title, rather than looking exactly like an empty month.
- Scrolling the month view no longer leaves the rest of the application unresponsive. Each month
  scrolled past fetches its own chunk, and those requests ran to completion even after their rows
  had scrolled away -- on a calendar with a few thousand objects, enough of them to occupy every
  connection the browser has, so the next thing clicked simply never reached the server. A chunk
  whose row is gone is now cancelled.

### Contacts

- Fixed the contacts screen never loading, and everything else in the application stalling while
  it tried. The sender-photo index parsed and decoded every contact's embedded photo on the request
  thread with nothing yielding the event loop, so a real address book blocked every other request
  in the process for as long as the scan ran. The scan now runs on a bounded worker pool with a
  timeout, and no longer decodes a photo's bytes at all -- a contact's `photo.url` points at this
  application's own endpoint, fetched only for a contact actually on screen and cacheable
  afterwards, instead of an inline `data:` URI computed for every row whether or not anything
  displayed it.
- Sender avatars now appear against a large address book at all. The lookup read every card
  through a full vCard parser, which spends its time on exactly the embedded photo the scan does
  not want, so on a book of a few hundred photo-carrying contacts it ran out of its own budget and
  returned an empty result -- silently, every five minutes forever, leaving every avatar as
  initials. It now asks each card only the two questions it has and takes addresses from a column
  that is already parsed, which makes reading a card between seven and thirty times cheaper
  everywhere contacts are read. A scan that does still run out of budget returns the part of the
  book it reached and says so, rather than returning nothing.
- Scrolling and paging a large address book no longer stalls unrelated requests: a page of contacts
  is read off the event loop, as the avatar lookup already was. On a page of two hundred
  photo-carrying contacts, an unrelated request that touches nothing went from waiting up to fifty
  seconds to a third of a second.
- Contacts can be browsed and filtered by group, the way an address book's own groups work in
  Nextcloud and elsewhere: a card's own categories and a group card's own members both appear as
  filter chips beside the address-book filter.
- A page of contacts is the length it asked for. Group cards were dropped after the database had
  already applied the page limit, so any page containing one came back short and the client's idea
  of where the next page started disagreed with the server's.
- A group vCard no longer appears in the contacts list or in search results looking like a person
  with no address.
- A contact whose name starts with an accented letter is filed under that letter. Ä, Ö, Å and Ü
  were bucketed under "#", which put a second and third "#" heading in the middle of the alphabet
  while the names themselves sorted with the A's, O's and U's.
- Searching a large address book opens at the top of the results rather than somewhere in the
  middle of them, and clearing the search returns to the top of the list.

### Live updates

- Every write to a table this application owns now reaches a second open browser live: account
  preferences (emoji, spam toggle, folder order), a folder's own preferences, application settings,
  sending identities, the rules document, acknowledging a notification, a calendar's colour,
  visibility or linked identity, the identity-to-calendar mapping, and a rule's own tag on a
  message. Each of these previously changed only for the browser that made the change, with
  everywhere else waiting on a reload or an incidental cache expiry. The mapping was the worst of
  them: a second tab kept the revision its own next save is checked against, so that save was
  refused as stale rather than merged.
- A spam verdict -- the model's own classification, or a correction submitted through the thumbs
  up and down -- announces itself live. The event this depends on was fully wired to be received
  and never once emitted.
- Which writes have to announce themselves is now derived from the code rather than tracked by
  hand, so a write added later that tells nobody fails a test instead of being discovered in use.
  Where a write deliberately stays quiet, what a second browser sees instead is recorded beside it.
- A send stays resolvable under the same id from the moment it is accepted, whether or not it
  spends a few seconds staged for the undo window first: `GET /outbox` lists a still-staged send
  alongside real outbox rows, and the row that eventually reaches PostIMAP's outbox table carries
  that same id rather than a new one. A send inside its undo window and its cancellation are
  announced live too, so a second viewer's outbox agrees with the first's throughout.
- The message list endpoint gained an `around` parameter: a page centred on a given message, half
  newer and half older, with a cursor in both directions -- the server capability behind opening a
  search result and landing on it.

### Security and privacy

- A sender could write this application's own internal style-preservation attribute directly,
  rather than have the sanitizer produce it -- and once that sender was allowlisted for images, the
  restore path spliced the stored value back in as raw markup with every CSS filter bypassed. The
  sanitizer now strips those attribute names from a sender's own input, and restoring a preserved
  stylesheet re-runs the same declaration filter rather than trusting the stored value. The
  message-quote endpoint had a second route to the same defect, for any sender at all: it restored
  a preserved stylesheet before the sanitizer ever ran rather than after.
- A message's own stylesheet could target `:host`, `:host-context()` or `:root` and switch off the
  containment that keeps its other styling inside the reading pane -- no allowlisting needed. Those
  selectors are now dropped along with the escaping declarations the sanitizer already refuses.
- An emailed invitation auto-imports when one of the account's own identities is among its
  attendees -- a line an attacker writes themselves -- and its recurrence rule was stored
  unvalidated. A dense enough one never finishes expanding and strands the calendar's expansion
  pool permanently after a few page loads. The rule is now refused before it is ever stored, on
  both the automatic import and the manual confirmation, and again on read for anything already
  stored -- quarantined for a person to review rather than silently dropped. A rule bounded by its
  own small `COUNT` is still accepted, since that caps the cost regardless of frequency.
- Nothing checked where a state-changing request came from. Most endpoints were accidentally safe
  from a browser-mediated cross-site write, but the send endpoint parses its multipart body by
  hand, and multipart crosses origins with no preflight. A write whose `Sec-Fetch-Site` is
  `cross-site`, or whose `Origin` does not match this application's own host, is now refused.
- A contact's embedded photo could declare an arbitrary content type for the raw bytes streamed
  back by its own endpoint -- a hostile record in a shared or imported address book could have this
  application serve markup from its own origin. The declared type is trusted only when it is one of
  the image types this application produces itself, and the actual bytes are sniffed otherwise.
- The "images blocked" banner did not count a legacy `background=` attribute among what it had
  blocked, so a message whose only remote reference was a table background reported nothing
  suppressed -- and that attribute was never restored for an allowlisted sender at all. Both now
  match every other remote reference.
- The thread endpoint the reading pane actually uses restored an allowlisted sender's remote
  content unconditionally, with no way to ask for the pre-image state the message-detail endpoint
  already supports; it now accepts the same `load_images` parameter, defaulting to the behaviour it
  already had.
- Several restrictions that cost rendering fidelity and bought nothing are lifted. A message's
  stylesheet may use `transform`/`translate`/`rotate`/`scale`/`perspective` and `position: sticky`
  -- with a sender no longer able to argue with its own containment, none of these can leave the
  box a message is rendered into any more than a margin can. `position: fixed`/`absolute` and every
  other stacking and offset property genuinely change what box content resolves against, and stay
  refused. An `id` cannot collide with anything of this application's own inside an isolated shadow
  root, so a long newsletter's in-page links to its own headings now work. And the structural tags
  the reading pane already accepts (figure, details, summary, section, nav and the rest) are no
  longer unwrapped server-side before reaching it -- the two allowlists now match exactly, and a
  test keeps them matching, since whichever is stricter silently decides what a message may
  contain.

### Mail transport

- Runs against PostIMAP 1.9.1, which fixes a sync that could end the whole transport service rather
  than failing one collection. A large address book -- a few hundred contacts carrying embedded
  photos -- against a server that closes the connection after each response was enough to reach it,
  and it wrote no error anywhere: the process simply died, which from the outside looks like an
  account that never finishes its first sync.

## [4.0.0] - 2026-09-05

### Added

- Search can be scoped to exactly the folders and fields you mean, and remembers the choice --
  the query text included, so opening a result and pressing Back returns to the same search.
  Opening it offers a folder picker (every folder selected by default, with a select-all; there
  is deliberately no way to deselect down to zero, which would search unscoped rather than
  nothing) and toggles for subject/from/to/body -- both enforced by the query itself, not filtered
  afterward, so a scoped search stays scoped across every page. Matching is fuzzy rather than a
  plain substring test (a typo still finds the message; pg_trgm's `word_similarity`, left out for
  an `@` token since two unrelated addresses sharing a domain score higher on it than a genuine
  typo does), results are always newest first with no sort control, and the list virtualizes and
  pages as you scroll rather than loading a mailbox's worth of results up front. A switch turns on
  semantic search instead -- the folder picker stays, the field toggles disappear, since there's
  one embedding per message and nothing to scope by field
- The compose dialog, reply box and draft editor share a rich-text editor: a small toolbar plus
  Markdown input rules, so typing `# ` makes a heading and `**bold**` makes bold while typing.
  Pasted formatted content keeps its formatting instead of arriving as literal HTML source, and a
  reply or forward embeds the original message as a collapsible, correctly rendered quote rather
  than a lossy line-by-line text dump. The editor scrolls inside its own bounded box instead of
  growing the dialog or the reply box without limit, and every composer surface now has a close
  control that asks whether to save a draft or discard when there is unsaved work -- previously
  the reply box had no way out at all, and the compose dialog's own close discarded silently
- Compose can send an HTML body alongside the plain-text one: `POST /api/outbox` sanitises
  `body_html` for safe sending (a small, mail-client-safe tag vocabulary; no class or style
  attribute survives from the input) before it reaches the outbox row, and requires `body_text`
  alongside it. `GET /api/messages/:id/quote` turns a message's raw body into the shape the
  composer renders locally for a reply, forward or reopened draft, for sending -- a `cid:` or
  other locally-meaningful reference is dropped rather than left broken, and a remote image is
  rewritten to the same privacy placeholder the reading pane uses (restored only once its sender
  is allowlisted), so quoting a message never fetches its images without consent. Sending
  restores whatever placeholder remains, so the quote a recipient sees still carries the original
  image regardless of this account's own allowlist
- Replying now sends from whichever of the account's identities the original message was
  addressed to, rather than always the starred default; a fresh compose still uses the default. A
  sending identity is selectable in the composer whenever an account has more than one
- `tests/setup/large_mailbox.py`: bulk-seeds a mailbox of any size directly into the messages
  mirror, for tests that need mailbox scale (virtualized scrolling, bulk selection) rather than
  mail content. Opt-in -- nothing runs it unless a test calls it -- and fast enough to be usable:
  a thousand messages in about 1.5s, fourteen thousand in 25-30s, one bulk INSERT rather than a
  loop over individual round trips
- `GET /api/accounts/{account_id}/messages/selection`: mints a "select all matching" snapshot --
  an instant and a count from one statement, so the two can never disagree. A bulk action's
  `scope` now carries that instant back as `snapshot_at` (required), so mail arriving after a
  selection was agreed to is never swept into a destructive action the user never saw
- A bulk action may now name `ids` and `scope` together, acting on their union -- a predicate
  selection plus a row outside it the user ticked by hand. Naming the same id in both `ids` and
  `scope.exclude_ids` is rejected rather than picking a winner silently
- Message list rows carry `mirrored_at` (when the row entered the local mirror), the field a
  selection snapshot compares against
- A mail row's hover controls now float over the row instead of reserving space in its layout --
  the sender, subject and preview keep the row's full width whether or not the pointer is
  anywhere near it. Keyboard focus on a row reveals the same controls
- Selecting mail is now a predicate (a "select all matching" scope, minted server-side) plus
  explicit ids layered on top of it, rather than only an enumerated id set -- checking a folder's
  checkbox no longer requires loading every message in it first, and a selection stays exact
  across a scroll that unmounts and remounts rows. Shift-click extends a range from the last
  plain or ctrl-click, ctrl/cmd-click toggles a single row, and a plain click on a row's text
  abandons the selection and opens that message
- With more than one message selected, the reading pane is replaced by a bulk panel offering
  read/unread, star, archive, junk, trash and move-to-folder; a destructive action against a
  "select all" scope confirms with the count first, since it cannot be undone the way an explicit
  selection's toast can
- A row's Junk control now moves the message to the Junk folder unconditionally; correcting the
  model's spam verdict is its own control, since the two are different actions that happened to
  share one icon before
- Hovering a folder in the sidebar replaces its unread count with a menu offering mark-all-read
  and emptying the folder; emptying confirms with the message count first, since it destroys
  every message in it on the server with no undo. Renaming is deliberately not offered -- IMAP's
  rename also renames every child folder, so it cannot be a single-row update
- The reading pane's own action row now also carries star, download as .eml, mark read/unread
  and a verdict-correction control alongside archive, junk and trash
- Dragging a multi-message selection onto a sidebar folder now moves the whole selection in one
  request rather than looping a move per message
- A row action in threaded mode names its scope (the thread's latest message) in its tooltip,
  rather than leaving it to guess at now that bulk selection sits beside it
- A predicate-based bulk action ("select all") or a folder-wide menu action shows a heads-up that
  it may take a while on a large folder -- the write itself is one statement over however many
  rows match, resolved server-side before the request returns
- A provider API key can now be entered, replaced and cleared from Settings -- a masked field per
  provider with its own Save and Clear, rather than only through the API directly
- A message can be switched to a dark canvas from a toggle in its header, remembered per message
  across reopening it

- The chart declares a `startupProbe`. Migrations run to completion before the application
  process starts, so nothing answers any port while one is in progress; a migration outlasting the
  liveness budget was killed and restarted from the beginning rather than converging

### Changed

- A contact carries a list of websites rather than a single one. `url` on a contact is now `urls`
  in the API, the MCP tools and the response schema — a breaking change for anything reading that
  field
- Settings groups into labelled sections -- Appearance, Mail, Calendar, and AI & automation --
  instead of one unlabelled scroll of cards. Everything calendar-related lives together (the
  invitations panel and the event-duration setting used to sit on opposite sides of the page);
  the AI & automation tabs are AI, Semantic search, Retry and Pipeline, matching the categories
  the server actually has, with a note pointing at the pipeline page for spam detection and rules
- The calendar invitations panel replaces its one-column-per-linked-calendar table with a chip
  picker per identity, so the number of calendars in an account no longer decides the width of
  the page

### Removed

- `GET /api/health/live`. Liveness is answered by a plain socket on its own port instead, so a
  deployment whose probe names that path must drop it and let the chart's own liveness probe
  apply -- otherwise the probe fails every check after upgrading and the pod restart-loops

### Fixed

- A toast announces itself to a screen reader. The stack had no role and no live region, so a
  failed write said nothing at all to anyone not looking at that corner of the screen
- A calendar can be chosen as the default for new events again. The setting existed and
  everything downstream of it worked, but no value could ever be stored: a setting whose default is
  `null` had its expected type inferred from that `null`, so the only value it would accept was
  `null` itself, and the save failed with a type error naming `NoneType`
- A contact whose stored photo cannot be decoded answers 404 rather than 500. A server that
  truncates a long photo on write leaves the card holding an unusable one indefinitely, and the
  photo index still advertises it -- so every row rendering that sender asked again and got a
  traceback
- The mail list holds the reader's scroll position when a message leaves the folder from
  somewhere above them (a classification run, a rule, a drag) while they are scrolled deep in --
  previously only mail arriving at the very top was compensated, so any other row count change
  above the reader tugged the view by roughly one row
- A bulk action spanning accounts in the unified view now acts on every account the selection
  touches, not silently on whichever one the interface happened to have selected
- An SSE-driven mail list refresh patches the affected row(s) directly instead of invalidating
  and refetching every already-loaded page -- a folder scrolled deep no longer turns one arriving
  or changed message into hundreds of requests
- Live-update events (a message arriving, changing or leaving a folder) are collected and applied
  in bounded batches rather than one at a time -- a bulk action fires one such event per affected
  row, so a whole-folder action no longer turns a single click into thousands of individual
  requests. A bulk action's own completion refresh now resets the affected list instead of
  replaying every page it had loaded, for the same reason
- A bulk mark-read/unmark-flag no longer reports every requested message as affected when some
  already carried the requested flag -- only rows that actually changed count
- A mail selection is now scoped to the account, folder (or unified folder) and threading mode it
  was made against. Switching to a different folder, account or unified view, toggling threading,
  or navigating away to another part of the app and back, clears it instead of leaving the bulk
  toolbar up and actionable against the folder now on screen -- previously a "select all" or a
  hand-picked set of rows survived every one of those, and confirming a destructive bulk action
  from a different folder acted on the one it was made in
- Shift-click now always extends the selection to the row clicked, never deselects it -- ticking a
  row off with ctrl-click and then shift-clicking further along previously painted the whole range
  with that one row's now-unticked state, silently dropping rows that were already selected
- The bulk panel's destructive-action confirmation now names the action it is about to take ("Move
  to trash", "Move to Junk", "Move to <folder>") instead of always reading "Delete permanently",
  the confirm dialog's own default leaking through for every action it serves
- Switching to the unified view now selects its first folder automatically, the same way a
  single account's own inbox already is -- previously the list area read "No messages in this
  folder" until a folder was clicked by hand, indistinguishable from a folder that really was empty
- An account that has never completed a sync pass (a wrong host or credentials) now shows its
  error in the mail view itself, reading the same account-health signal the Accounts page already
  used -- previously the mail view showed "Loading folders..." forever with no indication why
- Emptying a folder confirms with the same count the request enforces, minted once and shown to
  the user before the confirmation dialog opens, rather than a client-cached folder count compared
  against nothing -- a stale count now fails with a clear error instead of silently deleting
  however many messages actually resolve
- The bulk panel's "Move to" works from the unified view again: it no longer calls the
  single-account folder-order endpoint with the literal account id "unified" (a 422 on every
  open), and a cross-account selection resolves each account's own folder id for a shared unified
  folder name instead of sending one account's id to another
- A bulk action no longer silently drops a ticked row whose account can no longer be found in a
  list cache (a live-update splice, a preceding action's cache reset, an evicted query) -- the
  account a row belongs to is now recorded on the selection itself when it is ticked, not
  re-derived from the cache at action time
- `refetchOnWindowFocus` and `refetchOnMount` no longer replay every already-loaded page of a
  deeply-scrolled mail list -- alt-tabbing back to the browser, or remounting the list, previously
  bypassed the bound already guarding the live-update path and could turn one refocus into
  hundreds of requests. A side effect worth knowing: past that same bound, a list no longer
  catches up on new mail by any of the three triggers, including switching to another folder and
  back to it, since the cached pages survive that unobserved (a full page reload does catch up,
  as does any bulk action anywhere completing)
- A message's `<title>`, `<head>`, or similar document-structure markup no longer renders as
  visible copy at the top of the message. Stripping such a tag kept its text and hoisted it into
  the body -- correct for a stray inline tag, wrong for one that was never meant to be read
- An image with no sizing of its own, or one declaring an implausible size, is now bounded to the
  reading pane in both dimensions rather than only the one a plain `max-width` already caught
- The navigation rail has a Mail entry between Search and Calendar, so there is a way back to the
  mail view from anywhere else in the application
- The account/folder tree in the sidebar only renders on the mail view. It previously rendered
  underneath the contacts view's own list panel as well, where it served no purpose
- Opening a contact whose birthday is a partial or missing date (a year-less birthday is a real
  vCard shape, not a malformed one) no longer crashes the whole page. The card now renders
  everything it can and stays quiet about a birthday it cannot confidently parse
- The liveness probe answers from a plain background socket on its own port, independent of the
  application's event loop. A handler that blocks that loop (heavy concurrent load, a bug) no
  longer risks the pod being restarted for merely being busy — only a genuinely dead or hung
  process fails it now
- Readiness (`/api/health`) checks the database again, and reports what it saw. A pod that had
  lost its database entirely -- a rotated password, Postgres down, a pool permanently exhausted --
  stayed Ready and kept taking traffic it could only answer with errors. The check is bounded by
  `server.readiness_timeout_seconds`, and a timeout counts as busy rather than broken, so a merely
  loaded pod stays in the Service; only an explicit failure takes it out. The response carries a
  `database` field naming which of the three cases applied
- The calendar month view no longer costs several seconds per request regardless of how much it
  returns, and no longer holds up every other request while it works. A long-running recurring
  series (a daily reminder set up years ago is all it takes) was re-walked from its own start
  once per probe by the window-narrowing guard against pathological expansion, multiplying an
  ordinary series' cost by the number of probes; a single bounded call now pays that walk once.
  Expanding every visible calendar's recurring series is also run off the event loop, so a slow
  month view no longer starves every other request sharing the process — including the
  liveness check, which is what pulled the pod out of service
- Unchecking a calendar in the sidebar actually hides its events now, and checking one shows
  them again immediately. The checkbox itself already wrote the change; nothing told the events
  query to refetch under the new visibility, so the previously-cached month kept rendering as if
  nothing had happened
- The sidebar's calendar checkbox is tinted with the calendar's own colour rather than always
  the theme's primary colour — it renders as a plain button, not a native input, so `accent-color`
  never had any effect on it
- The manage-calendars dialog is a compact list instead of every calendar permanently showing
  all twelve palette colours as a row of swatches, which pushed the name into an ellipsis and
  forced the dialog to scroll sideways as well as down. Each calendar now has a single colour
  swatch that opens the palette in a popover
- A calendar can now be hidden from the sidebar and the event editor entirely (in the manage
  dialog), independent of the sidebar's own per-view visibility checkbox — two levels rather
  than one flag serving both
- The event editor's Calendar picker offers only enabled calendars, so it is not as long as the
  full list a deployment with many synced collections would otherwise show
- The week view's header shows the week number in brackets after the date range, the way the
  month view's own gutter already does
- Collapsing the sidebar rail on the calendar route no longer squeezes the mini-month grid and
  the per-calendar checkbox list into the icon-width rail, where the month's rows overlapped and
  the checkboxes lost their labels. That content now hides while the rail is collapsed and
  reappears immediately on expanding it
- A settings category the interface expects but the server didn't return now explains that the
  interface and the server may disagree on which categories exist, rather than saying nothing
  more than "No settings available for this category"
- Reopening a saved reply or forward draft carries its plain-text quote forward again -- it
  previously came back empty, so the two MIME parts of a resaved draft disagreed, and sending an
  untouched draft (nothing retyped) could fail outright since the text part had nothing in it at
  all while the HTML part still carried the quote
- A table pasted into the composer flattens to one paragraph per row with its cells kept apart,
  rather than run together with nothing between them
- The composer's To/Cc/Bcc field keeps its accessible name once it holds a chip -- its visible
  placeholder disappears at that point (correctly, next to a chip it would read oddly), which
  previously took the field's only name with it
- Double-clicking Send no longer queues the same message twice. The button's own disabled state
  was reacting to react-query's isPending a render late, which two clicks landing before that
  render both slipped past; the submission itself is now guarded directly
- Trashing (or archiving, marking spam, or otherwise moving out of its folder) any message in the
  conversation a reply or forward is in progress against -- not only the exact one it quotes, but
  any older message in the same thread the reader has expanded -- no longer discards that reply
  with no prompt. The action itself still goes through -- and remains undoable exactly as before
  -- but the reply box underneath it is no longer unmounted along with the reading pane's old
  content
- Search's folder picker only offers the account currently being searched -- picking a folder
  from another account produced a query that could never match, shown as an ordinary
  "No results found" rather than the account/folder mismatch it actually was
- Semantic search with no AI provider configured now says so, rather than showing the same
  empty state a genuine no-match search gives
- A recurring calendar series that takes too long to expand runs on its own bounded thread pool
  rather than the one every other background job shares, so a retried request against the same
  pathological object can no longer starve unrelated work by slowly exhausting shared workers
- A DAV account's "Synced" time no longer reads "Synced now ago" (or "Synced Yesterday ago") for
  a sync that just completed or completed yesterday
- A settings field's label reads as a sentence ("Default event duration minutes") rather than
  its raw key name
- A row's star (once flagged) and read/unread icon no longer sit in the hover-only group
  vertically centred across the whole row -- on a row with no snippet, that centring landed the
  group across the header line's own icons and timestamp, covering one or the other depending on
  which way the row happened to round. Both now live in the header line itself, in space reserved
  for them rather than floated over it
- Switching folders (or accounts, or the unified view's own folder) opens the mail list at the
  top rather than partway down it. The virtualized list kept its previous scroll offset across
  the switch and only clamped it to the new list's shorter scroll range, landing wherever the
  arithmetic of the two lists' heights happened to put it rather than resetting for what is a
  genuinely different list

- A sender's avatar -- in an open thread, in the mail list, in the unified view and in search
  results -- now shows their address-book contact's photo, when one matches. An embedded photo
  renders with no request of its own; a remote photo URL only renders once the sender is on the
  same allowlist that already gates the message's own remote images. Every list reads its rows'
  photos from one bulk lookup per account rather than a request per row or per sender scrolled
  into view
- A contact photo far larger than any reasonable upload is rejected server-side rather than
  reaching the vCard and the CardDAV server it syncs to unbounded
- Editing a contact's photo or categories now removes every existing line of that kind rather
  than only the first -- a card carrying more than one (legal, and produced by some servers) kept
  the extras around after a replacement
- A contact whose birthday is a real but unrecognized value (a stray Feb 29 outside a leap year,
  for instance) says so in the detail view and the editor instead of silently disappearing;
  editing an unrelated field and saving leaves it exactly as it was
- A shift-click extending a range selection in the contacts list no longer also selects the
  row's own text as a side effect
- The contact detail's edit and delete buttons have accessible names
- A multi-day all-day event no longer gains an extra day in a browser east of UTC, nor loses one
  west of it. An all-day date is zone-less and is now placed on the day it names rather than
  through the instant the server stores it as, in the month view, the day/week view and the event
  popover
- A calendar with no colour of its own (a freshly created CalDAV collection commonly has none)
  now falls back to a deterministic palette colour, keyed by the calendar's own id so it stays the
  same across a reload, instead of rendering transparent everywhere a colour is read
- A default calendar is selectable in Settings and used as a new event's initial calendar,
  instead of always whichever calendar happens to sort first
- The event editor now asks before discarding typed content on Escape, an outside click, the
  close button or Cancel, the same prompt the composer already has
- The DAV account card's sync timestamp no longer reads "Synced now ago" for a recent sync
- Creating or editing an event with an end before its start is refused with a readable error
  instead of silently accepted. A CalDAV server has no objection to an inverted range, but every
  range query the month view issues then excludes it -- the object existed on the server with no
  route back to it from this application. The editor's own Save button is disabled the same way,
  with the reason shown, from the moment the two fields disagree rather than only once
  submitted

## [3.1.1] - 2026-09-03

### Fixed

- The month view no longer repeats an event. A recurring occurrence wider than the window slices
  the expansion probes in — an all-day event on the first of the month worst of all — was returned
  once per slice it overlapped, so a birthday could appear seven times in one day
- `is_exception` reports whether an occurrence is actually overridden by a stored `RECURRENCE-ID`
  component, rather than being true for every event including non-recurring ones
- HTML message bodies render on a light canvas whatever the application theme is. Mail sets only
  half of the background/colour pair and the dark theme supplied the other half, unreadably in
  both directions: a sender's white background under our light text, and a sender's dark text on
  our near-black background. Plain-text bodies, whose wrapper this application generates itself,
  still follow the theme

## [3.1.0] - 2026-09-03

### Added

- Trash, archive and spam offer an "Undo" on their success toast, both from a single row and
  from the bulk toolbar, moving the affected message(s) straight back to the folder they were
  in — a compensating action rather than a delayed commit, the same shape a failed mutation's
  own optimistic rollback already uses
- A `ui` test layer (`tests/ui/`, `pytest -m ui`) drives the application through a real browser
  with Playwright, reusing the same testcontainers world the `e2e` layer builds for itself, plus
  `scripts/devstack.py` for running an independent, compose-less development stack per checkout
- **Identities** — a mail account's addresses to send as. `GET`/`POST /api/identities`,
  `PATCH`/`DELETE /api/identities/{id}`; at most one default per account, enforced at the
  database level. `POST /api/outbox` and the MCP `send_mail`/`draft_mail` tools accept an
  `identity_id`, falling back to the account's default identity and then to `accounts.imap_user`
  when it has none — an account that never adopts this table behaves exactly as before
- **Calendars and contacts**, mirrored the same way mail is (requires PostIMAP >= 1.6.0):
  `GET`/`POST`/`PATCH`/`DELETE` on `/api/dav-accounts` and `/api/calendars`, `GET`/`PUT
  /api/calendar/links` for the identity-to-calendar mapping, `GET`/`POST`/`PATCH`/`DELETE` on
  `/api/calendar/events` with recurring-series expansion and per-occurrence editing, `POST
  /api/calendar/events/{id}/respond` for RSVPs, and `GET`/`POST`/`PATCH`/`DELETE` on
  `/api/contacts` plus `/api/contacts/search` for the compose autocomplete. Every write to the
  calendars/contacts tables PostIMAP mirrors goes through `postimap/actions.py`, proven against
  the real `postimap_app` role, not just an owner connection
- **Invitation intake** — an emailed `.ics` attachment becomes a calendar entry on its own:
  `calendar/intake.py` reacts to a message arriving the same way the spam feedback listener does,
  resolves the recipient identity from the ATTENDEE list (falling back to To/Cc), and imports,
  updates, cancels or records a reply against the calendar_intake table's never-classify-twice
  gate. A UID already held anywhere is always updated in place rather than duplicated — the
  hand-imported case, and what keeps two of an identity's own addresses invited to the same event
  from producing two copies. `GET`/`POST /api/calendar/invitations` reads a parsed invitation with
  its intake status and candidate calendars, and imports one manually (optionally linking the
  calendar to the identity), for anything intake left unlinked or that dead-lettered

- `POST /api/addressbooks` creates an address book on the server, mirroring the existing
  calendar create endpoint -- previously only reachable by calling the internal action directly,
  now a route any API client can use
- The development stack runs Radicale, a throwaway CalDAV/CardDAV server, alongside the
  mail server -- `scripts/seed_dev.py` seeds a calendar and an address book on it directly,
  so a fresh checkout shows real calendar data once a DAV account is added, the same as it
  already does for mail. `scripts/devstack.py`, the per-worktree equivalent, gained the same
  container and now seeds and links its own DAV account automatically, so a worktree has a
  real calendar to verify against without a manual step
- `tests/e2e/test_calendar_flow.py` and `tests/e2e/test_contacts_flow.py` drive the same
  real chain -- an object created through the API is verified to actually reach the server,
  and one added directly on the server is verified to reach the API after a sync. The `pg`
  layer's calendar and contact tests write PostIMAP's own parsed columns directly, since no
  live server ran in their world; these prove the assumption underneath that choice for the
  first time -- that a real sync produces those columns in that shape
- Every test/dev container this project's own tooling starts is now labelled with the PID and a
  liveness fingerprint of the process that started it, and every test session and
  `scripts/devstack.py` run sweeps and removes anything so labelled whose owner is confirmed
  dead -- never by age -- before starting anything of its own. Rootless Podman has no
  Ryuk-compatible reaper, so a run killed rather than exited cleanly previously left its
  containers running forever with nothing watching for them. `scripts/prune_orphaned_containers.py`
  runs the same sweep standalone
- The MCP server gains fifteen calendar and contact tools, mirroring the fifteen existing mail
  ones: `list_calendars`, `list_events`, `get_event`, `create_event`, `update_event`,
  `delete_event`, `respond_to_event`, `list_addressbooks`, `list_contacts`, `search_contacts`,
  `get_contact`, `create_contact`, `update_contact`, `delete_contact`. Each wraps the same
  `api/calendar_events.py`, `api/calendars.py` and `api/contacts.py` functions the REST endpoints
  call, so there is one definition of what creating or editing an event does. `create_event` and
  `update_event` accept a raw `RRULE` value, the full RFC 5545 vocabulary rather than a fixed
  preset, so an agent can express an interval, a weekday set, a count or an end date the same way
  the REST API already could
- Clicking a day in the month view opens it in the day view, and a week number down the left side
  of each row opens that week. Dragging inside the month grid itself is not offered -- it would
  need the pointer machinery to interact with the scroller's virtualisation, with no cheap way to
  be confident in it -- so this is how create, drag and resize become reachable from month view
  without dragging in it, since both already exist in day and week view
- `tests/ui/` gains browser-level coverage for an all-day event's exclusive end, invitation intake
  driven manually and automatically over real LMTP delivery (`tests/ui/test_calendar_invitations_ui.py`,
  new), editing a contact and finding it by a secondary email, and the phone layout's contacts
  page and month-view day tap. Two of the new tests describe correct behaviour this suite never
  asserted before and currently fail against real, unfixed defects rather than anything wrong with
  the test itself -- see `test_arriving_mail_holds_the_list_scroll_position` and
  `TestPhoneLayoutUi.test_contacts_page_has_an_add_control` in `tests/ui/test_mail_actions_ui.py`

### Fixed

- An action on a message already in its target folder (marking spam already in Junk as spam
  again, archiving something already in Archive, an explicit move onto the current folder, and
  the bulk variants of each) no longer strands the row mid-move. `move_message()` and
  `move_message_bulk()` wrote `imap_uid = NULL` unconditionally, and PostIMAP only enqueues a
  sync when the folder actually changes, so nothing ever cleared it and the row spun forever.
  Both writes now skip a message already in the target folder
- Dragging a message onto a folder moved it to the folder above the one under the pointer,
  because the default rectangle-intersection collision detection compared the dragged row's
  height against the shorter sidebar items. Drag-and-drop now uses pointer-position collision
  detection, and dropping a message back onto its current folder is a no-op rather than a request
- `scripts/seed_dev.py` stamps each delivery with the current date and a fresh Message-ID. The
  fixtures carry dates from the year they were written, so the corpus arrived older than
  `pipeline.live_max_age_days` and was never classified — the development stack came up with
  spam detection apparently dead. A repeated Message-ID had the same effect on a second run.
  `--keep-dates` delivers the fixtures verbatim
- Archiving a message returned "No archive folder found for this account" on any server that
  never advertises IMAP SPECIAL-USE, even with a folder literally named Archive present.
  Resolving trash/archive/junk/inbox now falls back to matching a well-known name for the role
  when no folder carries the flag
- The pipeline queue's worker loop never passed its own `max_attempts` setting down to
  `claim_batch`, so a row that crashed the worker process itself before ever reaching the
  retry-vs-fail decision was reclaimed and re-claimed forever instead of eventually stopping
- The dev image's `/api/health` check could report the container healthy for minutes after a
  file-watcher reload crashed at startup. `--reload` pre-binds the listening socket once and
  reuses it across every worker generation, so a dead worker still leaves 8080 accepting
  connections; a plain `curl -sf` with no timeout of its own can hang on a response that never
  comes rather than failing. The check now bounds curl with `--max-time` and checks more often,
  so a dead worker is reported unhealthy within seconds instead of minutes

- Switching to a second mail account no longer strands the message list on the previous
  account's folder. The folder list keeps the previous account's data on screen while the new
  account's own folders are still loading, and the sidebar's inbox auto-selection picked a
  folder from that stale, wrong-account data the moment it saw none selected yet -- so the
  account switcher and the sidebar's folder badges correctly showed the new account while the
  message list stayed on "No messages in this folder" until a folder was clicked by hand.
  Auto-selection now waits for the new account's own folder data before picking one
- Editing an event keeps the timezone it is bound to. An edit carries its times as instants, and
  those were written back with whatever offset they arrived with -- so a named zone was replaced
  by a bare UTC stamp, or by an invented offset name the object defined no timezone for. On a
  single event that only loses a label, since the moment is the same either way. On a repeating
  one it is not: every later occurrence resolves against that zone, so a weekly 09:00 meeting
  quietly became 08:00 from the end of October, after an edit that only meant to rename it
- A calendar event whose details cannot be loaded says so, with the reason, instead of showing a
  spinner that never stops
- An event created in the calendar is stored at the time that was entered. The editor sent a UTC
  instant together with the browser's own zone, and the API binds the reading it is given to the
  zone it is given -- so an event entered at 10:00 in Berlin was stored, and shown, as 08:00.
  Editing was never affected, since an edit sends no zone. A browser in UTC could not see it
- Clicking an event that carries a timezone opens it again. The identifier naming one occurrence
  carried no zone of its own, so resolving it back to a moment in time assumed UTC and looked for
  the occurrence a whole offset away from where it is -- the popover, the Edit and Delete
  controls, the Delete key and the MCP tools all reached that occurrence by exactly that
  identifier, and all of them got "not found" for any event a real CalDAV server stores. An
  occurrence identifier is now an absolute instant wherever it is read, and an exception this
  application writes names its occurrence in the series' own zone rather than in no zone at all
- Retyping a date in the event editor no longer replaces the calendar with an error screen.
  A single digit typed into the year segment left the field holding a value the control could
  not parse, and the error that followed reached the page's error boundary, taking the editor
  and everything typed into it with it
- A bulk action (archive, trash, spam, move) that the server reports as failed no longer shows a
  success toast with an Undo. The endpoint answers 200 even when it did nothing, carrying the
  reason in an `errors` field the bulk handler never read -- it now surfaces that failure the same
  way the single-row actions already did, and a response that moved fewer messages than requested
  (without failing outright) shows "N of M", not the full count
- Retry, pipeline and semantic settings whose defaults are whole-number floats (`base_delay_seconds:
  1.0`, say) can now be saved. Their form field renders as a plain number, and JSON has no way to
  write a literal `1.0` for the JS number `1` -- the API rejected the resulting int on every save of
  an untouched field. Settings now accept an int wherever a float is expected. A settings save that
  fails for any reason also now shows a toast naming why, rather than leaving the form showing the
  edited value with the old one still stored and nothing said about it
- Choosing a recipient suggestion by arrow-down-then-Enter adds that recipient again. Enter commits
  the highlighted item by clicking the DOM node the combobox finds at its own index, and that
  registry is only populated for an item that names its index -- ours never did, so the item
  highlighted correctly (arrow keys, `aria-activedescendant`) but Enter's click found nothing there,
  silently doing nothing while clearing the field's typed query on the way out
- The recipient field's suggestion list no longer opens with nothing in it. It appeared as soon
  as the field was clicked and stayed up for any typed text, covering the Subject field beneath
  it with a hint -- so a click aimed at Subject landed on the hint instead, and had to be made
  twice. The list now opens only when there is a contact to choose
- That also restores the rest of the compose form to screen readers while a recipient is being
  typed: an open suggestion list takes everything outside it out of the accessibility tree, which
  put Subject, the message body and both buttons out of reach for as long as the list was up --
  which, until now, was the whole time
- `test_compose_and_send_shows_a_toast_and_reaches_mailpit` asks for the account fixture it
  needs. It relied on another test in the module having created it first, so it failed when run
  on its own
- The event editor tells the truth about who it will mail. It asked whether an event had an
  organiser at all rather than whether that organiser is you, so an event you organise fell
  through as though it were someone else's -- its delete confirmation and its recurring-scope
  prompt both stayed silent about the cancellation going out, and saving an edit mailed every
  guest an update with no prompt at all. All three now compare the event's organiser against the
  identity its calendar is linked to, and name the guests before anything is sent
- The event editor's Calendar and Repeats controls show the calendar's name and the repeat's
  label rather than the raw identifier and the raw RRULE behind them
- The calendar renders correctly for a browser whose timezone or date differs from the machine
  that built the application. Pages are prerendered to static HTML at build time, so today's
  column, the current-time line and the date the whole view is anchored on were baked from the
  build machine's own clock -- a browser on a different day hydrated against markup for another
  one and React rebuilt the tree, losing the toolbar's click handlers on the way. The calendar
  view and its sidebar now render once the browser has them
- Opening New event before the calendar list has arrived no longer leaves Save disabled for
  good. The editor read its default calendar out of that query once, in a state initialiser and
  in an effect keyed on the sheet opening, neither of which runs again when the query resolves
  afterwards -- so on a slow load the calendar stayed empty with nothing said about why
- Dragging an event in the day or week grid no longer opens its popover on the values the drag
  has just replaced. Beginning a move captures the pointer on the chip, and a captured pointer
  retargets the click derived from the release back to that chip wherever it ends up, so every
  drag also fired the chip's own click handler. The click a real drag derives is dropped; a plain
  click still opens the popover
- Choosing an option from a dropdown in the event editor no longer closes the editor. The event
  popover dismissed itself on any pointer press outside its own DOM subtree, exempting the editor
  and the confirmation dialogs by name -- and a dropdown renders its options into a portal of its
  own, matching neither, so the press that chose a calendar or a repeat unmounted the popover and
  took the editor down with it before Save could be reached. The popover now leaves dismissal to
  whichever layer it has opened on top of itself
- Clicking an event in the day or week grid no longer writes to it. The drag hook committed a
  move on every pointer press-and-release with no check that anything moved, so a plain click
  bumped the event's version and truncated its stored seconds -- and for an organized event, sent
  an "Updated:" notice to every guest on every click. A release is only committed as a move when
  the position actually changed
- Dragging one occurrence of a recurring series in the time grid no longer silently moves the
  whole series. The drag never asked which occurrences the change applies to, so the master's
  start moved and every occurrence followed it, with the dragged occurrence itself vanishing from
  where it had been. A drag on a recurring occurrence now opens the same scope prompt an edit from
  the popover already asks
- Pressing and dragging on empty time-grid space now opens the event editor prefilled for that
  range instead of doing nothing, or, had the surface actually been hit, creating an untitled
  event with no editor to fill it in. The grid surface compared the pointer's target against
  itself by strict identity, so a press anywhere except its own four edges -- which is everywhere,
  since the hour lines are its children -- never started a create-drag at all
- The event editor now sends `tz` (the browser's own IANA zone) when creating a timed event, so a
  recurring series created from the interface keeps its wall-clock reading across a DST change
  instead of drifting an hour -- the API has honoured `tz` since it was added, but the editor
  never sent it
- An all-day event created from the editor is no longer stored zero-length. The editor's date
  fields show the *inclusive* last day (matching how a person picks an end date), converted to the
  exclusive `dtend` RFC 5545 requires only where the request is actually built; toggling All day
  now seeds that day from the browser's own local time rather than the instant's UTC date, which
  could be a day off late in the evening in a positive offset
- The editor now shows a recurring event's actual repeat, and can remove it. `GET
  /calendar/events` and `/calendar/events/{id}` gained an `rrule` field the editor reads to
  initialise the Repeats select -- previously every event read "Does not repeat" regardless, and
  choosing it sent nothing, so an existing series could never be turned back into a single event.
  Removing a repeat now sends `rrule: ""`, distinct from omitting the field entirely (which
  `ical.py` already read as "leave the existing rule alone")
- Editing an event from the interface now actually saves. The editor sent an `attendees` array on
  every update -- an empty one when there were none -- and the backend's own guard against
  changing attendees rejected it outright, so renaming, moving or retiming an event from the
  editor always came back a `422`; the attendees field is no longer editable there, matching the
  API. Every occurrence carries its own `recurrence_id` once expanded for display, recurring or
  not, so a non-recurring event's edit was also sent with a populated `recurrence_id` and no
  `scope`, which the backend rejects independently of the attendees fix -- `recurrence_id` is now
  only sent alongside `scope=this`. And clicking Save closed the event popover before the click
  could complete, because the popover treats any pointer press outside its own DOM subtree as a
  request to close, and the editor's own sheet renders into a portal outside that subtree
- An event created with a named timezone now carries the `VTIMEZONE` definition RFC 5545 requires
  alongside any `TZID` that references it. Previously only the reference was written -- this
  application resolves it against its own zone data regardless, so the gap round-tripped silently
  here, but the object went to a real CalDAV server and into invitation mail exactly as malformed,
  where another client may reject it or fall back to a different zone
- `scripts/devstack.py` now verifies its own teardown against the container runtime instead
  of trusting that its cleanup calls landed, and refuses to report a clean stop while any of
  its own containers are still running. A container whose own stop call raised previously
  unwound the rest of the stack without leaking visibly -- the process still exited zero,
  nothing printed a warning, and the container just sat there
- Creating an event with `tz` now actually binds `dtstart`/`dtend` to that named IANA zone --
  previously the field was declared on the request and silently discarded, so the stored event
  only ever carried a fixed UTC offset regardless of what `tz` said. The given wall-clock reading
  is kept; only the zone it resolves against changes, the same way `DTSTART;TZID=...` behaves on
  every other CalDAV client. `all_day` and an unrecognised zone name are both refused with `400`
  rather than silently ignored or accepted into a nonsensical object
- Editing an event's `attendees` or `tz` now answers `422` instead of a `200` that reports
  success while changing neither. `PATCH /calendar/events/{id}` never applied either field --
  a caller renaming the attendee list, or setting a timezone, got a confirmed write back with
  nothing actually different underneath. Changing who is invited needs its own `REQUEST`/`CANCEL`
  sends, the way create and delete already give attendees, and `tz` has no settled meaning apart
  from `dtstart`/`dtend`, which already carry the instant -- rejecting outright rules out the one
  shape that must never happen, the same way `scope=following` already is rather than silently
  treated as `scope=this`
- An RSVP whose outbox row has aged out of retention now reports `outbox_status: "unknown"`
  rather than `"pending"` -- the status an active, in-flight send uses. A genuinely pending row
  can become `"sent"` or `"failed"` on its own; a row that no longer exists never will, so
  reusing `"pending"` for it was a claim that stayed wrong forever once made, and the interface
  read it as "still sending" indefinitely. `api/invitations.py` carried an identical copy of the
  same resolution logic and the same bug; it now calls the one definition in
  `api/calendar_events.py` instead
- The month view's header now always names the month the grid beneath it is actually showing, and
  `Today` reliably returns to today. Both could land on a date years away from what was on screen
  after a resize (a viewport change, a sidebar toggle, the phone/desktop layout switching):
  measuring the viewport and correcting the scroll position for the new row height were split
  across two effects, one reading `rowHeight` from React state rather than from the value the
  other had just computed -- state a layout effect cannot see until a later render. The correction
  landed against the *old* row height, and by the time the *new* one actually rendered there was
  nothing left recorded to correct it with
- Delete/Backspace with an event selected now opens its delete confirmation. The key handler and
  the popover owning that confirmation were not siblings in the component tree, so the key press
  reached a callback nothing was ever wired to and silently did nothing
- The month view now reads only what its window could contain -- a SQL predicate on
  `dav_objects.dtstart`/`dtend`/`is_recurring` instead of parsing and expanding every object in
  every visible calendar on every request, which cost seconds of blocking, single-threaded CPU
  (stalling mail with it) against a calendar of a few thousand events. `dtend` is `COALESCE`d to
  `dtstart` in that predicate, since PostIMAP only ever writes `dtend` from an explicit `DTEND`
  property -- a `DURATION`-only event, or the canonical single-day all-day
  `DTSTART;VALUE=DATE` with neither, would otherwise vanish from the calendar entirely, silently
- Editing an event with attendees now sends a `REQUEST`, the way creating one sends a `REQUEST`
  and deleting one sends a `CANCEL`. An edit previously notified nobody, so moving a meeting's
  time left every attendee's own calendar silently wrong
- Correcting a wrong CalDAV password on an already-running DAV account now reconnects it, the
  same `is_active` bounce mail accounts already get. Previously the account kept retrying the old
  credential until something else restarted it, so fixing a mistyped app password appeared to do
  nothing
- A calendar edit the server rejected in favour of a newer copy now shows as such on the event,
  instead of being filtered out of the event-level error entirely. A `412` conflict means the
  server's version already overwrote the one just written -- the single case where an edit was
  silently discarded was previously the one case excluded from view
- Invitation import now records a `pending` intake row before writing the calendar object it
  describes, promoted only once that write lands. Previously the row was written with its
  terminal status first, so anything interrupting between the two left a row saying e.g.
  `imported` with no object behind it -- and the never-classify-twice gate then made that message
  permanently unprocessable, while the UI read the row as a completed import
- Automatic import into a read-only calendar is now refused the same way the manual "add to
  calendar" flow already was, instead of silently dead-lettering on the server
- Editing an event as an attendee (not this calendar's own event) no longer advances `SEQUENCE`.
  `SEQUENCE` is the organizer's own version counter; bumping it locally made the organizer's next
  genuine update to the same event lose to it as stale and get silently discarded
- An invitation carrying both a `text/calendar` and an `application/ics` part now always picks
  the same one, instead of whichever an unordered read happened to return
- The archive/junk/trash folder name fallback now matches a namespaced mailbox
  (`INBOX.Archive`, `INBOX/Archive`) by its last path segment instead of only the full name, and
  picks the same folder every time when more than one candidate name is present (`Junk` and
  `Spam` both existing, for instance) instead of whatever order the database happened to return
- Deleting an identity no longer destroys the RSVP history it left behind: `calendar_replies`
  un-links the identity (`ON DELETE SET NULL`) the same way `calendar_prefs` already does,
  instead of cascading the delete onto every reply that identity ever sent
- A data migration rewrites any `calendar_intake` row already stranded at `imported` with no
  object behind it (the shape a pre-`pending`-status build could produce) to `pending`, so it is
  retried rather than staying permanently unprocessable
- `POST /api/calendar/invitations/{id}/import` is now what confirms a `pending_review`
  REQUEST/CANCEL: a `CANCEL` is applied as a cancellation rather than merged into the event's
  fields the way a `REQUEST` is (a `.ics` carrying `METHOD:CANCEL` commonly has little more than
  the UID and `ORGANIZER`, and would otherwise blank out the event it means to cancel), and
  `calendar_id` is no longer required for that case — the target is the existing object itself.
  `GET` on the same message now describes what that confirmation would actually do rather than
  what the automatic listener's own narrower reachability scope alone would see, so the two no
  longer disagree about which object a confirmation targets
- Creating a contact from the interface now actually works. The default address book was read
  on first mount, before address books had loaded, so every create sent an empty
  `addressbook_id` and was rejected -- the sheet stayed open with no error at all. It is now
  resolved once the sheet opens, and a failed create shows why, the same way the event editor
  already does
- Deleting an event from its popover, when you organise it and it has guests, now names how
  many will be told a cancellation is being sent, instead of the generic "cannot be undone"
  warning while silently mailing them anyway. Organiser detection compared the event's
  `ORGANIZER` against nothing at all -- true only for a purely local event with none -- rather
  than against the calendar's own linked identity
- The identity, invitations and server selects in Manage calendars now show a name instead of
  a raw stored value: an account UUID, an identity UUID, or the intake enum's own member name
  (`none`). Every `Select` there rendered its value verbatim with no label lookup. The Server
  select also never actually applied a value chosen from a still-loading account list -- a
  `Select` decides once, on its first render, whether it is controlled, and treats `undefined`
  then as "never controlled", so setting a real id once the list arrived changed the state
  without the trigger ever showing it
- Today, after navigating away in month view, now reliably returns to today's own weekday
  instead of landing on some other week's Monday, and the toolbar, the month grid's own header
  and the sidebar mini-month all agree on which month that is. The scroll listener wrote
  whatever week was passing under the viewport's top edge back into the shared date during
  Today's own animated scroll, repeatedly, overwriting the anchor date it had just been given
  before the animation settled; the mini-month, seeded once from that anchor, never followed
  it again afterwards
- The recipient field's arrow-down-then-enter now commits the highlighted suggestion instead
  of the raw typed text. Enter always turned whatever was typed into a chip regardless of
  whether a suggestion was highlighted, so a keyboard selection silently queued a nonexistent
  address that only failed once sent. Text that doesn't parse as an address is now named in a
  toast rather than either silently accepted as one or silently dropped
- Manage folders no longer offers Delete on a special-use folder (Sent, Trash, Junk, Drafts) --
  only INBOX, absent from that list entirely, was ever protected there; the rest showed the
  same destructive control and confirmation as any folder created by hand
- Mail arriving above a scrolled-away reader no longer pushes every visible row down by one.
  The virtualized mail list never told `virtua` a prepend had landed, so the size cache it
  keeps per row index stayed aligned to the old positions once the new row shifted everything
  after it -- the list now recognises a genuine prepend (mail arriving) apart from a page
  appended at the tail (older mail paging in) or a different list entirely (a folder switch,
  a threading toggle), and only then hands the render to the library's own prepend-shift mode
- A contact can now be created from a phone-sized viewport. The contacts page's mobile branch
  rendered the contact list or its detail and nothing else -- the editor sheet was mounted
  underneath, but nothing on that branch ever opened it
- Dragging out a time range in the day or week grid now opens the editor prefilled with that
  exact range instead of a fixed one-hour block rounded to the next full hour. The grid computed
  the real dragged start and length, then passed only the bare date onward, discarding both
  before the editor ever saw them
- The compose dialog's From select now shows the account's name instead of its raw id, once more
  than one account exists -- the same one-line cause and fix as the other rendered-a-raw-value
  defects already listed here, only visible with two or more accounts, which every fixture up to
  now had only ever seeded one of
- A provider outage no longer crashes the worker that was supposed to contain it. The circuit
  breaker's own suspension log passed a field named `name`, which collides with a reserved
  attribute the logging module already sets on every record -- so the log call itself raised and
  took the calling worker down, every time a provider became unavailable

### Security

- An emailed `METHOD:REQUEST` or `CANCEL` naming a UID already held in the calendar is never
  applied automatically now, whoever it claims to be from. Matching the incoming `ORGANIZER`
  against the stored object's own was tried first and does not actually authenticate anything: a
  co-attendee of the real meeting already holds both the UID and the `ORGANIZER` address, since
  both are lines in the same `.ics` they themselves received, so equality only raises the price of
  forging a change, it does not stop one. Every such message becomes a `pending_review` intake row
  a person confirms by hand instead (`POST /api/calendar/invitations/{id}/import`, unchanged for
  everything else) — the confirmation card shows the address the message actually came from next
  to the organizer it claims, and says plainly what accepting would do, so a forgery is obvious to
  a person without needing any header authentication. Previously any sender who merely knew an
  event's UID could silently rewrite, move or cancel it by emailing a matching UID with a higher
  `SEQUENCE`. A `REPLY` still applies automatically, gated on the replying attendee actually being
  the message's own sender (`unauthorized` if not) — the harm a forged one can do is a wrong
  attendance mark, not a moved or cancelled meeting, and requiring a click per RSVP would make a
  real meeting's replies unusable. A `REQUEST` naming a UID nothing holds is a genuinely new
  invitation and keeps importing on its own; the worst it can do is calendar spam, same as any
  other unsolicited mail. The automatic listener's UID lookup is also scoped to DAV accounts
  reachable from the receiving mail account's own identities, rather than every DAV account in the
  database — a person explicitly importing or confirming one message by hand is unaffected, since
  that lookup was never the unauthenticated surface
- Automatic invitation import now requires the identity to actually be an ATTENDEE, rather than
  falling back to being a To/Cc recipient. Being addressed is not being invited, and the fallback
  was also the easiest way to get an RRULE past a spam filter into the calendar in the first
  place, since intake runs before the message is ever classified. The manual "add to calendar"
  flow is unaffected -- a person choosing to import a specific message needs no identity
  resolution to know which calendar to use
- A recurring event's expansion is bounded regardless of how its RRULE (or RDATE) is spelled: a
  window is walked in progressively wider slices, counting real occurrences as they come back from
  the expansion library, and refused the moment more than a few thousand have been produced —
  rather than asking the library for the whole window in one call, which previously ran
  synchronously on the same process as mail sync, SSE and health checks. A single emailed
  `FREQ=SECONDLY` invitation, or one whose `BYHOUR`/`BYMINUTE`/`BYSECOND` widen a coarser `FREQ`
  to the same effect, or a large `RDATE` list, could freeze and OOM-kill the whole application for
  as long as the event stayed in the calendar; an earlier version of this fix inspected the
  RRULE's own text before expanding and missed exactly those cases (and introduced its own crash
  on a malformed body with a repeated `RRULE` line) — this measures actual output instead, so it
  is immune to how the danger is spelled. Creating or editing an event through the API still
  refuses `FREQ=SECONDLY`/`MINUTELY` outright as a cheap first line, and looking up a single
  occurrence by `RECURRENCE-ID` searches a one-day window around that occurrence's own timestamp
  instead of a six-year span. The month view also no longer fails as a whole when one calendar
  object cannot be expanded or parsed -- that object is skipped, not every visible calendar

## [3.0.0] - 2026-08-30

Supersedes 2.0.0, which could not add an account at all on a deployment connected as the
consumer role the chart prescribes.

### Breaking Changes

- **`DELETE /folders/{id}` now requires a `confirm_message_count` query parameter** matching the
  folder's current message count. Deleting a folder destroys every message in it on the mail
  server, irreversibly, and the browser UI's own confirmation dialog was never a REST-layer
  guarantee — an API or MCP client got none. A call without the parameter (or with a stale count)
  is now a `409` naming the folder's actual message count instead of deleting outright; repeat the
  call with that number to confirm
- **The `spam` settings category is gone.** `GET`/`PUT /api/settings/spam` now `400`. Nothing
  outside the one-time `0006_pipeline` migration ever read it: whether spam detection runs is
  `account_prefs.spam_enabled` (`PATCH /api/accounts/{id}`), and auto-move-to-junk /
  auto-mark-read are an ordinary pipeline `match` stage an account's own pipeline document
  configures
- **`pipeline.enabled` and `ai.enrichment_model` settings are gone** — neither had a reader; the
  pipeline document's own `enabled` field is the one that gates the runner

### Security

- **A crafted `style` attribute could put an event handler on an element the sanitizer had
  already approved.** A CSS tokenizer recovering from an unterminated string echoes the malformed
  text back, quote and all, and that text was spliced into the rewritten `style` attribute
  unescaped — so the attribute ended early and everything after it became markup the tag and
  attribute allowlist never saw, `onerror=` included. The browser client happened to strip it in a
  later pass, but `GET /api/mails/{id}` hands `body_html` to any API consumer with no such pass.
  Values are now escaped as they are written into the attribute, and a declaration whose value
  failed to parse is dropped rather than serialized back out.

- **A message could cover the entire application and steal every click on it.** The server-side
  sanitizer tried to strip `position`, `z-index`, `transform` and similar CSS declarations by
  matching the property name with a plain string split, which is not how CSS is actually parsed —
  a comment between the name and the colon (`top/**/:0`) or a hex escape inside the name
  (`p\6fsition:fixed`) both parse as an ordinary declaration in every browser and both slipped
  through untouched. Wrapped in a link, a message using either trick covered the whole viewport at
  the top stacking layer and turned a click anywhere in the sidebar into a navigation the sender
  chose. The same class of bypass also let a CSS `url()` reach the network for tracking purposes
  despite remote-image blocking being on, via the identical comment/escape trick hiding the
  function name. CSS declarations and `url()` references are now identified by parsing the value
  with a real CSS tokenizer instead of matching text, and a vendor-prefixed property such as
  `-webkit-transform` is now caught under the name it is a variant of. Independently of the parser
  fix, the email pane's shadow host now establishes CSS containment (`contain: layout paint`), so
  any future declaration that slips past the sanitizer is still confined to the message's own box
  rather than the viewport.
- **No response carried a Content-Security-Policy, `X-Frame-Options`, or any other hardening
  header**, so the application could be framed by any site (it has no login of its own by design)
  and had no defense-in-depth against a sanitizer bypass reaching script execution. Every response
  now carries a CSP (`frame-ancestors 'none'`, a strict `script-src` built from the exact inline
  scripts the current UI build ships, and an intentionally permissive `img-src`/`style-src` for
  legitimate remote images and message styling), plus `X-Content-Type-Options`,
  `X-Frame-Options`, `Referrer-Policy`, `Cross-Origin-Opener-Policy`, `Permissions-Policy` and
  `Strict-Transport-Security`.

### Fixed

- **Two queue concurrency changes arriving together could jointly claim more of the connection
  pool than it has**, starving the API of every connection — each read the committed budget before
  either wrote, so both saw room the other was about to take. The check and the write it authorises
  now happen in one transaction behind an advisory lock.

- **Upgrading a 1.0.0 database that had ever recorded a verdict failed outright.** Migration 0002's
  backfill sets `msg_key` and `from_addr` through a lightweight table construct that did not declare
  either column, so it refused to compile the moment there was a row to back-fill. Every test
  migrated an empty database straight to head, where the backfill loop never runs — the one shape
  in which a data migration cannot fail.
- **The same upgrade then aborted on the unique index it builds.** Duplicate AI verdicts are not an
  unlikely shape there: they are exactly what the 1.0.0 bug this migration closes was producing, so
  a deployment that needs the migration is the one most likely to carry them. Duplicates are now
  collapsed to the newest verdict per message and sender before the index is created.

- **Adding an account was impossible on the deployment the chart documents.** `accounts.state_error`
  and `accounts.capabilities` are PostIMAP's to write and carry no grant for a consumer, but neither
  was marked server-managed — and a nullable column with no default of any kind is still named in an
  ORM insert. So `POST /api/accounts` emitted them, and Postgres refused the insert for any
  connection holding `postimap_app` rather than owning the database. A development database connects
  as an owner, which ignores grants, so this worked everywhere except where it mattered. The
  restricted-grant sweep in `tests/pg/test_grant_boundary.py` now covers every write helper in
  `postimap/actions.py` — nine were absent, including this one — and fails if a helper is added
  without being added to it.

- **A message or folder change could arrive during the exact moment the live SSE stream
  finished replaying a reconnect, and never reach the browser again.** The stream's own bookmark
  was re-read from the live event counter right after handing events to the client rather than
  captured from what was actually delivered, so anything appended in that narrow window got an
  id the bookmark already considered seen — dropped permanently rather than delivered on the
  next tick, with nothing in the UI to say a change had gone missing. The live loop separately
  discarded a wake-up that arrived while it was mid-delivery instead of checking for it, which
  could delay (though not lose) a change by up to the keepalive interval.
- **`?account_id=` on the live-update stream matched nothing when the UUID was not lowercase.**
  The stream silently fell back to sending nothing but keepalives for that connection, with no
  error surfaced anywhere.
- **A bulk action over roughly 32,700+ messages (`POST .../messages/bulk-action`, by id list or by
  a whole-folder scope) returned a `500`.** Every batched write matched ids with an `IN (...)`
  list, which asyncpg refuses past 32767 bind parameters — exactly what "select all in this
  folder" or a large explicit id list sends on an ordinary long-lived mailbox. Matched with
  `= ANY(...)` (one array parameter regardless of list size) instead
- **`semantic.enabled`** (read by the embedding backfill reconciler) **had no entry in
  `SETTING_DEFAULTS`**, so it fell back to a value hardcoded in `embeddings/worker.py` and never
  appeared in `GET /api/settings/semantic`. It now has a proper default and is reported like every
  other setting. `semantic.concurrency` is gone instead — it had no reader
- **`POST /api/settings/import` skipped the type validation `PUT /api/settings/{category}` applies,**
  so `retry.max_retries: "banana"` was accepted and stored, surfacing only much later inside
  whatever worker first read it. Both endpoints now validate the same way and answer a type
  mismatch with a `400`; an import spanning multiple categories is all-or-nothing, rather than
  writing the categories before the bad one
- **An outbox attachment over `outbox.max_attachment_bytes` was read into memory whole before its
  size was checked,** despite the config file documenting the limit as enforced while the upload
  is being read. The read is now chunked and aborts as soon as the running total crosses the
  limit, which is what actually bounds memory for an oversized upload

- **A slow embedding call could get billed twice and push a good message toward `failed`.** The
  embedding queue claimed several messages at once under one shared lease, then processed them one
  at a time; a message waiting its turn could have its lease expire and be reclaimed by the same
  worker still busy with an earlier one, sending it back through the paid provider a second time
  and, if this repeated, toward a failure state with no error ever recorded — after which it was
  classified with no neighbour hints and nothing reported the degradation. The queue now claims one
  message at a time, the same way the pipeline queue already did.
- **Two background queues could each be configured within the database's own connection limit and
  still starve the web UI and API of every connection.** Each queue's concurrency was validated
  only against the pool's total capacity, never against what the other queue — or the HTTP requests
  sharing the same pool — already needed. Concurrency is now validated against every registered
  queue's combined demand, with a share of the pool reserved for requests
  (`database.reserved_for_requests` in `config/config.yaml`), and the ceiling reported by
  `GET /api/queues` reflects what is actually available to raise a queue to right now. Also applied
  on every startup, so a combination stored before this validation existed is clamped rather than
  applied as-is.
- **`setup_logging` cleared every handler on the root logger, including ones it did not install.**
  In a test session that takes pytest's own log capture with it, permanently, for every test that
  runs after the first one to boot the application — so an assertion on a log line silently stops
  asserting anything. It now replaces only the handler it installed itself.

### Removed

- **The embedding queue's per-request claim-batch-size control (`batch_size` on `GET`/`PATCH
  /api/queues`) is gone.** It never controlled the embedding queue's own claim size and had no
  effect on the pipeline queue at all — changing it did nothing observable. Every queue now always
  claims one row at a time, which is also what makes the fix above safe.


## [2.0.0] - 2026-08-30

### Breaking Changes

- **Application-level auth removed entirely:** `MAIL_VERDICT_API_KEY`, `require_auth`, `ApiKeyASGIMiddleware` and every `X-API-Key` check are gone from `/api/*`, `/mcp` and the SSE endpoint. The deployment model is an authenticating proxy in front of the application; the chart's `secret.apiKey` / `existingSecretKeys.apiKey` values are gone with it
- **Settings genuinely take effect at runtime:** the pipeline runner consults the current pipeline definition and settings on every claimed run, instead of only existing when spam was enabled or a rule list was non-empty at process start. Enabling spam, editing the pipeline, or switching AI provider/model/reasoning effort through the settings API changes behaviour on the next message, not the next restart
- **Default AI provider is now OpenAI**, default model `gpt-5.4-nano`, default `reasoning_effort` `none`. Anthropic remains fully supported via `ai.provider: "anthropic"`
- **Provider API keys move into the database, encrypted:** settable and reportable as present (with a last-four hint) through `PUT /api/settings/ai`'s `anthropic_api_key` / `openai_api_key` fields, never returned by any read. `ANTHROPIC_API_KEY` / `OPENAI_API_KEY` env vars remain a fallback. Requires `security.encryption_key` (`ENCRYPTION_KEY`, AES-256-GCM, 64 hex chars) — the same key format and, optionally, the same value PostIMAP uses for its own credential encryption
- **Config shrunk to infrastructure only:** `server.api_key` is gone; `security.encryption_key` is the only addition
- **Spam classification uses a strict JSON schema** (Anthropic's `output_config.format`, OpenAI's `text.format` with `strict: true`) instead of a loosely-requested JSON object, and every verdict now carries a one-sentence `reasoning` alongside the classification
- **Spam classification and rules are one pipeline.** `rules/engine.py`, `rules/executor.py`,
  `rules/enrichment.py` and `spam/pipeline.py` are gone. A message now passes through an ordered
  list of *stages* — `match` (a rule, generalised: the same condition tree plus a `verdict_is`
  condition, with the same effects) and `classify` (one structured-output model call, writing a
  verdict and nothing else — it no longer moves mail itself). `spam.auto_move_to_junk` /
  `spam.auto_mark_read` become a default `match` stage instead of a hardcoded side effect of
  classification. `settings.rules` and the `rules` settings category are retired; an existing
  deployment's rules and spam settings are migrated automatically, on first startup after
  upgrading, into the first pipeline revision (Alembic `0006_pipeline`) — a rule whose trigger was
  `mail.moved`/`mail.trashed`/`mail.deleted` cannot be migrated (the pipeline is triggered by
  message arrival only, see below) and is dropped with a startup warning naming it.
  `POST /api/mails/:id/feedback` and the MCP `submit_spam_feedback` tool are unaffected. `GET
  /api/rules` is gone; the equivalent read/observability surface is `GET /api/pipeline` (current
  definition) and `GET /api/runs` / `GET /api/mails/:id/runs` (one message's journey and why).
- **The pipeline reacts to message arrival only**, never to a folder move. The previous rules
  engine mapped every message *update* to a `mail.moved` trigger — including the update its own
  `move_to_spam` action had just made, since `origin` distinguishes PostIMAP from a consumer, not
  the classifier's own write from a user's. That made a move-triggered rule one edit away from
  looping on itself. Reacting only to `insert`/`origin=sync` removes the possibility rather than
  guarding against it; a folder move into or out of the junk folder is handled separately (below).
- **Spam feedback is recorded when a folder move contradicts the stored verdict, not by who moved
  it.** `spam/processor.py`'s `SpamEventProcessor` is now `SpamFeedbackListener`, and it no longer
  routes new mail to a verdict pipeline — only a folder-move update reaches it. Two bugs this
  fixes: the classifier's own move-to-junk effect used to log a "moved to spam" correction against
  the verdict it had just written (origin cannot tell "the app itself, right now" from "a user, a
  moment later"); and moving a message from Junk to Trash was recorded as "the classifier was
  wrong", when deleting spam is the ordinary outcome of a junk folder, not a correction. Excluded
  destination is trash; a verdict already agreeing with the move now produces no feedback row
  either way.
- **`VerdictRepository.has_ai_verdict_for_header` is gone**, replaced by
  `has_ai_verdict_for_msg_key(account_id, msg_key, from_addr)` — the never-classify-twice gate now
  keys on the durable identity (msg_key, §`verdicts.msg_key` below) plus sender, closing the same
  Message-ID-forgery bypass the durability index already closes at the database level.
### Added
- **Real-time sync per folder.** `PATCH /api/folders/{id}/prefs` takes `real_time`, asking PostIMAP to hold an IMAP connection open on that folder so changes arrive in seconds rather than on the sync interval, and the folder reports back on `idle_status`. Each watched folder costs one connection plus one for the account, and providers cap them per account — commonly around ten — so this is a budget to spend rather than a switch to leave on. Exhausting it is visible: the folder's status becomes `failed` and a notification is written. Folder responses also now carry `backfill_total`, the denominator that makes an initial sync's progress readable.

- **OpenAI as a first-class `SpamAnalyst` provider**, selected the same way as `anthropic`/`fake` via `ai.provider`
- **`ai.reasoning_effort` setting**, validated against the selected provider's supported levels at write time rather than failing on the next inbound message
- **`core/structured_llm.py`:** the one place a classification or enrichment request leaves the process — provider client resolution, strict-schema dispatch, and full-jitter exponential backoff (1s base, 20s cap, 5 attempts) shared by the spam analyst and rule enrichment
- **`core/errors.ProviderUnavailableError`:** a narrow exception for "no API key configured", so callers degrade on exactly that instead of a bare except swallowing a real request bug
- **`core/encryption.py` / `settings/credentials.py`:** AES-256-GCM provider key storage, decrypted fresh on every call rather than cached, so rotating a key or setting `ENCRYPTION_KEY` for the first time takes effect on the next call
- **`verdicts.msg_key`:** the durable identity a verdict is keyed on — the message's RFC
  `Message-ID` header when present, otherwise a hash of its envelope. A message with no header
  used to skip the never-reclassify gate entirely and be reclassified on every resync; the hash
  fallback closes that. `verdicts.from_addr` is recorded alongside it and folded into the same
  partial unique index, so a message forging another's `Message-ID` cannot inherit its verdict.
- **`queue/` package:** a Postgres-native work-queue engine, parameterised by table rather than by
  what it queues — claim with `FOR UPDATE SKIP LOCKED`, a lease reclaimed by an advisory-locked
  reconciliation timer, heartbeat, full-jitter backoff, a persisted named circuit breaker
  (`closed`/`open`/`suspended`, the last requiring an explicit probe to clear), a `NOTIFY`-based
  wakeup with a poll fallback, and a supervisor that reconciles a live worker count without a
  restart. `attempts` increments at claim rather than at failure, so a row that kills its worker

- **`GET/PATCH /api/queues`:** lists and changes a registered queue's state (`running`/`paused`),
  concurrency and batch size. A `PATCH` raising concurrency above what the database connection
  pool can actually support is rejected with `400` rather than silently serialising workers.
- **`queue_state` / `circuit_breakers` tables:** the persisted, restart-surviving half of the
  queue engine's operator state and circuit breaker health.
- **Folder creation and deletion.** `POST /api/accounts/:id/folders` creates a folder, joining onto
  a `parent_id`'s path with the account's own separator when given (IMAP has no parent concept);
  `DELETE /api/folders/:id` deletes one, refused outright for INBOX rather than dead-lettered
  later. Both require PostIMAP service_version >= 1.3.0, checked at request time the same way
  account deletion checks for >= 1.0.1. A small "Manage folders" dialog in the sidebar is the UI:
  create by name (optionally nested under an existing folder), delete with an explicit
  confirmation naming how many messages the deletion destroys on the mail server
- **Reopening and editing a draft.** Clicking a draft now opens it in the composer instead of the
  reading pane, with recipients, subject, body and reply threading restored. Saving or sending
  inserts a new outbox row naming the draft's `messages.id` via `replaces_message_id`, so PostIMAP
  appends the replacement and removes the superseded draft as one operation rather than an
  expunge-then-create with no ordering between them -- sending a reopened draft leaves no draft
  copy behind either. Requires PostIMAP service_version >= 1.4.0
- **`pipeline/` package:** the message pipeline runner. A stage returns declarative *effects*
  rather than writing SQL or a success flag — `MatchStage` (a rule, generalised) and
  `ClassifyStage` (spam/ham, one model call) ship today; a stage that raises `StageMisconfigured`
  fails the run permanently and names itself in `pipeline_runs.failed_stage`, `StageTransient`
  retries with full-jitter backoff, and `StageThrottled`/`StageUnavailable` suspend the run
  without burning one of its attempts and share the same per-provider circuit breaker
  `queue/circuit.py` already provides. Every effect (`Move`, `Trash`, `Expunge`, `SetFlags`,
  `Keywords`, `Tag`, `RecordVerdict`, `Notify`) is applied through a guarded UPDATE — the rowcount
  is the only thing believed, and a guard that fails records `not applied: message gone` in the
  run's trace instead of reporting success for a write that did nothing (`rules/executor.py`'s
  `move_to` handler used to do exactly that). `pipeline_runs` is the `pipeline` queue registered
  with `queue/manager.py`; `pipeline_revisions` is the append-only pipeline definition history,
  current = `max(revision)`.
- **`pipeline/enqueue.py`:** a live run is enqueued on `message`/`insert` with `origin = "sync"`
  only — never on an update, which is what stops the pipeline from ever reacting to its own
  writes. `pipeline_folder_state` records MailVerdict's own watermark (the timestamp a folder's
  first full sync completed, since `folders.initial_sync_done` is a boolean with no timestamp),
  and a reconciliation pass on a shared advisory lock finds live-eligible mail a listener
  reconnect missed. Reconciliation's SQL anti-join is on `message_id`, not the durable `msg_key` —
  computing the header's content-hash fallback in SQL would mean a second, driftable definition of
  the same key `database/msg_key.py` already owns — so the anti-join is a cheap pre-filter, the
  real dedup is `msg_key`'s unique constraint at insert time, and a conflict there (a UIDVALIDITY
  resync assigning a new row to already-run mail) repoints the existing run's `message_id` rather
  than being dropped, which is what makes the anti-join converge on the next pass instead of
  reselecting the same message forever.
- **`GET /api/runs`, `GET /api/runs/:id`, `POST /api/runs/:id/retry`, `GET
  /api/mails/:id/runs`:** the pipeline's observability surface — every run's trace, filterable by
  status/account, and re-queueing a failed one.
- **Semantic search.** Every message gets a `text-embedding-3-small` vector (subject, sender and
  the first 2000 characters of the body, HTML-stripped when there is no plain-text body; envelope
  only when the body was never fetched at all), stored in `message_embeddings` and indexed with
  pgvector's HNSW. `GET /api/embeddings/search` and the MCP tool `semantic_search_mail` find
  messages by meaning rather than exact words, alongside the existing full-text search rather than
  replacing it. `message_embeddings` is a queue in its own right (`queue/`): a backfill sweep is a
  self-advancing set-difference batch rather than a cursor, so it is resumable with no state and
  immune to a UIDVALIDITY resync recreating every message's id — an embedding row is keyed on the
  same durable `(account_id, msg_key)` identity as `verdicts`, joined back to `messages` at read
  time. `GET /api/embeddings/status` (and the MCP tool `get_semantic_status`) report coverage —
  encoded/pending/failed against the currently configured model — so a partial corpus is visible
  rather than inferred from search quietly returning less than expected. A model change is an
  ordinary re-embed, not a migration: old vectors are kept, coverage for the new model starts at
  zero and rises. New `semantic` settings category: `provider`, `model`, `content_chars`,
  `batch_size`, `concurrency`. Registers as the `embeddings` named queue, so start/stop/concurrency
  go through the existing `GET/PATCH /api/queues/embeddings`.
- **Embedding strictly precedes the pipeline.** `pipeline/enqueue.py`'s live-arrival handler now
  enqueues a `message_embeddings` row, never a `pipeline_runs` row directly; only that embedding
  reaching a terminal state — `done` *or* `failed` — opens the pipeline queue for it, in the same
  transaction as the write that moved it there (`EmbeddingRepository.write_result` /
  `.fail`, via `pipeline.enqueue.enqueue_pipeline_run_if_live_eligible`). A message whose embedding
  can never succeed is not stranded: reaching `failed` opens the gate exactly as `done` does, so it
  is still classified, just with no neighbour hints — the classify stage's trace says so.
  Reconciliation's gap-recovery pass now requires the same terminal embedding before enqueuing a
  run, so a listener reconnect cannot bypass the gate either.
- **Neighbour hints for `classify`, off by default** (`settings.semantic.neighbor_hints_enabled`,
  `neighbor_k`, `neighbor_min_similarity`). `pipeline/neighbors.py`'s `NeighborService` finds the
  k nearest past messages carrying a *human* label — an explicit user correction
  (`verdicts.source = 'user_feedback'`), or the folder a message currently sits in — and excludes
  every AI/rule verdict from the pool outright, so the classifier's own past verdicts can never
  become evidence for the next one (a wrong first verdict would otherwise compound: every
  near-identical future message sees a spam neighbour, agrees, and becomes another spam neighbour,
  which reads as consistency rather than the loop it is). Junk-folder membership and inbox
  membership are treated asymmetrically — Junk is strong spam evidence, sitting in the inbox is
  weak not-spam evidence, since a message may simply not have been dealt with yet — both stated
  explicitly in the prompt rather than collapsed into one label. No near-duplicate short-circuit:
  a close match is always still a hint, never a reason to skip the model call.
- **The pipeline configuration API**, `api/pipeline.py` — read/replace the whole definition
  (`GET`/`PUT /api/pipeline`, `PUT` carrying an optional `base_revision` for optimistic
  concurrency, `409` on a stale one), per-stage `POST`/`PATCH`/`DELETE /api/pipeline/stages` and
  `POST /api/pipeline/stages/reorder`, `GET /api/pipeline/stage-types` (each registered type's
  JSON schema, generated from the same Pydantic model `registry.build_stage` validates against, so
  it cannot drift from what a write actually accepts), `GET/POST /api/pipeline/revisions` history
  and restore, `GET /api/pipeline/health` (per-stage folder resolution against every account it
  applies to), and `POST /api/pipeline/test` / `POST /api/pipeline/stages/:id/test` — a dry run of
  the whole pipeline or one stage against an existing message, applying nothing. Validation is
  split on purpose: an unknown stage type, unknown effect, unknown condition type or duplicate
  stage name can never become valid later and are rejected outright (`400`, every problem
  collected at once); a folder reference that does not currently resolve is *accepted*, since
  folders appear asynchronously as PostIMAP discovers them — it is reported as a warning on every
  document response and stays queryable afterwards through the health endpoint.
- **`docs/api.md`:** the REST API reference — worked examples from an empty instance to a
  configured one, an endpoint-group overview, and the two things about the API most likely to be
  assumed wrongly: that there is no authentication at all, and that a pipeline write behaves
  differently from every other write when it names a folder that does not exist yet.
- **A `/pipeline` page**, so the pipeline is reachable from the browser rather than curl-only: two
  queue cards (state, depth by status, a concurrency stepper, pause/resume, a red border and the
  reason when a circuit is open); the stage list (order, type, enabled toggle, drag-to-reorder,
  unresolved-folder warnings inline) with an add/edit dialog generated from `GET
  /api/pipeline/stage-types`'s JSON Schema — a scalar property gets a real input, anything with
  structure (a condition tree, an effect list) gets a JSON textarea, so a stage type registered
  later needs no UI change; a failures table with per-row and retry-all; a live tail of the last
  fifty runs; a dry-run tester for the whole pipeline or one stage; and revision history with
  restore. Rules live here now — the settings page's Spam tab lost the toggles that only ever fed
  the one-time migration into the pipeline's first revision, replaced with a note pointing here.
- **Forward.** A reply-box button alongside reply/reply-all, prefilling the subject and a quoted
  body and carrying the original's attachments along — downloaded and re-attached client-side,
  no backend change needed since a forward is an ordinary `POST /api/outbox`. Deliberately sets
  neither `in_reply_to` nor `references`: a forward starts a new thread with someone new rather
  than joining the sender's own conversation.
- **`GET /api/messages/:id/raw`:** downloads a message's stored RFC822 source as a `.eml` file.
  `409` when `raw_source` is NULL because the message exceeded `storage.max_message_bytes` and
  was never fetched from IMAP at all, distinct from `404` for a message that does not exist.
- **The notification centre.** PostIMAP's `sync_notifications` — a durable, acknowledgeable record
  of a write that never reached the server, including a send that never left — is now surfaced:
  `GET /accounts/:id/notifications`, `GET .../unacknowledged-count`, `POST .../:id/ack`, `POST
  .../ack-all`, a `notification.new` SSE event, and a bell in the sidebar with an unread badge.
  Requires PostIMAP service_version >= 1.3.0, gated the same way folder CRUD is.
- **A confirmation before permanently deleting a message.** The reading pane offers "Delete
  forever" only inside Trash (everywhere else, the trash button is the reversible move it already
  was), behind the same confirm-dialog pattern folder deletion already used — now shared as
  `ConfirmDialog` rather than duplicated.
### Changed

- `RetryConfig.delay_for_attempt` uses full jitter (a uniform draw over `[0, cap]`) instead of a fixed exponential value; default `retry` settings changed to 5 attempts, 1s base, 20s cap
- The `classify` stage builds far more signal into the model call than the old spam analyst did:
  alongside sender/recipient/subject/body it now sends the relationship between the From header
  and everything around it — envelope sender (Return-Path) vs. From, Reply-To vs. From, and
  whether a display name embeds a different address — stated as facts, never pre-judged into a
  score. The model still gets no tools and one call per message.
- **PostIMAP pinned to 1.5.0**, which adds consumer-driven folder creation and deletion, durable sync notifications, per-folder IMAP push, a draft-replace column, and a per-folder backfill total that gives an initial sync a denominator. Insert grants are now column-level rather than table-level, so writing a PostIMAP-managed column is refused rather than silently accepted. The consumer contract version is unchanged, so every addition is additive.
- **PostgreSQL image now ships pgvector** (`pgvector/pgvector:pg18`), in both compose files and the test container. The stock image carries no `vector` extension, and pgvector is not a trusted extension so it cannot be added by an unprivileged role at runtime. Same major version and data directory as before, so an existing volume mounts unchanged. Deployments supplying their own PostgreSQL must provide the extension; on Kubernetes that means a vector-enabled image.
### Fixed
- **Attachments on an outgoing message are bounded by count and by total size**, not only per file. Each is held whole in memory to be composed, so a per-file limit alone was satisfied by many files that together were not. Both limits, and the per-file one, now live in the configuration file rather than as a constant in the handler.
- **A message can no longer cover the application.** A shadow root isolates styles but does not create a containing block, so `position:fixed` in a message resolved against the viewport — a message could paint over the whole interface, and wrapped in a link the renderer's own click handling turned a click anywhere into a navigation the sender chose. Positioning, stacking and transform declarations are now dropped; ordinary layout is untouched, and allowing a sender's images cannot revive them.
- **A plain-text message can no longer run script.** The plain-text render path escaped angle brackets but not quotes, and the linkifier places a matched URL inside an `href` attribute — so a URL ending in a quote closed that attribute and everything after it was parsed as further attributes, including an event handler. No HTML part was needed and hovering the message was enough. Since the application has no authentication of its own, that script inherited the whole API. Quotes are escaped, the URL pattern stops at one, and the result goes through the same sanitizer the HTML path uses.
- **Blocking remote content no longer depends on how the sender quoted their attributes.** The rewrite ran against the raw message, so an unquoted `style` or `background` slipped a pattern written for quoted ones — silently, because the rewrite simply did not fire. Sanitizing first normalises every attribute to one form.
- **The single-page fallback no longer serves files from outside the build directory.** One of its two branches checked containment and the other did not; appending `.html` to an attacker-supplied path does not stop it climbing.
- **A body that is not JSON returns 400 rather than 500.** The earlier fix caught field validation but not the parse itself.
- **A deleted folder disappears from the sidebar.** Deletion tombstones a folder rather than removing the row, and the ordered listing the sidebar reads did not exclude tombstones while the folder list did — so a deleted folder vanished from settings and stayed in the sidebar permanently, clickable and long gone from the mail server. The cross-account unified listing had the same gap.
- **Sending mail works under the real database role.** `outbox.error`, `sent_message_id` and `sent_at` are PostIMAP-managed and carry no insert grant, but the ORM named them anyway — they had no default of any kind, so nothing marked them as server-managed. The development database connects as an owner, which bypasses grants entirely, so this only appeared against the restricted role a deployment actually uses: every send and every draft would have failed with a permission error.
- **Folders that finished syncing before the pipeline existed now classify new mail.** The watermark separating historical mail from live mail is written from the single event that fires when a folder's first sync completes, so a folder already synced never received one — and without it every message arriving there was embedded and then found ineligible, so it was never classified, silently and permanently. The upgrade backfills those folders at upgrade time, which keeps existing mail historical and makes everything arriving afterwards live.
- **Remote content in CSS is blocked too.** Image blocking covered `img src` and the `background` attribute, but a `style` attribute reaches the network through `background-image`, `background`, `list-style-image`, `border-image`, `content` and `cursor` — so a tracking pixel written as CSS loaded on open, defeating the feature against any sender who knows that. Every `url()` is now neutralised rather than a list of properties being enumerated, the rest of the declaration is left intact so layout survives, `cid:` references are untouched, and allowing a sender restores the original without reviving a non-http scheme.
- **Outbox validation:** a malformed field now answers `422` and a supersede target that does not resolve answers `404`. Both previously reached the client as `500` — the body is validated by hand because the endpoint accepts JSON and multipart, so nothing was turning a validation error into a response, and the supersede column carries a foreign key whose violation was uncaught.

- **Verdict durability gate no longer skipped for headerless mail:** the partial unique index
  moved from `(account_id, message_id_hdr)` to `(account_id, msg_key, coalesce(from_addr, ''))`.
- **Contract-owned columns are no longer written.** `outbox.status`, `outbox.attempts` and `accounts.state` are managed by PostIMAP, but the ORM models carried Python-side defaults for them, which SQLAlchemy sends on every insert regardless of what the calling code specifies. The tables carry table-level insert grants, so those writes were accepted rather than refused, and only matched PostIMAP's own initial values by coincidence — a divergence would have left outbox rows the processor never claims, so mail would have stopped sending with nothing reporting an error.
- **Account health:** an account in `error` that has completed a full sync before is shown as `Retrying` rather than as a failure, since PostIMAP retries it unboundedly and it recovers on its own. Only an account that has never once synced is presented as needing attention.
- **Spam prompt:** removed the description of a `neighbors` input that is never sent, so the classifier is no longer instructed to weigh context it does not receive.
- `Outbox.status` and `Outbox.attempts` carried Python-side ORM defaults sent explicitly on every
  INSERT, even though neither column has an INSERT grant under the restricted `postimap_app` role
  -- every other pg-layer test connects as the database owner, where the extra columns are simply
  accepted, so the failure was invisible outside a deployment actually running under the granted
  role. `Folder.id`/`total_count`/`unread_count`/`initial_sync_done` carried the same latent defect,
  unexercised until this release's own folder-insert path. All five now use
  `server_default=FetchedValue()`, the pattern `Outbox.next_retry_at` already used
- **A rule move to a folder that no longer resolves used to succeed silently** (`rules/executor.py`
  logged a warning, returned, and the caller recorded `success=True` anyway). A `match` stage's
  `Move` effect now raises `StageMisconfigured` when its target does not resolve, which fails the
  run permanently with the unresolved reference named in `pipeline_runs.last_error` instead of
  quietly leaving the message unreachable.
- **Building rule/classify context no longer selects whole `Attachment` rows (including the
  `bytea` blob) to find out whether a message has attachments and what kind.** The pipeline's
  `MessageView` loader selects `content_type` only, and the message row itself never selects
  `raw_source`. At pipeline concurrency, the old query was an out-of-memory pod restart waiting to
  happen on any large-attachment mailbox, and it would have looked like anything but its cause.
- **A message with no `Message-ID` header used to be reclassified on every resync.** The old
  never-classify-twice gate checked `msg.message_id and await has_ai_verdict_for_header(...)`, so
  an absent header skipped the check entirely rather than falling through to it. The `classify`
  stage now gates on `verdicts.msg_key` (the header, or a content hash when there is none), which
  is defined and non-null for every message.
- **`body_contains` used to never match an HTML-only message.** The old rule context only
  populated `body_text`; `MessageView` strips `body_html` to text with `nh3` when `body_text` is
  NULL, so a `match` stage's conditions see the same body a newsletter's recipient does.
- **A stage that fails to *construct* — a `match` stage's config naming an unknown effect kind,
  most notably — used to raise an unhandled exception out of `registry.build_stage` instead of
  `StageMisconfigured`.** The pipeline runner has no handler for that, so it fell into the generic
  retry path and was retried up to `max_attempts` times before failing, exactly the noisy,
  hides-the-real-problem behaviour `StageMisconfigured` exists to avoid. `build_stage` now wraps
  construction in the same try/except as config validation.
- **Cursor pagination could repeat or skip a page.** The message list, threaded list and unified
  list all order by `received_at DESC, id DESC`; a cursor whose row had a NULL `received_at` (or
  whose previous page ended on one) either applied no filter at all — repeating the page it was
  meant to advance past — or excluded every remaining row, depending on which endpoint. Both
  followed from a plain `received_at < cursor` comparison, which SQL's three-valued logic treats
  as unknown, not false, whenever either side is NULL. `core/cursor.py`'s `after_cursor` builds
  the predicate PostgreSQL's own NULLS-FIRST-on-DESC placement actually needs.
- **A message list query pulled the full raw message and HTML body of every row.** `GET
  /accounts/:id/messages` and the unified equivalent `SELECT`ed the whole `Message` entity for a
  response that renders a sender, a subject and a 120-character snippet; `raw_source`,
  `raw_headers` and `body_html` are now deferred on every list query.
- **An attachment or `.eml` filename outside Latin-1 raised `UnicodeEncodeError` building the
  response**, turning a download into a `500`. `Content-Disposition` now carries both the plain
  ASCII-folded form and the RFC 5987 `filename*=UTF-8''...` form every current browser prefers.
- **A dropped SSE connection resumed blind.** A reconnect whose `Last-Event-ID` had fallen out of
  the in-memory ring buffer was told `connected` — the event a *fresh* connection gets, which
  nothing on the client treats as a reason to invalidate anything — instead of `resync`, the event
  `use-sse.ts` actually listens for. Everything that happened during the gap was silently missed
  until the next unrelated event landed. The server now sends `resync` in that case.
- **`folder_prefs.special_use_override` is now honoured by the pipeline itself, not only by the
  folder repository and the enqueue query.** The move-spam stage's `FolderResolver` and the
  runner's own `MessageView` folder load both matched the raw `folders.special_use` column only,
  so on a server that never advertises SPECIAL-USE, the default move-spam stage could never
  resolve a junk folder set only through the override — every spam message's run failed
  permanently, silently, with nothing to distinguish it from any other misconfiguration. Both now
  coalesce the override in, the same way `database/repository.py`'s `get_effective_special_use`
  already did.
- **Deleting INBOX no longer only checks the raw `special_use` column.** On a server without
  SPECIAL-USE, or a folder whose INBOX status is only known through
  `folder_prefs.special_use_override`, the guard never fired — deleting that folder destroyed the
  entire mailbox on the server, irreversibly. The check now also matches the case-insensitive
  `imap_name` IMAP mandates for every server, and the override.
- **A second message reusing the Message-ID of one already run no longer silently bypasses
  classification.** `pipeline_runs`' dedup key was `(account_id, msg_key, dedup_key)`, with no
  sender — the run-level dedup collapsed before `classify` ever reached the verdict table's own
  sender-scoped protection, so the second message got no run at all, and the conflicting insert
  repointed the first message's run row at the second message's id, making the first message's own
  run history disappear. `pipeline_runs` gains a `from_addr` column, folded into the same unique
  index the verdicts table already uses it in (Alembic `0008_pipeline_run_from_addr`).
- **A rule with a move-to-junk effect and no `RecordVerdict` of its own no longer manufactures a
  fake human correction.** The folder-move feedback listener recorded a `user_feedback` verdict
  whenever a move into junk did not already agree with `is_spam=true` — including when no verdict
  existed at all, which the listener's own reasoning had assumed could only happen for a genuine
  human drag. Any other stage with a move-to-junk effect (a "block this sender" rule, most
  obviously) produces that same no-verdict move for a reason that is not human, and there is no
  signal available here to tell the two apart — the classifier's own move-spam stage stays
  unaffected, since it always writes its verdict before its move commits. A correction is now
  recorded only when an existing verdict actually disagrees with the destination.
- **A condition leaf with more than one key silently evaluated only the first and ignored the
  rest**, `{"subject_contains": "x", "sender_domain": "y"}` reading as AND to anyone writing it and
  matching on `"x"` alone. Rejected outright at pipeline-write time now — `all` is the vocabulary's
  one way to combine conditions.
- **The `enrichment_tag` condition could never match.** Nothing in the codebase populates
  `MailContext.enrichment_tags`, so a stage configured with it silently never fired. Removed along
  with the dead `enrichment_tags` field, rather than left as a condition type nobody can make work.
- **A pipeline write's `base_revision` check could lose a concurrent writer's edit.** Reading the
  current revision and appending the new one were two separate round trips; two writers computing
  their edit against the same base both passed the check and both appended, with the later one
  silently winning — the exact race the `409` exists to prevent. `PipelineRevisionRepository
  .append()` now makes the check and the insert one transaction, serialized by an advisory lock.
- **The classifier's prompt fence did not hold against a message containing its own closing
  delimiter.** `json.dumps` escapes quotes and backslashes but not angle brackets, so a body
  containing the literal `</email_content>` could close the `<email_content>` fence the docstring
  named as the mitigation and inject text the model would read as outside the untrusted section.
  Every `<`/`>` in the embedded JSON is now replaced with its unicode escape before it is
  interpolated into the prompt, which is still valid JSON but can no longer spell the delimiter.
- **A message move can no longer target another account's folder.** Neither the single-message nor
  the bulk move endpoint checked that a client-supplied `target_folder_id` belonged to the
  message's own account; both now reject one that does not with `400`.
- **A bulk action's explicit id list was never checked against the path's account, and bulk
  expunge had no account check at all.** Both now resolve the supplied ids down to the ones that
  actually belong to the account and still exist, the same way a scope-resolved selection already
  did — an id from another account, or one already gone, is silently excluded rather than acted
  on.
- **A bulk action reported the number of ids it was asked to act on, not the number it actually
  changed.** `set_flags`, `set_keywords`, `move_message`, `move_to_trash`, `expunge` and their bulk
  equivalents in `postimap/actions.py` now return the row count their write actually touched, and
  `affected_count` reports that instead of `len(message_ids)` — a bulk action over ids some of
  which had already been expunged used to report success on all of them regardless.
- **Message detail and thread endpoints no longer pull the full raw message for every row.** The
  list endpoints already deferred `raw_source`/`raw_headers`; `GET /messages/:id` and `GET
  /messages/:id/thread` now do too, the latter having pulled it once per message in the whole
  conversation to produce about a kilobyte of JSON per row.
- **A suspended circuit breaker could never recover.** `try_probe` existed and was tested, but
  nothing in either worker loop ever called it — every path that could clear a breaker was gated
  behind `is_available()`, which stays `False` while suspended. A fresh install with no provider
  key configured, or a mistyped one, suspended the embedding breaker permanently: setting the key
  afterward through the settings API changed nothing, since embedding is what admits a message to
  the pipeline, classification stalled behind it too, and only a manual database update unstuck
  it. The embedding worker loop now calls `try_probe` itself when suspended, claiming exactly one
  row and letting its real provider call be the probe. `PATCH /api/queues/{name}` also accepts a
  `reset_circuit` flag for the operator's immediate manual recovery, rather than waiting out the
  probe interval.
- **The pipeline queue's circuit-breaker readout named a breaker nothing writes to.** The
  registration left `circuit_name` at the queue's own name, `"pipeline"`, while a classify stage's
  model calls trip a breaker named for the provider — and that name is the live `ai.provider`
  setting, so it cannot be captured once at registration either. A queue now registers either a
  fixed name or a resolver, and the pipeline registers one that follows the setting, so the
  reported circuit is the one a stalled queue is actually stalled behind.
- **The embedding queue's circuit-breaker readout was decorative.** Registering the queue left
  `circuit_name` at its default (the queue's own name, `"embeddings"`), while the worker's own
  `CircuitBreaker` writes to a breaker named for the provider (`"openai"`) — so the observability
  surface reported a breaker nobody ever tripped while the real one went unseen. Registration now
  names the same breaker the worker writes to.
- **A slow provider call could be reclaimed and re-run while the first call was still in
  flight.** Neither worker loop ever extended a claimed row's lease (`WorkQueue.heartbeat` had no
  production call site), and the OpenAI/Anthropic clients were constructed with no request timeout
  and the SDK's own default retries left on — so a call slower than its lease (30s for embeddings,
  120s for the pipeline) got its row reclaimed by the periodic reclaim pass and picked up by
  another worker mid-call. On the pipeline that duplicated a paid model call, and every reclaim
  also increments the row's attempt count, so a slow spell could drive a run to permanent failure
  while its original call was still going to succeed; on embeddings the worker that lost its lease
  computed a vector and discarded it. Both worker loops now extend their claimed row's lease on a
  fixed interval for as long as an item is being handled (`queue/worker_loop.py`'s
  `heartbeat_while`, reused by the pipeline runner's `default_worker_loop` and the embedding
  worker's own claim loop), and the OpenAI/Anthropic clients now carry a request timeout well
  inside the shorter of the two leases (20s and 60s respectively) with the SDK's own retries
  disabled in favour of the application's single, already-jittered retry layer.
- **A persistently retryable embedding failure retried forever, with no dead letter.** A
  connection drop, a 5xx or a timeout all refunded the row's attempt count and rescheduled it
  immediately (correct for a genuinely shared-resource throttle like a rate limit, where no queued
  item is at fault) — but the same uncapped path applied to a failure that keeps recurring for one
  specific payload, which never reached a terminal state and stalled that message's classification
  behind it forever. That class of error is now counted against the row's own attempts and capped
  by a new `semantic.max_attempts` setting, mirroring how the pipeline runner already caps a
  `StageTransient` failure — a rate limit alone stays uncapped.
- **A burst of PostIMAP events could spawn thousands of concurrent, unreferenced asyncio tasks.**
  The NOTIFY listener spawned one task per event per handler with no reference kept anywhere, so a
  sync burst ran unbounded concurrency against a connection pool of roughly fifteen, starving the
  HTTP handlers sharing it — and an unreferenced task is eligible for garbage collection mid-flight,
  which could silently drop the event it was dispatching. The listener now feeds a bounded queue
  drained by a fixed number of dispatch workers, so concurrency stays capped and every queued event
  is held by the queue itself until a worker picks it up.
- **A listener reconnect never told any client to resync.** `docs/architecture.md` documented this
  safeguard, but the listener's reconnect path only logged; the only `resync` event in the codebase
  came from a browser's own SSE reconnect replaying a stale `Last-Event-ID`, which never covers a
  browser whose SSE connection stayed up throughout the gap. Any NOTIFY fired while the listener's
  database connection was down is gone for good, so a client with a healthy stream could hold
  stale mail indefinitely. The listener now broadcasts a `resync` to every account once its
  connection recovers.

## [1.0.0] - 2026-08-30

### Breaking Changes

- **PostIMAP integration:** Entire IMAP sync layer (~4,700 LOC) replaced with the PostIMAP microservice — MailVerdict is now a pure PostgreSQL application, targeting PostIMAP's versioned contract (`contract_version` 1, service `1.1.0`)
- **`Mail` → `Message`:** Model renamed, table `mails` → `messages`
- **`uid` → `imap_uid`:** IMAP UID field renamed across entire stack; now nullable, `NULL` meaning an optimistic move is pending (surfaced in the API as `pending_sync`)
- **`is_read` → `is_seen`:** Read state field renamed across entire stack
- **DB-centric architecture:** API layer is now pure DB reads/writes — zero IMAP imports
- **`is_deleted` → `expunged_at`:** Message soft-delete moved from a boolean to a nullable timestamp, matching PostIMAP's own column rename
- **Fresh Alembic migration:** All migration history squashed to a single v1 baseline against an empty database (no upgrade path from pre-contract schemas — PostIMAP re-syncs from IMAP)
- **Folder counts:** Maintained by PostIMAP's own triggers
- **Semantic search removed:** Qdrant, OpenAI embeddings, and the `mode=semantic` search/MCP option are gone; full-text search (`websearch_to_tsquery('simple', ...)`) covers v1
- **LLM provider switched to Anthropic:** `openai` and `qdrant-client` dependencies dropped, `anthropic` added; default model `claude-haiku-4-5`, configurable via the `ai` settings category
- **Credential handling:** MailVerdict no longer encrypts anything — it always writes the contract's plaintext format (`0x00` prefix byte); PostIMAP encrypts credentials itself when its own key is configured. `MAIL_VERDICT_ENCRYPTION_KEY` and the `core/encryption.py` module are gone
- **Owned tables carry no foreign keys onto PostIMAP tables:** the consumer database role has no `REFERENCES` grant, and verdict history must outlive PostIMAP's retention purge of expunged messages
- **Config loader rewritten:** pydantic-validated, `${VAR}` placeholder resolution, arbitrary-depth `MAIL_VERDICT_<SECTION>_<KEY>` env overrides, fail-fast on missing required values (no more silently defaulted `cors_origins`)

### Added

- **`postimap/` package:** the only module that knows the PostIMAP contract — `contract.py` (version handshake), `listener.py` (LISTEN `postimap_events`, typed event parsing, reconnect/keepalive), `commands.py` (`postimap_commands` sync requests), `actions.py` (every contract write in one place)
- **Threading:** `messages.thread_id` is now mirrored and indexed; `GET /api/accounts/:id/messages?threaded=true` returns one row per conversation (latest message, `thread_count`, `unread_in_thread`), and `GET /api/messages/:id/thread` returns every message in the conversation across folders, ascending
- **Attachment streaming:** `GET /api/messages/:id/attachments/:attachment_id` streams from `attachments.data` with content type and a download disposition; inline `cid:` references in message HTML are rewritten to this endpoint
- **Outbox:** `POST /api/outbox` sends or drafts a message (JSON, or multipart when attachments are present) and `GET /api/outbox` lists outbox rows for the send/draft status view — inserting into `outbox` is the only way this application originates mail
- **Bulk actions:** `POST /api/accounts/:id/messages/bulk-action` applies one action to many messages, by an explicit id list or by a server-resolved scope (folder + read/unread filter + exclusions) — replaces the deleted server-side selection state
- **Folder preferences:** `PATCH /api/folders/:id/prefs` consolidates visibility, display name, unified name, and special-use override into the folder's one write surface
- **Read-time HTML sanitization:** `GET /api/messages/:id` now runs the nh3 sanitizer on `body_html` at read time — PostIMAP owns message inserts, so store-time sanitization is no longer possible
- **Search snippets:** `GET /api/search` highlights matches via `ts_headline` against the same coalesced subject/sender/body text the generated `search_vector` column indexes on
- **MCP tools:** `get_thread`, `list_mails`, `mark_mail`, `submit_spam_feedback`, `send_mail`, `draft_mail` — `send_mail` is the first capability letting an MCP client actually send mail through the outbox
- **Passive "moved out of junk" feedback:** `postimap_events` carries `old_folder_id` on a `folder_id`-changing update (PostIMAP 1.1.0); `spam/processor.py` records a correction when a move's source folder was junk and its destination isn't, the same path the explicit not-spam control takes. Only fires for moves made inside this application — a move made in another mail client is an expunge in the source plus a separate insert in the destination, not a `folder_id` change, so it carries no `old_folder_id` and no signal fires; documented in `spam/processor.py`'s module docstring
- **`is_truncated` surfaced:** oversized messages (over `storage.max_message_bytes`) are now distinguishable in the API
- **Verdict durability gate:** partial unique index on `(account_id, message_id_hdr) WHERE source = 'ai'` — an AI verdict is never reissued for the same message header, surviving both retention purge and a UIDVALIDITY resync
- **`FakeSpamAnalyst`:** deterministic, keyword-driven `SpamAnalyst` implementation for tests and API-key-free local development
- **`tests/setup/`:** testcontainers-based test infrastructure — container runtime bootstrap (rootless podman or a standard Docker/DinD socket, fails loudly with the fix command otherwise), pinned image tags, session-scoped Postgres + PostIMAP fixtures
- **`tests/e2e/`:** end-to-end scenarios against the full stack with the application in-process — account onboarding (including the assertion that a first sync of an existing mailbox produces zero verdicts), mail actions with one case asserted all the way onto the real IMAP server, and the compose flow with delivery asserted against a real SMTP sink
- **`tests/pg/`:** integration tests against a real Postgres + PostIMAP — Alembic migrating cleanly next to PostIMAP's own schema, the contract-version gate (pass and mismatch), and `postimap/actions.py`'s SQL round-tripping (move, expunge, flags, the verdict durability gate)
- **CI:** `lint`, `unit`, and `pg` jobs, with a `pg` job running the new testcontainers suite

### Changed

- All mail actions are direct SQL `UPDATE`s through `postimap/actions.py` — PostIMAP's own triggers propagate them to IMAP
- `postimap/listener.py` replaces the old custom `mv_message_notify` trigger — MailVerdict never installs DDL on a table it doesn't own
- Folder-changing actions (`api/mails.py`, `rules/executor.py`, `api/mcp_tools.py`) use the contract's `folder_id + imap_uid = NULL` move instead of a random negative `imap_uid` sentinel
- `verdicts` gained `account_id` and `message_id_hdr`; `create_verdict` now takes `account_id` and drops the removed `neighbor_ids` field
- Search config switched from `'english'` to `'simple'` to match `search_vector`'s own tsvector config
- `account_prefs.folder_mapping` dropped — `folders.special_use`, overridable per-folder via `folder_prefs.special_use_override`, is now the single source of truth
- `folder_prefs.subscribed` dropped (unused concept)
- Account update moved from `PUT` to `PATCH /api/accounts/:id`
- `GET /api/search` drops the per-result `score`/`source` fields and the response's `mode` field (fulltext is the only mode); results carry a `snippet` instead

### Fixed

- Account deletion (`DELETE /api/accounts/:id`) is a real, working `DELETE FROM accounts` — PostIMAP 1.0.1 added the grant, so no interim "disable instead" workaround was needed
- SQLAlchemy's default `Enum` column type persists a Python enum member's `.name`, not its `.value` — a raw-SQL predicate written against the value (like the verdict durability index's `source = 'ai'`) silently never matched. All three enum columns (`VerdictSource`, `TagSource`, `ImageExceptionType`) now explicitly persist `.value`
- Alembic's `env.py` called `asyncio.run()` internally, which fails when migrations are triggered from code already inside a running event loop (the pg-layer test fixtures); the pg-layer harness now offloads the migration call to a worker thread
- `postimap_info`'s actual primary key is `singleton` (a `BOOLEAN CHECK`), not `id` — the mapped model was wrong
- `outbox.next_retry_at` is `NOT NULL` with a server-side default in the real schema; the mapped column had neither, so SQLAlchemy sent an explicit `NULL` on every insert and every send/draft failed with a constraint violation. Caught by a pg-layer test seeding a real outbox row, not by unit tests against a mocked session
- The SSE endpoint answered 404, so every live update was dead. Starlette matches routes in registration order and a `Mount` claims every path beneath it, so registering `/api/events` after mounting `/api` left it unreachable and the interface sat on "Reconnecting..." indefinitely. A test now asserts the ordering
- Postgres 18 requires its volume mounted at `/var/lib/postgresql`, not the pre-18 `/var/lib/postgresql/data`; with the old path it refuses to start and reports the mount as unused, so neither the development nor the production stack came up
- The development app container never started: podman-compose places services in a pod and rejects `userns_mode` alongside it
- The development stack could not sync at all — its throwaway mail server presents a self-signed certificate, which PostIMAP correctly rejects by default. Certificate validation is disabled for development only; production validates
- **The `/mcp` endpoint had no authentication.** The API key is enforced per-router inside the mounted API application, and a mount is an ASGI boundary, so it never ran for the separately mounted MCP application — which exposes reading, searching, moving and sending mail. Now wrapped in ASGI middleware that checks the same key
- Editing an account failed with a permission error on any deployment using the restricted database role: the update path sent `imap_host`, `imap_port` and `imap_user`, which the contract permits only on insert. They are no longer updatable, and the interface says so — changing an IMAP host means removing the account and adding it again
- Readiness latched false permanently when PostIMAP had not yet created its contract row, so a pod installed alongside PostIMAP never became Ready. Readiness now re-checks until confirmed
- The event listener never reconnected once its connection closed. The keepalive skipped its probe on a closed connection instead of treating it as the reason to reconnect, so live updates, classification and rules all stopped silently until the process was restarted. Reconnection now retries with backoff
- Outbox status notifications could never fire: the event carried only the changed column names, never the status itself. The event now carries the row's current status and kind
- `mail.updated` refreshed nothing, because the event names the row `id` and the client read `message_id`. Open messages and conversations now refresh, and the conversation view is invalidated alongside the message
- `folder_prefs.special_use_override` was applied when listing folders but ignored when resolving trash, archive and junk, so on servers that do not advertise SPECIAL-USE the folder tree looked correct while every action failed. `account_prefs.spam_enabled` was documented as a gate but never read, leaving the per-account toggle inert
- The keyword-based analyst existed but nothing could select it, so spam classification required a live API key. The `ai` settings category now takes a `provider` of `anthropic` or `fake`
- An open server-sent-events stream blocked graceful shutdown indefinitely, so a process with a browser attached never exited on its own. Shutdown is now bounded
- `pytest -m pg` and `-m e2e` selected nothing: a `pytestmark` in a directory's own conftest does not apply to sibling modules, so the marker the docstrings described was never actually attached. Tests are now marked by the directory they live in

### Removed

- `sync/` directory (14 files, ~4,700 LOC) — replaced by PostIMAP microservice
- `jobs/` directory (3 files) — PostIMAP manages account state
- `sync_utils.py`, `folder_utils.py` — no longer needed
- `SyncQueue`, `SyncAudit`, `JobState` models
- `imap-tools` dependency
- Direct IMAP connection management (SyncEngine, SyncManager, SyncConnector)
- IDLE watchers (`sync/idle.py`), sync trackers (`sync/tracker.py`)
- OutboundProcessor (`sync/outbound.py`), ActionPropagator (`sync/actions.py`)
- `jobs.py` API endpoint (job state managed by PostIMAP)
- `semantic/` package, Qdrant service (compose + config), `core/openai_provider.py`
- `core/encryption.py`, `core/jsonb.py` (PostIMAP's jsonb columns are native jsonb now, no double-encoding to work around)
- `database/pg_listener.py` (replaced by `postimap/listener.py`)
- `api/selection.py` and its schemas (server-side per-account selection state; client-held selection + a bulk-action endpoint replaces it), `api/jmap.py` (placeholder)
- `devenv/` CLI, `docker/stalwart-*.toml`, `compose.test.yaml`, the Stalwart-based `tests/e2e/` suite and its container manager — replaced by the testcontainers-based `tests/setup/` and `tests/pg/`
- Committed E2E screenshots and result artifacts
- `POST /api/accounts/:id/test-connection` — there are no IMAP imports in this codebase; `state`/`state_error` on the account row is the connectivity truth surface
- `GET`/`PUT /api/accounts/:id/folder-mapping` and `POST .../folder-mapping/auto-detect` — `folders.special_use` plus the per-folder override was already the single source of truth these read from
- `PATCH .../folders/:id/visibility` and `PUT .../folders/:id/unified-name` — folded into `PATCH /api/folders/:id/prefs`

## [0.2.0] - 2026-03-20

### Added

- IMAP sync engine with three-tier strategy (QRESYNC, CONDSTORE, full diff) and IDLE watcher
- LLM-powered spam verdict pipeline with configurable system prompt and feedback loop
- Event-driven rule engine with 14 condition types and 11 action types
- Semantic search over email history via Qdrant + OpenAI embeddings
- REST API + SSE + MCP tool interface
- DB-managed settings system (AI, spam, sync, retry, rules) with REST API
- Account management with Fernet-encrypted IMAP/SMTP credentials
- Per-account folder mapping with SPECIAL-USE auto-detection
- IMAP spam flagging via folder move + $Junk/$NotJunk keywords
- Background job system with per-account state machine
- SvelteKit 5 web UI with dark theme (dashboard, mail, accounts, settings, verdicts, search)
- E2E test suite (27 tests) with Stalwart mail server, Postgres, Qdrant
- Unit test suite (319 tests)
- OpenAI API key configurable via Settings API (not env var)
- YAML-based infrastructure config with env var overrides
- Alembic database migrations for PostgreSQL
- HTML sanitization via nh3 with remote image blocking
