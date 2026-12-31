# Unlock, devices and keys: the API contract

What the web client, the phone apps and an agent need to set a person up, keep the server
unlocked, add and remove devices, and get back in. `docs/api.md` describes every other route;
[`keeper/docs/protocol.md`](../keeper/docs/protocol.md) describes the service behind this one.

A person's mail is encrypted with keys that open only through something the person holds (in
[custody](#custody), also through a way in the server keeps). The
server holds those keys in memory while it works for them and loses them when everything
restarts at once. Then the person is **locked**: nothing is lost, mail waits at the provider,
and the first of their devices that notices unlocks the server again without anybody doing
anything.

## Words

| Word | Meaning |
|---|---|
| sign-in | The bearer token of the identity provider, as before. It says who is calling. Alone it opens nothing. |
| way in | Something that can unlock a person: a set-up phone, a set-up browser, the Mail Key, an agent key. Each holds a secret; the server stores only what the secret opens. Stored in `openers`. |
| device secret | 32 random bytes a set-up phone or browser holds. A phone makes and keeps its own; a browser's is made by the server and lives in a cookie no script can read. |
| device session | A random token a set-up device presents with every request beside its sign-in. The server issues it when the device shows its secret. |
| Mail Key | 25 characters the person saves in a password manager or on paper. Needed only to set up a device when no other device is at hand. |
| agent key | One string an agent sends with every request. |
| custody | A person the operator set up before they came: the server itself holds a way in until the person has two of their own. |
| locked | The server holds no keys of the person. |

The words a person sees are **Mail Key**, **Devices** and **Security**. Never "error",
"decrypt", "end-to-end encrypted", "zero knowledge" or an empty mailbox where the truth is
"locked".

## What every request carries

| Caller | Sign-in | Second proof |
|---|---|---|
| Phone app | `Authorization: Bearer <token>` | `X-Device-Session: <token>` |
| Browser | as the authenticating proxy forwards it | cookie `mv_session_<way-in id>`, set by the server |
| Agent, any machine client | `Authorization: Bearer <token>` | `X-Agent-Key: <agent key>` |

Every route under `/api` and `/mcp` needs both, except the ones marked *sign-in only* or
*public* below. An agent key works only with the sign-in of the access key it was made for.

### Answers every client handles

| Answer | Meaning | What the client does |
|---|---|---|
| 401 (any detail) | not signed in, or this sign-in was ended | as before: sign in again |
| 403 `{"detail": "device_required"}` | the sign-in is fine, the request carried no device session that counts | read `GET /api/unlock/state` and follow *What a client does* |
| 423 `{"detail": "locked"}` | the person is locked | unlock (`POST /api/unlock`), then repeat the request once; show cached content and "Mail since 03:02 is still arriving" meanwhile, never an empty list |
| 429 `{"detail": "slow_down"}` | too many wrong Mail Keys for this person lately | wait `Retry-After` seconds |

A device session counts once the server has checked it against the person's key, which it can
only while the person is unlocked. So a request with a good session for a locked person is
answered 423, on every route outside `/api/unlock`: the device unlocks and repeats it.

An access key limited to calendars or contacts that asks for anything else is answered 403
`scope_required` ([api.md](api.md#access)) before its agent key is looked at.

An MCP tool of a locked person fails with the same `"detail": "locked"`, with `locked_since` and a
sentence for the model. An agent key that can unlock does so by itself on the call that finds the
person locked, and the call is answered, with `catching_up_since` while mail is still being caught
up with ([api.md](api.md)).

## Cookies (browsers)

The server sets both; a page's script never sees either.

| Cookie | Holds | Attributes |
|---|---|---|
| `mv_opener_<way-in id>` | the device secret | `HttpOnly; Secure; SameSite=Strict; Path=/api/unlock; Max-Age=34560000` |
| `mv_session_<way-in id>` | the device session | `HttpOnly; Secure; SameSite=Strict; Path=/api; Max-Age=34560000` |

- One pair per way in, named by its id, so two people who share a browser profile keep their
  own. The server uses the ones that belong to the caller.
- Signing out also tells the browser to drop its cache of this server (`Clear-Site-Data`), and
  no answer of the API is stored by a browser unless it says how long.
- A browser set up as **just this visit** gets both without `Max-Age`, and the server ends the
  way in after 12 hours whatever the browser keeps.
- Browsers end cookies after 400 days. Every answer of `POST /api/unlock` and
  `POST /api/unlock/proof` sets both again, which is one reason a browser calls the second
  about once a month.
- The secret travels only on requests to `/api/unlock/...`. That is why every step that needs
  the secret again lives there.

## How a phone seals its secret

A phone never sends its secret readable, not even inside TLS. It seals it to a key that exists
only in the memory of the key service.

1. `GET /api/unlock/transport` → `{"copy", "hybrid", "x25519"}` (base64). The key belongs to one
   running copy of the key service and changes when that copy restarts. Fetch it for every
   sealing; do not store it.
2. Seal the 32 secret bytes with HPKE (RFC 9180), base mode, single shot, empty associated data:
   - **hybrid** (iOS 26 and later, Android with Tink's X-Wing): KEM X-Wing (`0x647a`), KDF
     HKDF-SHA256 (`0x0001`), AEAD ChaCha20-Poly1305 (`0x0003`), to `hybrid`.
   - **classic** otherwise: KEM DHKEM(X25519, HKDF-SHA256) (`0x0020`), same KDF and AEAD, to
     `x25519`.
   - `info` is the UTF-8 text `["mail-verdict","device secret","<user id>","<way-in id>"]`:
     a JSON array without spaces, ids as lowercase UUID text. The user id is `user_id` of
     `GET /api/me`.
   - The sealed message is the KEM output followed by the AEAD output, base64 with padding.
3. Send the three fields together, called a **sealed secret** below:

```json
{"copy": "<copy from step 1>", "secret": "<sealed message>", "classic": false}
```

The byte layout of the hybrid form is in `keeper/docs/protocol.md` → *Keys sealed to the
caller*; `keeper/vectors/protocol.json` → `stored.device_secret` has values to test against.

A phone keeps: its way-in id, its 32-byte secret, its user id, and its device session. iPhone:
Keychain, this device only, readable after first unlock, shared with the notification
extension. Android: a file sealed by a Keystore key. The secret is never synced or backed up.

Answer 409 `{"detail": "transport_changed"}` to any request with a sealed secret means the copy
restarted in between: fetch the transport key again, seal again, repeat.

Where two sealed secrets take part in one request (approving a device), both must be sealed to
the same copy; the request that needs it says which, and `GET /api/unlock/transport?copy=<id>`
returns that copy's key (404 `transport_changed` when it is gone).

## Proof: presenting the secret again

Steps that could let somebody else in need the device's secret again, in the same request:
approving a device, a new Mail Key, a new agent key, changing all locks. A sign-in and a device
session are not enough for them.

- **Phone:** the body carries `"proof": {"opener_id": "<own way-in id>", <sealed secret>}`. The
  app asks for Face ID or the device's own unlock before it reads the secret from its store.
- **Browser:** nothing to send. These routes live under `/api/unlock`, so the cookie travels.
- An agent key or a Mail Key is never a proof.
- A proof that does not open is 403 `{"detail": "proof_refused"}`.

For a sensitive step that lives elsewhere (a full export):
`POST /api/unlock/proof` with `{"purpose": "<name>"}` (and `proof` on a phone) answers
`{"ticket": "<token>", "expires_in": 60}`. The other route takes it as `X-Proof: <ticket>`; a
ticket works once, for its purpose, for its person, for 60 seconds.

## Routes

All under `/api/unlock`. Bodies and answers are JSON. Times are ISO 8601 in UTC.

### Public: no sign-in

#### `GET /api/unlock/transport`

Above. Optional `?copy=<id>`. 503 `{"detail": "unreachable"}` while no copy of the key service
answers, for a second or two during an update of a server that runs a single copy: try again
with a pause, as for `POST /api/unlock`.

#### `POST /api/unlock`

Unlocks, and issues a device session when asked. The secret is the proof, so no sign-in is
needed: a notification extension or a service worker can call it.

```json
{"opener_id": "<way-in id>", "copy": "...", "secret": "...", "classic": false, "session": true}
```

- **Phone:** all fields. `session: false` in the background (the extension only unlocks);
  `true` when the app needs a session.
- **Browser:** `{"session": true}` or `{}`. The server unlocks with every `mv_opener_*` cookie
  the request carries.

```json
{"unlocked": ["<user id>"], "sessions": [{"opener_id": "...", "session": "<token>", "expires_at": null}]}
```

- `sessions` is filled for a phone that asked. A browser gets its session as a cookie and an
  empty list.
- A way in has one session at a time: a new one ends the one before. The app and its extension
  share the stored session; only the app asks for a new one.
- Asked while the person is unlocked it changes nothing and still answers, so a client never
  needs to know whether it is needed.
- 403 `{"detail": "refused"}`: unknown way in, wrong secret, a removed or ended one. A client that
  gets it has no way in any more: forget the secret and go to `GET /api/unlock/state`.
- 503 `{"detail": "unreachable"}`: the key service does not answer, or knows a newer key than the
  database, as after a database failover that lost a change. It says nothing about the secret: keep
  it and try again with a pause. Every route that shows a secret or a Mail Key answers this way.

### Sign-in only

These work with a sign-in and no device session.

#### `GET /api/unlock/state`

```json
{
  "user_id": "...",
  "person": "new",
  "unfinished": false,
  "locked": false,
  "wanted": false,
  "locked_since": null,
  "device": null,
  "ways_in": null,
  "parked": [],
  "ai_providers": null
}
```

| Field | Meaning |
|---|---|
| `person` | `new`: no keys yet, go to set-up. `custody`: the operator set this person up; go to set-up, it adds this device. `set_up`: has keys. |
| `unfinished` | `set_up`, no device ever came back after the set-up, and there is nothing to lose: no account, and the device of that set-up was not removed. A device without a way in may offer to set the person up anew (`POST /api/unlock/setup`): the Mail Key shown in the first set-up then opens nothing |
| `locked` | the server holds no keys of the person |
| `wanted` | the key service lost the keys and a device should unlock now; also true whenever `locked` is |
| `locked_since` | the last moment the server worked on this person's mail, for "Mail since 03:02 is still arriving". It survives a restart and is then exact to the minute. `null` while unlocked, and for a person who was never unlocked |
| `device` | the way in of the device session this request carried, if one counted: `{"opener_id", "kind", "label", "visit", "expires_at", "proof_due"}`. `null` without one, and while locked |
| `ways_in` | with a device session only: `{"devices": 2, "mail_key": "none" \| "unproven" \| "proven", "agent_keys": 1, "proven": 3, "custody": false}`. `agent_keys` counts those whose access key is in use. `proven` counts the person's own ways in that have shown they open: a device once it came back after it was let in, the Mail Key once it was proven. Fewer than two: show the one card that says so |
| `ai_providers` | the AI providers in use, for the set-up screen of somebody `new` or in `custody`: `[{"address", "name", "purposes", "agreed": null}]` ([api.md](api.md#ai-providers)); `null` for everybody else. Show them there with one switch that is on, and send the answer with `PUT /api/me/ai-providers` once the person goes on. A client that does not is no harm: the person is asked later |
| `parked` | earlier mailboxes of this person that were set aside: `[{"id", "parked_at"}]` |

#### `POST /api/unlock/setup`

First set-up: makes the person's keys with this device as the first way in, and the Mail Key.

```json
{"kind": "phone", "label": "Mum's iPhone", "opener_id": "<uuid the phone chose>", <sealed secret>}
```
```json
{"kind": "browser", "label": "Firefox on the laptop"}
```

```json
{"opener_id": "...", "session": "<token, phones only>", "mail_key": "ABCDE-FGHJK-MNPQR-STVWX-YZ234"}
```

- The Mail Key is shown once. It counts as a way back in only after it was proven
  (`POST /api/unlock/mail-key/prove`). A client that lost the answer makes a new one
  (`POST /api/unlock/mail-key`).
- **A phone that lost the answer** repeats the request with the same `opener_id` and secret: it
  gets its session again and `"mail_key": null`, in custody too.
- **A set-up nobody ever used** (`unfinished` of `GET /api/unlock/state`) is replaced by a new
  set-up request, so a browser that lost the answer, and with it the cookie, starts again without
  anybody noticing.
- Otherwise a person who is set up gets 409 `{"detail": "already_set_up"}`: this is a new
  device, see below. Two devices setting up at once: one wins, the other gets this.
- **Custody:** the same request adds this device and makes the Mail Key, in place of the one
  before. The person can read at once; custody ends later, see *Custody*. A browser that lost the
  answer sends the request again, any number of times; the devices of the lost answers stay in the
  list until somebody removes them.

#### New device, approved on another one

1. The new device asks. Phone: `kind`, `label`, `opener_id`, sealed secret. Browser: `kind`,
   `label`. Both: `"visit": true` for a borrowed computer.

   `POST /api/unlock/approvals` → `{"id": "...", "digits": "47", "copy": "...", "expires_at": "..."}`

   It shows the two digits and waits. A request lives 10 minutes.
2. `GET /api/unlock/approvals/{id}` → `{"state": "waiting" | "approved" | "refused" | "expired"}`.
   Poll every 2 seconds. `DELETE` withdraws it.
3. On `approved` the new device calls `POST /api/unlock` with `session: true` and is in. A
   browser's cookie was set in step 1.
4. `refused` after three wrong digit entries, a tap on "No", or when the key service restarted
   while the device waited; `expired` after the 10 minutes. Either way: ask again, the digits
   change.

The digits are typed on the approving device, never chosen from a list: they tie the approval
to the screen the person is looking at.

#### `POST /api/unlock/devices`: new device by Mail Key

```json
{"mail_key": "ABCDE-FGHJK-MNPQR-STVWX-YZ234", "kind": "phone", "label": "...", "visit": false,
 "opener_id": "...", <sealed secret>}
```

Browser: without `opener_id` and the sealed secret. Answer as for set-up, without `mail_key`.
Works while the person is locked and unlocks them. It also proves the Mail Key. A wrong key is
403 `{"detail": "refused"}`.

The Mail Key is offered as a password field (`autocomplete="current-password"`, user name the
person's e-mail address) so that a password manager fills it, and can be scanned from the QR
code of the PDF, which holds the 25 characters and nothing else.

#### `GET /api/unlock/start-over` and `POST /api/unlock/start-over`

For a person with no way in left. `GET` says what starting over means, in numbers:

```json
{"accounts": 2, "at_provider": {"messages": 18234}, "only_here": {"archived_messages": 412, "orders": 37, "rules": 9, "chats": 14}}
```

`POST {"confirm": true}` sets the mailbox aside and leaves the person `new`. Nothing is deleted:
the parked mailbox keeps every row and every way in, and opens again with any of its devices or its
Mail Key. Until then it is at rest: its mail and calendar accounts are switched off, the server drops
its keys, and no device takes notifications for it. The key service is not told to refuse it, so its
copies hold the person's key until they have all restarted.

The person's `user_id` is another one afterwards (the answer names it, `GET /api/me` too). A
client that remembers it, as a phone does for sealing, reads it again after starting over and
after opening a parked mailbox. The secret a phone holds for the parked mailbox stays sealed
under the id that mailbox had.

#### `POST /api/unlock/parked/{id}/open`

Brings a parked mailbox back when a key turned up: body is a way in of the parked mailbox, as
`{"mail_key": "..."}`, or `{"opener_id": "...", <sealed secret>}` from a phone, or nothing from
a browser that still has its cookie. The mailbox in use until then is parked in its place, and the
accounts that were in use when this one was set aside go on. A device registers for notifications
again, as after every change of person.
A phone that finds itself `new` while it still holds a secret, and sees an entry in `parked`,
offers this by itself. Afterwards the client goes on as at start: a device of the reopened
mailbox unlocks (`POST /api/unlock`), any other sets itself up with the Mail Key.

### With a device session

Everything below needs sign-in and device session, and the person unlocked.

| Route | Does | Proof |
|---|---|---|
| `GET /api/unlock/approvals` | devices waiting to be let in: `[{"id", "kind", "label", "visit", "copy", "created_at"}]`, without the digits | |
| `POST /api/unlock/approvals/{id}/approve` | `{"digits": "47"}`. Wrong digits: 422 `{"detail": "wrong_digits", "left": 2}`. A phone seals its proof to the approval's `copy` | yes |
| `POST /api/unlock/approvals/{id}/refuse` | says no | |
| `GET /api/unlock/devices` | `[{"id", "kind", "label", "set_up", "signed_in", "visit", "current", "created_at", "last_used_at", "proven_at", "expires_at"}]`, kinds `phone` and `browser`. The one list of devices, see below | |
| `PATCH /api/unlock/devices/{id}` | `{"label": "..."}`, for a device that is set up | |
| `DELETE /api/unlock/devices/{id}` | removes an entry of the list: its way in, its session and its sign-in end at once. The last way in cannot be removed: 409 `{"detail": "last_way_in"}` | |
| `POST /api/unlock/sign-out` | ends this device's session. A browser set up for one visit is removed altogether, its sign-in too; any other device stays set up and unlocks again at the next sign-in | |
| `POST /api/unlock/mail-key` | makes a Mail Key, replacing the one before: `{"mail_key": "..."}`. Needs no old key | yes |
| `POST /api/unlock/mail-key/prove` | `{"mail_key": "..."}` → `{"proven": true}`; a wrong one is 422 `{"detail": "wrong_mail_key"}` and changes nothing | |
| `GET /api/unlock/agent-keys` | `[{"id", "subject", "label", "can_unlock", "created_at", "last_used_at"}]` | |
| `POST /api/unlock/agent-keys` | `{"subject": "<an access key of the person>"}` → `{"id", "agent_key": "mvk1...."}`, shown once. Replaces the key that subject had | yes |
| `DELETE /api/unlock/agent-keys/{id}` | removes it | |
| `POST /api/unlock/locks/change` | "Change all locks": `{"remove": ["<way-in id>", ...]}` removes the named ways in and replaces every key | yes |
| `POST /api/unlock/proof` | `{"purpose": "drill"}` shows that this device's way in still opens and repairs it if not: `{"opens": true}`. Any other purpose answers a ticket | yes |
| `GET /api/unlock/history` | when the server got the keys back: `[{"at", "cause": "cold_start" \| "enrolment" \| "drill", "kind", "opener_id", "locked_since"}]` | |
| `GET /api/unlock/operator-view` | "What the operator can see", see below | |

- **One list.** Devices and sign-ins are one list to the person, so a client shows
  `GET /api/unlock/devices` and nothing from `/api/me/sign-ins`. `set_up: false` is a phone or
  browser that is signed in and was never set up: it reads nothing, and its `id` is accepted by
  `DELETE` like any other. `signed_in: false` is a set-up device whose person signed out there; it
  unlocks again at the next sign-in. A device that signs in anew stays the same entry.
- **A removed device** gets 401 `device_revoked` on its next request with the old sign-in and
  403 `refused` when it shows its secret. It signs in again and is a new device. Where another
  device of the person shares the sign-in (an identity provider whose tokens do not tell phones
  apart), the sign-in stays until the last of them is removed. Notifications end with the device
  either way: a registration belongs to the way in of the device that made it.
- `POST /api/me/sign-ins/{id}/revoke` for a sign-in other than the caller's own removes its
  device too, with the same 409. For the caller's own it is the sign-out it always was: the
  device stays set up.
- **Removing a device** changes the person's key at once, so the removed entry cannot be put
  back. It does not shut out somebody who holds that device's secret *and* a copy of the
  database made earlier; "Change all locks" is what the sheet for a lost or stolen device runs.
- **Change all locks** replaces the keys everything is encrypted with; stored content is
  encrypted anew in the background. Copies of the database made earlier still open with the
  ways in of that time. Look-up fingerprints are not renewed.
- **Agent keys.** An access key with full access gets an agent key that can unlock
  (`can_unlock: true`). An access key limited to calendars or contacts gets one that cannot: it
  is answered 423 while the person is locked, and over MCP, where it connects as ever, by each tool
  that it is paused. The same goes for one made for full access while its access key is limited.
  - When somebody else than the person lets an access key do more, or attaches it anew, its agent
    key ends, and the agent is answered 403 `device_required`. The person makes a new one on a
    device of theirs. One made for a limited access key never serves full access, whoever gave it.
  - The agent key of an access key that was removed or signed out opens nothing. It stays in
    `GET /api/unlock/agent-keys` with `can_unlock: false` until the person removes it, and
    is no way in that is left when the last device is removed.

### Operator (admin)

| Route | Does |
|---|---|
| `GET /api/admin/unlock` | `[{"user_id", "person": "new" \| "custody" \| "set_up", "locked", "waiting_for_device", "ways_in", "parked"}]`. Counts and states; nothing to do and nothing to hold. `ways_in` is the `proven` count of the person's own state answer |
| `GET /api/admin/users` | each entry has `parked_for` and `parked_at`: a mailbox set aside by the person `parked_for` names, for the client to show as such and not as somebody of their own |
| `DELETE /api/admin/users/{id}` | removes a person with the mailboxes they set aside, and destroys their keys, in the database and in the key service. 409 while archived mail exists only here; `?with_archive=true` removes it too |
| `POST /api/admin/users/{id}/custody` | puts a person who has no keys yet into custody. 409 `already_set_up` otherwise |

## What the operator can see

`GET /api/unlock/operator-view` is the text of a page, in words for somebody who is not
technical. It is made from the list of what every column holds, so it follows the server by
itself; a client shows the sentences as they come and writes none of its own.

```json
{
  "summary": "Whoever runs this server can see that you have mail, ...",
  "now": null,
  "parts": [
    {
      "id": "mail", "title": "Your mail",
      "locked": "Senders, recipients, subjects, ...",
      "seen": "How many mails you have, when each one arrived, ...",
      "details": [{"about": "Each mail", "visible": ["When the message arrived. ...", "..."]}],
      "compares": true, "can_open": []
    }
  ],
  "compares_means": "...", "can_open_means": "...",
  "beyond": ["They could put a changed version of MailVerdict on the server ...", "..."]
}
```

| Field | Show |
|---|---|
| `summary` | first, always |
| `now` | when not `null`, right under it and marked: the server itself holds a key to this person's mail (custody) |
| `parts[].locked`, `seen` | under each `title`, as "Encrypted" and "Can be seen". `locked` is `null` in the part about every entry |
| `parts[].details` | folded away: every single thing that can be read, by what it belongs to |
| `parts[].compares` | when true, `compares_means` inside the folded part |
| `parts[].can_open` | when not empty, under `can_open_means`, not folded |
| `beyond` | last, as a list: what remains possible in spite of the encryption |

A client may choose an icon by `id` and must show a part whose `id` it does not know.

## Custody

A person the operator sets up before they have signed in gets keys whose one way in the server
keeps itself. Their mail is fetched and filed; whoever runs the server could read it. That way in
lies in the database, encrypted with the instance key: a copy of the database made during custody
opens with the instance key also after custody has ended.

- The operator sees `person: "custody"`. The person sees it on the Security page as "not
  protected yet", with the one card that says what is missing.
- At their first sign-in the client runs `POST /api/unlock/setup` like for anybody new. The
  person reads at once.
- **Custody ends when the person has two proven ways in of their own**: this device and the
  proven Mail Key, or two devices that each came back after they were set up. The proof of the
  Mail Key or the next `POST /api/unlock` then removes the server's way in and changes all locks,
  the server by itself within the hour. Until then nothing is taken away, however long they stop
  half-way.
- A person in custody is unlocked by the server after every restart; they are never `locked`.

## Events

On the event stream, to the person's own devices:

| Event | Payload | Client |
|---|---|---|
| `keys.changed` | `{"locked": bool}` | locked: unlock. Unlocked: ask again for what is shown |
| `keys.wanted` | `{}` | unlock quietly (`POST /api/unlock`, `session: false`) |
| `devices.approval` | `{"id"}` | a device waits to be let in: offer "Approve" |
| `devices.changed` | `{}` | read the lists of the Security page again; also sent when the mailbox was started over or an earlier one brought back, and a session that then no longer counts leads to set-up |
| `ai_providers.changed` | `{}` | the person answered whether mail may go to an AI provider: read `GET /api/me/ai-providers` again |

## Wake pushes

When everything restarted at once the server wakes the person's devices, one step after another
and only while their keys are missing. Every step goes to every device the person registered for
notifications, whatever it has muted, under one collapse id, `mv-unlock`, so a device shows one
notification at most.

| Step | When | Phone (relay `type`) | Browser | UnifiedPush phone |
|---|---|---|---|---|
| `silent` | 10 seconds after the server noticed | `background`, no payload | nothing | message |
| `quiet` | after 90 seconds | `alert` with the blob | message | message |
| `plain` | after 15 minutes | `alert` with the blob | message | message |

- **The blob** is base64 of this JSON, `step` being `quiet` or `plain`. An unknown `step` is
  read as `plain`.

  ```json
  {"v":1,"wake":"keys","step":"quiet"}
  ```

  It is not encrypted, because the key a notification is encrypted with is sealed with the keys
  that are missing. It names no person and no server. An encrypted blob
  (`push/envelope.py`) starts with the byte `0x01`, never with `{`: that tells the two apart. It
  arrives where an encrypted one does, on an iPhone as `{"mv": {"v": 1, "b": "<blob>"}}`, on
  Android as the data `{"type": "alert", "v": "1", "b": "<blob>"}`.
- **A silent push carries nothing at all**, the read-sync one included. So a phone answers every
  background push by asking whether it should unlock (`GET /api/unlock/state`) or by unlocking.
- **A Web Push message** is `{"type": "wake", "v": 1, "wake": "keys", "step": "...", "title",
  "body", "url": "/", "tag": "mv-unlock", "kind": "wake"}`. `title` and `body` are what to show
  when nothing better is known. A browser is left out of the silent step, since it has to show
  something for every push.
- **What a device does with any step:** unlock first (`POST /api/unlock` with `session: false`),
  then show what came of it. Unlocked: "Mail is arriving again. There is nothing to do.", without
  a sound. Not unlocked at `quiet`: "Catching up after a restart. This continues by itself.",
  without a sound. No way in on this device, or not unlocked at `plain`: "Open MailVerdict to
  keep receiving mail.", at `plain` with a sound.
- **After the unlock** no further step follows. If a notification was sent, the person's other
  devices get one more `background` push under `mv-unlock`, a UnifiedPush phone
  `{"type": "read-sync", "resolved": ["mv-unlock"]}`: take the notice back.
- `plain` comes once per outage, also when the server restarts again in the middle of it. A step
  that reached no device is tried again.
- Keys that only the key service lost, while the server still has them, get the `silent` step
  alone (`wanted` without `locked`).

## The push for a waiting device

A device that asks to be let in raises an alert of kind `device_approval` for its person, an
ordinary encrypted one: `approval_id` beside the common keys, the new device's name in `body`,
never the digits. No channel mutes it. It is dismissed once the device was let in, refused, withdrew or
timed out, and its id is then in `resolved` like any other. While the person is locked their
devices get the `silent` step instead, and the alert as soon as one of them unlocked.

## What a client does

On start, and at every 403 `device_required`:

1. `GET /api/unlock/state`.
2. `person` is `new` or `custody` → set-up screen → `POST /api/unlock/setup`. Show the Mail Key:
   *Save in Passwords*, *PDF*, *Copy*. Copy alone does not open *Continue*.
3. `person` is `set_up` and the device holds a secret (a phone's store, a browser's cookie it
   cannot see) → `POST /api/unlock` with `session: true`. 200: done. 403 `refused`: the device
   was removed; forget what is stored and go on with 4.
4. No way in on this device → "Approve on another device" or "Use your Mail Key". A browser
   asks "Is this your own computer?"; "Just this visit" sends `visit: true`.
5. Neither is possible → `GET /api/unlock/start-over`, show the numbers, "Start over".

While running:

- 423 on any request, `keys.changed` with `locked: true`, `keys.wanted`, or a wake push →
  `POST /api/unlock`. Nobody is asked anything.
- `state.device.proof_due` → `POST /api/unlock/proof` with `{"purpose": "drill"}`, in the
  background. About monthly.
- `ways_in.proven` below 2 → one calm card: prove the Mail Key or set up a second device.
  Asking for the Mail Key again happens later and without pressure: autofill, paste or scan.
- A browser cannot know whether it has a cookie: it tries step 3 with `{}` and reads the answer.

## What whoever runs the server can still do

A sign-in alone opens nothing, with one exception stated here: a person who is `new` or in
custody has nothing of their own yet, so whoever can sign in as them can set them up first.
Starting over needs only a sign-in too; it removes nothing and every earlier way in brings the
parked mailbox back.

After a person was removed nothing stored for them opens any more. A backup made before that still
opens with one of the ways in they had then, once the key service was restarted.

The transport key reaches a phone through the same proxy that could be listening, so sealing
stops listening and logging, not somebody who rewrites the answer.

## Limits

- Wrong Mail Keys are counted per signed-in person: more than 20 in 10 minutes is 429. Unlocking
  with a device's secret is never limited, so nobody can keep somebody else's device from
  unlocking.
- Approvals: 10 minutes, three digit entries.
- A visit: 12 hours.
- A ticket: 60 seconds, once.
