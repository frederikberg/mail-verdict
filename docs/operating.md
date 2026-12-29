# Running MailVerdict for other people

For whoever installs and runs it: what it protects, installing, the sign-in in front, updating,
backing up and getting it back. An evening is enough for a small server.

- [What it protects, and what it does not](#what-it-protects-and-what-it-does-not)
- [The parts](#the-parts)
- [Installing](#installing)
- [The sign-in in front](#the-sign-in-in-front)
- [People](#people)
- [What locks people, and what does not](#what-locks-people-and-what-does-not)
- [Updating](#updating)
- [Backing up](#backing-up)
- [Restoring](#restoring)
- [When something is wrong](#when-something-is-wrong)

## What it protects, and what it does not

**Whoever runs this server cannot casually read your mail.** Everything a person would recognise as
theirs is encrypted with keys of that person before it reaches the database: senders, subjects,
texts, attachments, folder names, mailbox passwords, events, contacts, orders, chats, rules. The
keys open only with something the person holds: a phone or browser they set up, or their *Mail Key*.
The running server holds them in memory while it works for that person, and nowhere else.

| Somebody who has | Reads |
|---|---|
| the disk, a volume, a database dump or a backup | no content. They see that there is mail: when each arrived, its size, a folder's number, read or unread, when events start and end, how many contacts, how often something was used |
| the database administrator's account | the same. They can also delete, and swap two values of one kind within one account; a value changed or put in another person's place no longer opens |
| the secrets of the install, the instance key included | the same, plus what belongs to nobody in particular (provider keys, push addresses), and the content of anybody still [in custody](#people) |
| the logs | ids, counts and kinds of errors |
| the administrator of the sign-in service | nothing by itself: a sign-in without a set-up device opens nothing. They can start an empty mailbox in somebody's name |

It is hard to get past this unnoticed or by accident. It is not impossible for somebody who runs the
machine and sets out to:

- **The memory of the running app** holds the mail being worked on. The keeper's copy of the keys
  resists the ordinary tools; mail in use in the app does not.
- **A changed version of MailVerdict**, or a changed web page, can keep what it is shown. On
  Kubernetes a pod that differs from the chart's gets no keys from the keeper, but whoever may change
  the chart's objects may change that too.
- **The proxy at the entrance** ends the browser's TLS. Whoever controls it sees the traffic of
  people who are using the app, and what a browser or an agent unlocks with.
- **The AI provider** gets the text of mail it is asked about ([features.md](features.md#privacy)).
  Which provider that is, the administrator chooses.
- **A stolen, unlocked phone** shows what its owner sees, until it is removed under *Devices*.
- **The mail provider** has the mail as before.

The *Security* page of every person lists what the operator can see, column by column.

## The parts

| Part | Does | Holds |
|---|---|---|
| App | the web page, the API, the assistant, spam and orders | people's keys in memory; their search files on a volume, encrypted, made again from the database when missing |
| [PostIMAP](https://github.com/frederikberg/postimap) | copies mailboxes, calendars and address books into the database and carries changes back | keys of the accounts it syncs, in memory |
| [Keeper](../keeper/README.md) | keeps the unlocked keys while the others restart | keys, in memory only. Several copies hand them to each other |
| PostgreSQL | everything lasting | encrypted content, and the shape around it |
| In front, yours | a reverse proxy with TLS, a sign-in proxy, an OpenID Connect sign-in service | |

Between the parts: the proxy reaches the app with TLS. The keeper is reached without, since every key
and device secret on that way is sealed to the one process it is for. The chart asks for TLS to the
database too; with compose that connection stays on the machine's own container network, where
content is encrypted and dates, sizes and ids are not.

A server for a family needs about 2 GB of memory, and disk for about one and a half times the
mailboxes plus a backup. A load test of the way mail is stored and searched here, with 100 people,
390,000 mails and ten people active at once, stayed under 1 GB on two processor cores; the finished
server has not been measured like that.

## Installing

Before you start:

- A name such as `mail.example.com` pointing at your server, and a reverse proxy that gets a
  certificate for it.
- An OpenID Connect sign-in service (Zitadel, Keycloak, Authentik, …) with a web client for the
  sign-in proxy. From it you need the issuer's address, the address of its key set (JWKS), the
  client's id, and your own *subject*, the `sub` it puts into your tokens.
- An API key of a model provider, if you want the AI features. It can wait.

### With compose, on one machine

Docker with Compose 2.24 or newer. Take `compose.yaml` and `.prod.env.example` of the release you
install:

```bash
cp .prod.env.example .prod.env && chmod 600 .prod.env
export COMPOSE_ENV_FILES=.prod.env     # or give every command --env-file .prod.env
```

Fill in the three secrets (`openssl rand -hex 32` for each) and the four `MAIL_VERDICT_AUTH_*`
values. **Store `ENCRYPTION_KEY` somewhere else as well, now**: [Backing up](#backing-up) says why.

```bash
docker compose up -d
curl -k https://localhost:8080/api/health
```

The first start takes a minute or two. The app then listens on port 8080 of the machine itself, with
TLS and a certificate it made; the proxy in front is what people reach. Everything the four services
keep is in the volumes `mv-pgdata` and `mv-data`.

After a reboot of the machine everything starts by itself and everybody is locked until one of their
devices unlocks ([below](#what-locks-people-and-what-does-not)).

### On Kubernetes

Two charts, MailVerdict with the keeper and PostIMAP, on a PostgreSQL you run: the
[chart's README](../charts/mail-verdict/README.md) has the steps, with files for CloudNativePG and
Traefik.

## The sign-in in front

The app asks for a token of your sign-in service on every request and has no sign-in page. For a
browser, a sign-in proxy (oauth2-proxy, for one) signs the person in and hands their ID token on;
phones and agents bring their own. The proxy in front has these things to get right:

- **Reach the app with TLS**, and accept its own certificate, or give the app one the proxy can check
  (`server.tls_certificate` and `server.tls_key` in `config/config.yaml`, `tls.secretName` in the
  chart).
- **Let these paths past the sign-in, exactly these**: `/api/unlock`, `/api/unlock/transport`,
  `/api/auth/config`, `/icon.svg`, `/icon-192.png`, `/icon-512.png`, `/apple-touch-icon.png`. The
  first two are how a person's devices unlock the server in the background. With the sign-in in
  front of them, nobody is unlocked after a reboot until they open the app and sign in. The device's
  secret is the proof there, and it opens nothing readable without a sign-in.
- **Leave the `Host` header as the browser sent it.** The app uses it to tell requests of its own
  pages from those of others.
- **Hand the token on** as `Authorization: Bearer …`, and let a request that brings its own token
  through with it.
- **Give the sign-in proxy only the headers it needs**: `Accept`, `Authorization`, `Cookie`. By
  default it is often sent all of them, the device session of a phone and the key of an agent among
  them. A browser's own secret is a cookie; a proxy that can cut cookies by name should cut those
  beginning with `mv_`.

With [Caddy](https://caddyserver.com/) and oauth2-proxy on the same machine:

```caddyfile
(app) {
	reverse_proxy https://127.0.0.1:8080 {
		transport http {
			tls_insecure_skip_verify
		}
		# The app compares it with the page a browser's request comes from.
		header_up Host {host}
		flush_interval -1
	}
}

mail.example.com {
	@public path /api/unlock /api/unlock/transport /api/auth/config /icon.svg /icon-192.png /icon-512.png /apple-touch-icon.png
	handle @public {
		import app
	}
	handle /oauth2/* {
		reverse_proxy 127.0.0.1:4180
	}
	handle {
		forward_auth 127.0.0.1:4180 {
			uri /oauth2/auth
			copy_headers Authorization
			header_up -X-Device-Session
			header_up -X-Agent-Key
			header_up Cookie "mv_[a-z]+_[^=;]+=[^;]*;? ?" ""
			@out status 401
			handle_response @out {
				redir * /oauth2/sign_in?rd={scheme}://{host}{uri}
			}
		}
		import app
	}
}
```

oauth2-proxy needs `--reverse-proxy`, `--set-authorization-header`, and `--skip-jwt-bearer-tokens`
for requests that bring their own token. For Traefik the chart has
[`examples/traefik-access.yaml`](../charts/mail-verdict/examples/traefik-access.yaml).

## People

- **You** are the owner: `auth.owner_subjects` names your subject. Sign in, and the app shows your
  *Mail Key* once. Save it in a password manager or print it. It is needed to set up a device when no
  other is at hand, and nobody can look it up or reset it, you included.
- **Others** become people of the server at their first sign-in, or when you add them under *Admin →
  Users* if you turned `auth.auto_provision` off. Each gets their own Mail Key at that moment. Tell
  them to save it and to set up a second device: with one phone as the only way in, a lost phone
  means a lost archive.
- **Somebody who loses every device and the Mail Key** can start over. Their mailbox is set aside,
  not deleted, and opens again if a key turns up. Mail that is still at the provider is copied anew;
  mail they moved into the archive existed only here.
- **Setting somebody up before they come** puts them in *custody*: the server itself holds a way in
  to their mail, encrypted with the instance key, so for that time you could read it. The app shows
  them so. It ends by itself once they have two proven ways in of their own.

## What locks people, and what does not

A person is *locked* when no part of the server holds their keys. Mail waits at the provider then;
once unlocked, everything is fetched, filed and checked, and nothing is lost. **Any one of the
person's set-up devices unlocks the server, without anybody typing anything**: in the background
where the device may work there, otherwise when the app is opened. An agent with a key that may
unlock does it on its next call.

| Happens | People notice |
|---|---|
| Release, restart or crash of the app or of PostIMAP | the app is away for the length of the restart; nobody is locked |
| Release of the keeper, copies replaced one after the other | nothing |
| One keeper copy or one Kubernetes node lost | nothing, but for the restart of an app that ran there |
| The machine, or all nodes, down at once | everybody is locked until one of their devices unlocks |
| All keeper copies restarted at once, the app running on | nothing at first: the app keeps the keys it has, and asks each person's devices to refill the keeper |

You need not and cannot unlock anybody else. *Admin* shows who is waiting for a device. Health checks
do not depend on anybody being unlocked.

## Updating

Read the changelog of the release first. The app and PostIMAP share a version of their contract; the
app refuses to start against one it does not know, and says so. Take a [backup](#backing-up) before a
release that changes the database, since the release before it cannot run on the changed one.

Coming from version 10 is not an update of this kind: [upgrading.md](upgrading.md) carries its
database into a new one.

**Compose.** Take the new `compose.yaml`, then:

```bash
docker compose pull
docker compose up -d --no-deps keeper
docker compose run --rm --no-deps keeper-handover
docker compose up -d
```

The middle two commands do nothing when the keeper's version is the same, as it is for most
releases. When it changed, they replace the first copy and wait until the second one has handed it
everybody's keys. `docker compose up -d` alone would replace both at once and lock everybody.

**Kubernetes.** `helm upgrade` in any order. The chart gives the keeper a version of its own, so a
release of the app does not touch it, and replaces its copies one by one when that version changes.

## Backing up

**What a backup must hold:**

| | Where | Without it |
|---|---|---|
| The database, all of it | compose: volume `mv-pgdata`; Kubernetes: your PostgreSQL | nothing comes back but what the mail provider still has |
| The instance key, `ENCRYPTION_KEY` | `.prod.env`, or the Secret the chart reads | provider keys have to be entered again and everybody turns notifications on again. **Somebody in custody is lost**: their stored mail cannot be opened by anybody |
| **One way in for each person** | with each person: a device they set up, or their Mail Key | **that person's part of the backup cannot be opened, by nobody, ever** |

The last row is the one nobody expects: your backups cannot be read by you, and you cannot make up
for a person's lost keys. *Admin* shows how many ways in each person has. Ask those with only one to
save their Mail Key.

- **Keep the instance key apart from the backup.** Together they still open nobody's mail but that of
  people in custody.
- **Mail in the archive exists only here.** It has left the provider, so your backup is its only
  other copy.
- **Not needed:** the search files (`mv-data`, the chart's volume), the keeper, which has no disk, and
  the secrets the services prove themselves to it with; all are made anew.
- **An old backup stays open to old keys.** It opens with the devices and the Mail Key of its day,
  also after the person removed the device or changed all locks. Delete backups you no longer need.

**Compose:**

```bash
docker compose exec -T postgres pg_dump -U postimap -d mail_verdict -Fc > mail-verdict.dump
```

It runs while people work. Copy the file off the machine, and `.prod.env` to another place.

**Kubernetes:** what your PostgreSQL offers, for CloudNativePG its own backups or a snapshot of one
instance's volumes (data and WAL together). `pg_dump` works as well.

**Try it once** before you rely on it: restore into a second install and unlock it with your own
phone's Mail Key.

## Restoring

The install you restore into may be new. Give it the instance key of the old one.

**Compose**, on a new machine with the same `compose.yaml` and `.prod.env`:

```bash
docker compose up -d --wait postgres
docker compose exec -T postgres pg_restore -U postimap -d mail_verdict --exit-on-error < mail-verdict.dump
docker compose up -d
```

On the machine that is running, first take the old database out of the way: `docker compose down`,
then `docker volume rm mail-verdict_mv-pgdata`. That deletes it for good; keep a dump of it if any of
it could still matter.

**Kubernetes**, in this order:

- **Stop everything that writes**, the keeper included:
  `kubectl scale deployment mail-verdict postimap mail-verdict-keeper --replicas=0`, and wait until
  the pods are gone. The keeper has to stop with all copies at once: it remembers the newest version
  of everybody's keys, and copies replaced one by one hand that on and refuse the older database.
- **Restore the database** the way it was backed up. A dump goes into a new, empty database made from
  the chart's `examples/cnpg-cluster.yaml`, as the superuser:
  `kubectl exec -i -c postgres mail-postgres-1 -- pg_restore -U postgres -d postimap --exit-on-error < mail-verdict.dump`.
- **Start again** with the numbers from before: keeper, PostIMAP, app.

Then, either way:

- **Everybody is locked** until one of their devices unlocks, as after a power cut. Devices set up by
  the time of the backup still work; nothing is entered on them.
- **Devices are as they were at the backup.** One set up later is a new device again. One *removed*
  later, and a Mail Key replaced later, open again: tell people to look at *Devices*, and to change
  all locks if one was lost or stolen.
- **Mail catches up from the provider**, moves and read marks included. What was archived here after
  the backup is gone, and so is everything else that exists only here: rules, chats, orders.
- **A mail or change that was waiting to go out** at the moment of the backup goes out now.
- Search says it is still catching up until its files are made again.

## When something is wrong

| You see | It is |
|---|---|
| 423 `locked` in the app's log for somebody | nothing broken: they are waiting for one of their devices. *Admin* lists who |
| Nobody is unlocked after a reboot until they open the app | the proxy asks for a sign-in on `/api/unlock` or `/api/unlock/transport` |
| 503 `unreachable` on unlocking | no keeper copy answers. Look at its log |
| `keeper exits and forgets every key: a process …` | somebody opened a shell in a keeper container, or a health check runs a command there. The other copies fill it again. Read its log from outside instead, and check who it was |
| `refused a caller: pod … is not the chart's … pod: spec…` in the keeper's log | the named field of that pod differs from what its chart rendered: a sidecar or a variable added by something in your cluster, or a real attempt |
| `A process this server did not start is in its container` in the app's log | a shell or a debug container in the app's pod |
| The keeper ends at once with a message about locked memory | another container of the same user id on that node uses it up; keep the keeper's user id its own |
