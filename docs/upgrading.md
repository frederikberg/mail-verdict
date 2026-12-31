# Upgrading from version 10

Version 11 encrypts everything a person would recognise as theirs with keys of that person, in a
new database. Nothing is converted in place: the upgrade tool reads the old database and writes
the new one, and the old one stays as it was. An evening is enough; the copy itself takes minutes.

- [What happens](#what-happens)
- [Before you start](#before-you-start)
- [The steps](#the-steps)
- [On Kubernetes](#on-kubernetes)
- [What each person does afterwards](#what-each-person-does-afterwards)
- [What is not moved](#what-is-not-moved)
- [Going back](#going-back)
- [Something is missing later](#something-is-missing-later)

## What happens

- **Mail is moved, not fetched again.** Every row keeps its id and the numbers the mail server gave
  it, so PostIMAP 2 finds every message already there. Nothing is announced, checked for spam, filed
  or sorted into an order a second time, and nothing is sent or deleted twice. Mail that arrives
  while neither version runs waits at the provider and comes in as new mail.
- **The archive is copied byte for byte.** Mail moved off the mail server exists nowhere else, which
  is why the check below compares every item on both sides before you rely on the new database.
- **A move that was under way goes on.** Mail that was being moved into the archive or back out of it
  ends where it would have ended, once.
- **The AI providers in use stay in use.** Version 11 asks people before their mail goes to a
  provider. For the providers version 10 already used for somebody, their yes is written down, so that
  spam check, search by meaning, orders and the assistant go on. Everybody finds it under
  *Settings > Security > AI providers* and can take it back there; a provider you choose later is
  asked about as always.
- **You get a Mail Key**, and an agent key if you name an access key. Both are written to a file you
  choose and to nowhere else. Keep that file until the upgrade is over: it is also what lets an
  interrupted run go on.
- **Everybody else is placed in [custody](operating.md#people)**: the server holds a way in to their
  mail, so that it is fetched and filed although they have not come yet. They get their own Mail Key
  at their first sign-in. A backup of the new database made while they are in custody
  [opens with the instance key](operating.md#backing-up) also later.

## Before you start

- The old installation at **MailVerdict 10.9 with PostIMAP 1.13**. The tool refuses any other.
- A second, empty database for version 11 ([Installing](operating.md#installing)), on which
  PostIMAP 2 and MailVerdict 11 have each started once, so that it has their tables, and are stopped
  again. Nobody may have signed in to it. At that start MailVerdict also leaves something encrypted
  with its `ENCRYPTION_KEY`, by which the tool notices a wrong one; leave that value alone from then on.
- The new apps on people's phones: version 10's cannot talk to version 11.
- The tool is part of the MailVerdict 11 image: `python -m upgrade.from_v10`. It reads six settings
  from the environment, or from a file named by the same variable with `_FILE` at its end:

| Variable | Holds |
|---|---|
| `UPGRADE_FROM_URL` | the old database, `postgresql://user:password@host:5432/name`. Reading is all it does; a role that may only read is enough, as long as it can read the tables of both services. Where MailVerdict and PostIMAP own their tables with two roles and neither may read the other's, name a role that reads both, the database's superuser for one |
| `UPGRADE_FROM_POSTIMAP_KEY` | `ENCRYPTION_KEY` of the old PostIMAP: mailbox passwords |
| `UPGRADE_FROM_SERVER_KEY` | `ENCRYPTION_KEY` of the old MailVerdict: provider keys, push |
| `UPGRADE_TO_URL` | the new database, as the role MailVerdict 11 connects with |
| `UPGRADE_TO_OWNER_URL` | the new database, as the role that owns PostIMAP's tables |
| `UPGRADE_TO_INSTANCE_KEY` | `ENCRYPTION_KEY` of MailVerdict 11. The same value the new server runs with: it is what lets the server open the mail of people in custody. The tool stops before making any key if the new server started with another one |

If your server gets a provider's key from its environment (`OPENAI_API_KEY`, `ANTHROPIC_API_KEY`,
`CUSTOM_AI_API_KEY`, `EMBEDDING_FALLBACK_API_KEY`), give the tool the same variable: it agrees only to
providers it finds a key for, and `plan` names the ones it does not.

What it prints are table names, ids and counts. It never prints a key, a password or a line of
anybody's mail.

## The steps

1. **Look first, days before if you like.** With the old version still running:

   ```bash
   python -m upgrade.from_v10 plan
   ```

   It leaves nothing in either database. It lists every table of the old one with what becomes of
   it, how much there is to move and about how long that takes, which AI providers will be agreed to,
   and what is in the way of a run. It also tries every row against the rules of the new database, in
   temporary tables; that reads the old database once and takes a few minutes for a large one.

   With the old version still running, its open sessions are in the way, and perhaps a change it is
   just carrying out: step 2 ends both. **A line that starts with `the new database would refuse` does
   not go away by itself.** It names the table, the rule and the ids of the rows, never what is in
   them. Put the value right in the old version while it runs (a calendar's colour, for example, is
   chosen again) and run `plan` again. A refused row brings those that hang on it, an account its
   folders and mails, so begin with the first line. If the line says that something does not open with
   the old key, `UPGRADE_FROM_POSTIMAP_KEY` or `UPGRADE_FROM_SERVER_KEY` is wrong. If you do not know
   what a rule means, stop here and ask; the old version runs on meanwhile.

2. **Stop the old version, MailVerdict first, then PostIMAP seconds later.** Between the two,
   PostIMAP carries out what still waits for the mail server. Mail that arrives in between is moved,
   but was never checked for spam or announced. Then run `plan` again. It has to end with
   `nothing is in the way of a run`.

   If it says that changes are waiting, start the old PostIMAP once more, alone, until they are
   carried out. That includes a change it tries again later, which can take some minutes. An account
   that cannot reach its server never gets there: switch it on or repair its sign-in in the old
   version. Do not remove the account for it, its archived mail would go with it.

3. **Make the keys.**

   ```bash
   python -m upgrade.from_v10 keys --keys-file /safe/place/keys.json --agent-subject <subject>
   ```

   `--agent-subject` is optional: the subject of an access key of yours with full access, for an
   agent that should work on your mail from the first minute. **Copy the file to a second place
   now.** It holds your Mail Key and the agent key; nobody can make them again.

4. **Copy.**

   ```bash
   python -m upgrade.from_v10 copy --keys-file /safe/place/keys.json
   ```

   It can be stopped at any moment and started again; it goes on where it was. A second run after
   a complete one writes nothing. It ends with `finished: counts set, journal empty, nothing
   queued, every trigger on`. Anything else: do not start the new services.

5. **Check.**

   ```bash
   python -m upgrade.from_v10 check --keys-file /safe/place/keys.json
   ```

   It opens both databases and compares every mail, attachment, archived mail, event, contact,
   order, chat, rule and setting, each under its id, and opens each person's with the keys of that
   person alone. It ends with `EQUAL` and status 0, or it names
   the table, the id and the fields that differ.

6. **Start version 11**, only after `EQUAL`: keeper, PostIMAP 2, MailVerdict 11. Everybody is locked, as after a restart
   of everything. People in custody are unlocked by the server within seconds. You are unlocked by
   the agent's first call, or when you set up your first device with the Mail Key.

`--keys-fd N` in place of `--keys-file` takes an open file, readable and writable, for a caller
that keeps the keys somewhere of its own.

## On Kubernetes

The tool runs as one pod beside both databases, from the image of the release you install, and you
run its commands in it one after the other:

```yaml
apiVersion: v1
kind: Pod
metadata:
  name: mail-verdict-upgrade
spec:
  restartPolicy: Never
  containers:
    - name: upgrade
      image: ghcr.io/frederikberg/mail-verdict:11.0.0
      command: ["sleep", "infinity"]
      env:
        - {name: PYTHON_DISABLE_REMOTE_DEBUG, value: "1"}
        - {name: UPGRADE_FROM_URL_FILE, value: /run/upgrade/from-url}
        - {name: UPGRADE_FROM_POSTIMAP_KEY_FILE, value: /run/upgrade/from-postimap-key}
        - {name: UPGRADE_FROM_SERVER_KEY_FILE, value: /run/upgrade/from-server-key}
        - {name: UPGRADE_TO_URL_FILE, value: /run/upgrade/to-url}
        - {name: UPGRADE_TO_OWNER_URL_FILE, value: /run/upgrade/to-owner-url}
        - {name: UPGRADE_TO_INSTANCE_KEY_FILE, value: /run/upgrade/to-instance-key}
      volumeMounts:
        - {name: settings, mountPath: /run/upgrade, readOnly: true}
        - {name: keys, mountPath: /keys}
      resources:
        requests: {cpu: 500m, memory: 1Gi}
        limits: {memory: 2Gi}
  volumes:
    - name: settings
      projected:
        sources:
          - secret: {name: mail-verdict-upgrade}
          # The Secret MailVerdict 11 itself reads: `existingSecret` of its chart.
          - secret:
              name: mail-verdict-secrets
              items: [{key: ENCRYPTION_KEY, path: to-instance-key}]
    - name: keys
      emptyDir: {medium: Memory}
```

- The Secret `mail-verdict-upgrade` holds five values under the file names above. The URLs keep
  the `postgresql://` form. The sixth, `to-instance-key`, comes from the Secret the new server reads,
  so there is no second copy that could differ.
- Scale the old and the new deployments to 0 first, keeper included, and let the pod reach both
  databases if a network policy stands between them.
- `kubectl exec mail-verdict-upgrade -- python -m upgrade.from_v10 plan`, then `keys --keys-file
  /keys/keys.json`, `copy` and `check` in the same way.
- **Take the keys file out of the pod right after `keys`**, into your password manager or secret
  store, without showing it on a screen that is recorded: `kubectl exec mail-verdict-upgrade -- cat
  /keys/keys.json > keys.json` and move it from there. `/keys` is memory of the pod and is gone with
  it. If the pod is lost between `keys` and the end of `copy`, start a new one, put the file back at
  `/keys/keys.json` and run `copy` again.
- Delete the pod and the Secret when `check` said `EQUAL`.

## What each person does afterwards

**You, who ran the upgrade:**

| Do | Because |
|---|---|
| Save the Mail Key from the keys file in your password manager, then delete the file | it is the one way back in when no device is at hand |
| Install the new app and set up each phone and browser with the Mail Key, then turn its notifications on | a device of version 10 holds nothing that opens the new mailbox, and gets no notification until it is set up again |
| Open *Security* afterwards and make a new Mail Key, and a new agent key for the one the upgrade made | both passed through a file during the upgrade |

**Everybody else:**

| Do | Because |
|---|---|
| Install the new app and sign in; save the Mail Key it shows; set up a second device | until they have two ways in of their own, the server keeps one, and whoever runs it could read their mail |

**Every agent and script, of everybody:**

| Do | Because |
|---|---|
| Its person makes it an agent key under *Settings > Security > Access keys* and adds it to the agent's requests as the header `X-Agent-Key`, next to its sign-in token | version 11 answers a request without one `device_required`, also a calendar or contacts client with its limited access key. Only the one access key named with `--agent-subject` has its agent key already |


**Nobody has to do again:** mail accounts and their passwords, calendar and contacts accounts,
identities and signatures, folder settings and the order of folders, unified views, tags, rules in
every earlier version, spam decisions, orders with their files, chats with the assistant and its
notes, archived mail, the provider keys, webhooks and their secrets.

## What is not moved

`plan` lists every table with its reason. In short:

- **The list of people you wrote to** is read from your mail again by the new version, into your
  search file. Search itself needs no upgrade: the files are made from the moved mail, vectors
  included, and a search says that it is still catching up until they are complete.
- **Sign-in tests, PostIMAP's log of its own work, the state of provider circuit breakers and
  alerts for whoever runs the server** only said what was going on at the moment.
- **Which devices get notifications.** A phone or browser of version 10 gets nothing until it is set
  up again; it registers then, and its notification switches are chosen anew.
- **Changes that still waited for a mail or calendar server** are not carried over; step 2 lets the
  old PostIMAP finish them, and the tool refuses to run while one waits.
- **A row about a mail that no longer exists anywhere** (a tag, a folder's setting) is left out and
  counted. A spam decision or order entry about such a mail is kept as history.
- **What was still stored about an account you removed** is left out and counted. If archived mail of
  such an account is among it, `plan` stops: nothing else holds that mail.

## Going back

Nothing in the old database was changed. Stop version 11, start PostIMAP 1.13 and MailVerdict 10.9
on the old database again, and give people the old apps back. Mail that arrived meanwhile is still
at the provider and comes in. **What was archived, sorted or written in version 11 in between is
only in the new database**: mail that left the mail server for the archive there does not come back
by itself.

## Something is missing later

Keep the old database for a few weeks; it costs nothing while it lies there. **It is not
encrypted**: everything up to the upgrade stays readable to whoever runs the server, in it and in
its backups, until you delete them. What version 11 says about its own backups holds for them only.

- `check` can be run again at any time, with both databases at hand. After people have worked in
  version 11 it names what changed since, so read its list rather than its last line.
- One thing that was left behind is brought over by its id, with version 11 running:

  ```bash
  python -m upgrade.from_v10 one orders id 5a3c…       # the order
  python -m upgrade.from_v10 one order_mails order_id 5a3c…
  python -m upgrade.from_v10 one order_facts order_id 5a3c…
  ```

  It writes rows that are not there and touches none that are. Mail of the mailbox itself is never
  brought over this way while PostIMAP runs: the mail server has it, and PostIMAP copies it.
