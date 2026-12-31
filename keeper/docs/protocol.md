# Keeper protocol, version 1

What a client needs to talk to the keeper: the app (Python, `mail_verdict_keeper.client`) and the
sync service (Node). [`vectors/protocol.json`](../vectors/protocol.json) has recorded values for
everything described here, and [`tests/node/open_vectors.mjs`](../tests/node/open_vectors.mjs)
works through them with `node:crypto` alone.

The keeper holds each unlocked person's *person key* in memory and nothing on disk. It knows no
database: a caller hands it what it read there and stores what it gets back.

## Transport

- HTTP/1.1 without TLS, `POST <path>` with a JSON body, JSON answer. Nothing secret travels in
  the clear: keys and device secrets are sealed (below). Person ids and versions are readable on
  the network between the pods.
- Binary values are standard base64 with padding. The person key's id is lowercase hex.
- Ids and kinds (`person`, an opener's `id`, `kind` and `id` of a wrapped key or tagged entry)
  are printable ASCII without `"` and `\`. Anything else is answered with 400.
- A body may be at most 1,000,000 bytes.

### Answers

| Status | Meaning | What the caller does |
|---|---|---|
| 200 | done | |
| 400 | malformed | a bug in the caller |
| 401 | the caller is not proven | check the gate (below) |
| 403 | not for this role, or keys asked for a key the caller's pod does not show | |
| 409 | the version named is older than one this copy knows | read the row again from the database's primary |
| 421 | the secret was sealed to another copy | try the next copy; if all say so, fetch `/transport` again |
| 422 | does not open, or a stored entry was changed | the `state` says which |
| 423 | locked: this copy holds no key for the person | try the next copy |
| 503 | this copy cannot answer now (being filled, or unable to check callers) | try the next copy, wait briefly |

Every answer other than 200 is `{"state": "<reason>"}`.

### Several copies

An install runs one or three copies behind one DNS name that lists them all. A client resolves
the name and asks the copies one after the other until one answers 200.

- **A person is locked only when a copy answered 423 and none answered 503.** A 503 means "ask
  another, or again in a moment"; the Python client retries for six seconds.
- When no copy answers at all the keeper is unreachable, which is not "locked" either.

## The version rule

Each person has a **version** in the database: `generation`, an integer that only grows, and
`key_id`, the id of the person key it belongs to. A key change is committed with
`UPDATE ... WHERE generation = <the one read>`.

- Every request about a person names the version **read from the primary for this request**,
  never one remembered. A copy hands out keys only under exactly the version it holds the key
  for, remembers the newest version anybody named, and answers 409 to anything older.
- A client keeps the highest generation it has sent per person and refuses to send a lower one:
  the database was set back. `/state` goes out without that person.
- **`/state` is sent to every copy every few seconds, and at once when a copy appears**, with
  all persons' versions. It tells a copy that missed a key change, and it shows who is unlocked.

## Proving who is calling

Three roles: `app`, `sync` and `keeper` (another copy). `sync` may call `/keys` and `/state`.

### Shared secret (compose, a single host)

One file per role with at least 32 characters; a process has the file of its own role, the
keeper has all three.

```
mac(parts...) = HMAC-SHA256(secret of the role, SHA256(part 1) || SHA256(part 2) || ...)

request headers:  x-keeper-role: <role>
                  x-keeper-mac:  hex(mac("request", path, body))
reply header:     x-keeper-mac:  hex(mac("reply", request body, status as decimal text || reply body))
```

The client checks the reply's MAC before it reads the answer. A 401 carries none.

### Kubernetes

- Request header `authorization: Bearer <token>`, the content of the projected service-account
  token mounted for the keeper's audience. Read the file for every request: the kubelet replaces
  it.
- A process that asks for keys **listens on its recipient port** and answers `GET /recipient`
  (any path will do) with the base64 of its public half as the whole body. The keeper fetches it
  from the pod's own address and seals only to the key it finds there. Each process of a pod has
  a port of its own; the ports are part of the install.
- Replies carry no proof.

[kubernetes.md](kubernetes.md) has what the keeper checks and what the install must contain.

## Keys sealed to the caller

A client makes one key pair when it starts and keeps the private half in memory:

- ML-KEM-768 (FIPS 203): 64 random bytes of seed.
- X25519: 32 random bytes.
- **Public half:** ML-KEM-768 encapsulation key (1,184 bytes) followed by the X25519 public key
  (32 bytes).

A sealed message is HPKE (RFC 9180) in base mode, single shot, with KEM X-Wing (`0x647a`), KDF
HKDF-SHA256 (`0x0001`) and AEAD ChaCha20-Poly1305 (`0x0003`), empty associated data:

```
sealed  = ML-KEM ciphertext (1088) || ephemeral X25519 public key (32) || AEAD ciphertext and tag

shared  = SHA3-256( ML-KEM shared secret || X25519 shared secret
                    || ephemeral X25519 public key || own X25519 public key || "\.//^\" )
suite   = "HPKE" || 0x647a || 0x0001 || 0x0003
extract(salt, label, input)       = HMAC-SHA256(salt or 32 zero bytes, "HPKE-v1" || suite || label || input)
expand(key, label, info, length)  = HMAC-SHA256(key, length as 2 bytes || "HPKE-v1" || suite || label || info || 0x01)
                                    cut to length
schedule = 0x00 || extract("", "psk_id_hash", "") || extract("", "info_hash", info)
secret   = extract(shared, "secret", "")
key      = expand(secret, "key", schedule, 32)
nonce    = expand(secret, "base_nonce", schedule, 12)
plain    = ChaCha20-Poly1305 open(key, nonce, ciphertext and tag)
```

`"\.//^\"` is the six bytes `5c 2e 2f 2f 5e 5c`. `info` is a **context string**: the UTF-8 JSON
array `["mail-verdict", part, ...]` without spaces, exactly what `JSON.stringify` writes.

## Requests

Fields named `person`, `generation`, `key_id` are in every request about a person and are left
out of the bodies below.

### `/keys` (app, sync)

```
{ "public": <own public half>, "port": <own recipient port, 0 with a shared secret>,
  "wrapped": [ {"kind": "account", "id": "...", "key": <wrapped key as stored>}, ... ] }

200: { "keys": <header>, "sealed": <sealed message> }
```

- `header` is a JSON **string**: `[person, [[kind, id], ...]]`, in the order asked. Check that it
  names the person and the items asked for.
- `info` of the sealed message is `["mail-verdict", "hand-over", hex(SHA256(header as sent))]`.
- The plaintext is the keys, 32 bytes each, in that order. No wrapped keys: `sealed` is empty.
- `sync` gets `kind` `account` only; any other kind is a 403 for the whole request.

### `/state` (app, sync)

```
{ "persons": { "<person>": [generation, key_id], ... } }

200: { "copy": <id of this run of the copy>, "filled": true|false,
       "persons": { "<person>": "open" | "locked" | "outdated" } }
```

Sent to each copy by itself, not to the first that answers. A new `copy` id means the copy
restarted and knows nothing but what other copies told it.

### `/transport` (app)

`{}` → `{ "copy": <id>, "hybrid": <public half>, "x25519": <X25519 public key> }`: the key a
device seals its secret to. It belongs to one copy and changes when that copy restarts.
A caller that needs the key of one particular copy asks every copy and takes the answer naming it.

A **sealed secret** is three fields that travel together in a request:

```
"copy":    the id from /transport
"secret":  HPKE as above, to "hybrid"; info ["mail-verdict", "device secret", person, opener id]
"classic": true when sealed to "x25519" instead: HPKE with DHKEM(X25519, HKDF-SHA256) (0x0020),
           same KDF and AEAD, for phones without the hybrid
```

The secret itself is 15 to 64 bytes. Phones seal theirs; for a browser, an agent key or a Mail
Key the app does (`seal_secret`).

### `/create` (app)

```
{ "generation": 1, "opener": "<id>", <sealed secret>, "tag": [ {"kind","id","value"}, ... ] }

200: { "generation", "key_id", "opener": <way in>, "tagged": [...], "copies": n }
```

A new person key with its first way in. A **way in** as stored:
`{"id", "public", "sealed", "tag"}`.

### `/unlock` (app)

```
{ "entry": <way in as stored>, <sealed secret>, "tag": [...] }

200: { "tagged": [...], "copies": n }
```

`copies` is how many copies hold the key when the answer leaves. Asked while the person is
unlocked it changes nothing.

### `/openers/add` (app)

```
{ "opener": "<new id>", <sealed secret of the new way in>,
  "approver": { "entry": <an existing way in>, "secret": <its sealed secret>, "classic": false },
  "tag": [...] }

200: { "opener": <way in>, "tagged": [...] }
```

Both secrets are sealed to the same copy. Without the secret of a way in that exists there is no
new one.

### `/drill` (app)

`{ "entry": <way in>, <sealed secret> }` → `{"opens": true}`, or
`{"opens": false, "opener": <the way in, sealed again>}` to store in its place. 422 when the
secret is not this way in's.

### `/keys/new` (app)

`{ "items": [ {"kind", "id"}, ... ] }` → `{ "wrapped": [ {"kind", "id", "key"}, ... ] }`: fresh
random keys, only in wrapped form. `kind` and `id` are the caller's own names and are bound into
the wrapping, so a wrapped key opens only under the names it was made for.

### `/change` (app)

```
{ "openers": [<every way in>], "remove": ["<id>", ...], "wrapped": [<every wrapped key>],
  "new": [ {"kind", "id"}, ... ], "tagged": [<every tagged entry>] }

200: { "generation": <old + 1>, "key_id", "openers": [...], "wrapped": [...], "tagged": [...],
       "copies": n }
```

A new person key: sealed to every way in that is not removed, all wrapped keys and tags made
again under it, plus a fresh key for every item of `new`. The caller commits the whole answer in
one statement where the generation is still the one read; until then the old version serves. An
answer that is not committed is harmless. "Change all locks" is this request with `new` naming
the next account and data keys.

### `/check` (app)

`{ "openers": [...], "wrapped": [...], "tagged": [...] }` as read back from the database →
`{ "openers": ["<id>", ...] }`, or 422 naming the entry that was changed.

### `/tags/check` (app)

`{ "tagged": [ {"kind","id","value","tag"}, ... ] }` → `{ "valid": [true, false, ...] }`.

### Tagged entries

A row that belongs to a person and must not be forgeable by writing to the database (a device
session, say) carries a tag made with the person key. The caller chooses `kind` (not `opener`),
`id` and `value`. A tag is made only inside a request in which a way in proves itself (`/create`,
`/unlock`, `/openers/add`), and carried over by `/change`.

## What a sync service needs of this

The gate, `/keys` and `/state`; its own key pair and, on Kubernetes, the listener; the version
rule; and the handling of 409, 423 and 503 above. It never sees a person key, a way in, or a
key of a kind other than `account`.
